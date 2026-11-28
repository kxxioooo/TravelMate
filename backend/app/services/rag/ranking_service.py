"""排序与证据选择(任务书《RAG》§7.4)。

用**倒数排名融合(RRF)**合并 dense 与 BM25 的两份排名,而不是把
两种完全不同量纲的分数直接相加:

    RRF(d) = Σ 1 / (k + rank_r(d)),  k = 60

注意 k=60 只是常用初始值,不是实验最优;调参要有评测支撑。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Iterable, Sequence

RRF_K = 60
#: 城市软加权上限:明确城市 +15%,绑定城市 +5%(乘性,不改变量纲)
EXPLICIT_CITY_BOOST = 1.15
SOFT_CITY_BOOST = 1.05
#: 判定"高度重合文本"的前缀长度
_NEAR_DUPLICATE_PREFIX = 80


@dataclass(frozen=True)
class Candidate:
    """融合后的候选片段。"""

    chunk_id: int
    rrf_score: float = 0.0
    dense_rank: int | None = None
    sparse_rank: int | None = None
    dense_score: float = 0.0
    sparse_score: float = 0.0
    meta: dict[str, Any] = field(default_factory=dict)

    @property
    def content(self) -> str:
        return str(self.meta.get("content") or "")

    @property
    def adcodes(self) -> tuple[str, ...]:
        raw = self.meta.get("city_adcodes") or self.meta.get("adcodes") or ()
        return tuple(str(code) for code in raw)

    def with_score(self, score: float) -> "Candidate":
        return Candidate(
            chunk_id=self.chunk_id,
            rrf_score=score,
            dense_rank=self.dense_rank,
            sparse_rank=self.sparse_rank,
            dense_score=self.dense_score,
            sparse_score=self.sparse_score,
            meta=self.meta,
        )


def _as_pair(item: Any) -> tuple[int, int]:
    """把各种候选形态统一成 (chunk_id, rank)。"""
    if isinstance(item, Candidate):
        rank = min(
            [value for value in (item.dense_rank, item.sparse_rank) if value] or [10**6]
        )
        return item.chunk_id, int(rank)
    if isinstance(item, dict):
        return int(item["chunk_id"]), int(item.get("rank") or 0)
    # (chunk_id, rank) 元组
    return int(item[0]), int(item[1])


def rrf_merge(
    dense_candidates: Sequence[Any],
    sparse_candidates: Sequence[Any],
    k: int = RRF_K,
) -> list[Candidate]:
    """按 RRF 合并两份排名;只出现在一侧的候选只加对应项。"""
    scores: dict[int, float] = {}
    dense_rank: dict[int, int] = {}
    sparse_rank: dict[int, int] = {}

    for item in dense_candidates:
        chunk_id, rank = _as_pair(item)
        if rank <= 0:
            continue
        dense_rank[chunk_id] = min(dense_rank.get(chunk_id, 10**6), rank)
        scores[chunk_id] = scores.get(chunk_id, 0.0) + 1.0 / (k + rank)

    for item in sparse_candidates:
        chunk_id, rank = _as_pair(item)
        if rank <= 0:
            continue
        sparse_rank[chunk_id] = min(sparse_rank.get(chunk_id, 10**6), rank)
        scores[chunk_id] = scores.get(chunk_id, 0.0) + 1.0 / (k + rank)

    candidates = [
        Candidate(
            chunk_id=chunk_id,
            rrf_score=score,
            dense_rank=dense_rank.get(chunk_id),
            sparse_rank=sparse_rank.get(chunk_id),
        )
        for chunk_id, score in scores.items()
    ]
    # 稳定排序:分数降序 → chunk_id 升序(打破并列)
    candidates.sort(key=lambda item: (-item.rrf_score, item.chunk_id))
    return candidates


def attach_metadata(
    candidates: Sequence[Candidate], chunks_by_id: dict[int, dict[str, Any]]
) -> list[Candidate]:
    """把 MySQL 回查到的权威元数据挂回候选(保持顺序)。"""
    result: list[Candidate] = []
    for candidate in candidates:
        meta = chunks_by_id.get(candidate.chunk_id)
        if meta is None:
            # 回查不到 = 已下线 / 未发布 / 无权限:直接丢弃
            continue
        result.append(
            Candidate(
                chunk_id=candidate.chunk_id,
                rrf_score=candidate.rrf_score,
                dense_rank=candidate.dense_rank,
                sparse_rank=candidate.sparse_rank,
                dense_score=candidate.dense_score,
                sparse_score=candidate.sparse_score,
                meta=meta,
            )
        )
    return result


def apply_city_soft_boost(
    candidates: Sequence[Candidate],
    explicit_codes: Sequence[str] = (),
    bound_codes: Sequence[str] = (),
) -> list[Candidate]:
    """城市只做**有限加权**:明确城市 > 绑定城市 > 其它,但其它城市仍可能返回。

    多城比较(如"成都和重庆")时两城都命中,权重相同,不会互相压制。
    """
    explicit = {str(code) for code in explicit_codes if str(code).strip()}
    bound = {str(code) for code in bound_codes if str(code).strip()}

    boosted: list[Candidate] = []
    for candidate in candidates:
        adcodes = set(candidate.adcodes)
        multiplier = 1.0
        if explicit and adcodes & explicit:
            multiplier = EXPLICIT_CITY_BOOST
        elif bound and adcodes & bound:
            multiplier = SOFT_CITY_BOOST
        boosted.append(candidate.with_score(candidate.rrf_score * multiplier))

    boosted.sort(key=lambda item: (-item.rrf_score, item.chunk_id))
    return boosted


def rerank_optional(candidates: Sequence[Candidate], query: str) -> list[Candidate]:
    """初版**只做规则重排**:标题命中加分。

    没有接 Cross-Encoder 之类的大模型重排 —— 不假装用了没用过的技术。
    """
    text = (query or "").casefold()
    if not text:
        return list(candidates)

    def bonus(candidate: Candidate) -> float:
        title = str(candidate.meta.get("title") or "").casefold()
        return 0.02 if title and title in text else 0.0

    reranked = [candidate.with_score(candidate.rrf_score + bonus(candidate)) for candidate in candidates]
    reranked.sort(key=lambda item: (-item.rrf_score, item.chunk_id))
    return reranked


def deduplicate_evidence(candidates: Sequence[Candidate]) -> list[Candidate]:
    """按 chunk_id、内容 hash、以及高度重合的文本前缀去重。"""
    seen_ids: set[int] = set()
    seen_hashes: set[str] = set()
    seen_prefixes: set[str] = set()
    result: list[Candidate] = []

    for candidate in candidates:
        if candidate.chunk_id in seen_ids:
            continue

        meta = candidate.meta
        content_hash = str(meta.get("content_hash") or "")
        if content_hash and content_hash in seen_hashes:
            continue

        prefix = "".join(candidate.content.split())[:_NEAR_DUPLICATE_PREFIX]
        if prefix and prefix in seen_prefixes:
            continue

        seen_ids.add(candidate.chunk_id)
        if content_hash:
            seen_hashes.add(content_hash)
        if prefix:
            seen_prefixes.add(prefix)
        result.append(candidate)

    return result


def select_context(
    candidates: Sequence[Candidate],
    *,
    max_items: int = 6,
    max_chars: int = 6000,
) -> list[Candidate]:
    """截取最相关且来源多样的证据,且不把整篇文档塞给模型。"""
    if max_items <= 0 or max_chars <= 0:
        return []

    selected: list[Candidate] = []
    total = 0
    per_document: dict[int, int] = {}

    for candidate in candidates:
        if len(selected) >= max_items:
            break

        document_id = int(candidate.meta.get("document_id") or 0)
        # 单篇文档最多贡献 3 条,保证来源多样性
        if per_document.get(document_id, 0) >= 3:
            continue

        length = len(candidate.content)
        if total + length > max_chars and selected:
            continue

        selected.append(candidate)
        total += length
        per_document[document_id] = per_document.get(document_id, 0) + 1

    return selected


__all__ = [
    "Candidate",
    "EXPLICIT_CITY_BOOST",
    "RRF_K",
    "SOFT_CITY_BOOST",
    "apply_city_soft_boost",
    "attach_metadata",
    "deduplicate_evidence",
    "rerank_optional",
    "rrf_merge",
    "select_context",
]
