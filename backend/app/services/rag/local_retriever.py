"""本地混合检索(任务书《RAG》§7.3)。

链路:
    query analysis → (dense: embedding + Milvus) ∥ (sparse: BM25)
    → RRF 融合 → MySQL 回查权威数据 → 城市软加权 → 去重 → 选证据

失败降级:
- **dense 失败**(模型没装/超时/向量库不可用):只用 BM25,状态标 ``partial``;
- **sparse 失败**:只用 dense,状态也标 ``partial``;
- 两条都失败 / 知识库为空:``status=unavailable`` 或 ``empty``,
  上层据此如实说"没找到可验证资料",绝不编造引用。
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from typing import Any, Optional, Sequence

from sqlalchemy.orm import Session

from app.services.rag import knowledge_repository, lexical_index, ranking_service
from app.services.rag.contracts import KnowledgeHit, RetrievalRequest
from app.services.rag.query_analyzer import QueryAnalysis, analyze_query

logger = logging.getLogger(__name__)

#: 检索状态
STATUS_OK = "ok"
STATUS_PARTIAL = "partial"
STATUS_EMPTY = "empty"
STATUS_UNAVAILABLE = "unavailable"
STATUS_DISABLED = "disabled"


@dataclass(frozen=True)
class LocalRetrievalResult:
    """本地检索结果(含内部状态,便于上层如实汇报)。"""

    hits: tuple[KnowledgeHit, ...] = ()
    status: str = STATUS_EMPTY
    analysis: Optional[QueryAnalysis] = None
    dense_ok: bool = False
    sparse_ok: bool = False
    warnings: tuple[str, ...] = field(default_factory=tuple)

    @property
    def is_empty(self) -> bool:
        return not self.hits


def _candidate_queries(analysis: QueryAnalysis) -> list[str]:
    queries = list(analysis.candidate_queries)
    if not queries and analysis.text:
        queries = [analysis.text]
    return queries[:3]


def retrieve_dense(
    db: Session,
    query: str,
    *,
    embedding: Any,
    vectors: Any,
    top_k: int = 20,
    index_version: Optional[str] = None,
) -> list[ranking_service.Candidate]:
    """向量召回 → 回查 MySQL 发布状态。任何异常都返回空(由上层标 partial)。"""
    from app.services.rag.vector_store import build_filter

    if not query:
        return []

    try:
        vector = embedding.embed_query(query)
    except Exception:  # noqa: BLE001 - 模型不可用不该让整条链路挂掉
        logger.warning("dense 召回失败:embedding 不可用", exc_info=False)
        return []

    if not vector:
        return []

    try:
        rows = vectors.search(
            vector, top_k=max(1, top_k), filter_expr=build_filter(
                status="published", index_version=index_version
            )
        )
    except Exception:  # noqa: BLE001
        logger.warning("dense 召回失败:向量库不可用", exc_info=False)
        return []

    if not rows:
        return []

    chunk_ids = [int(row["chunk_id"]) for row in rows if row.get("chunk_id") is not None]
    published = {item["chunk_id"]: item for item in knowledge_repository.get_published_chunks_by_ids(db, chunk_ids)}

    candidates: list[ranking_service.Candidate] = []
    rank = 0
    for row in rows:
        chunk_id = row.get("chunk_id")
        if chunk_id is None or int(chunk_id) not in published:
            continue
        rank += 1
        candidates.append(
            ranking_service.Candidate(
                chunk_id=int(chunk_id),
                dense_rank=rank,
                dense_score=float(row.get("distance") or 0.0),
                meta=published[int(chunk_id)],
            )
        )
    return candidates


def retrieve_sparse(
    db: Session, query: str, *, top_k: int = 20
) -> list[ranking_service.Candidate]:
    """BM25 召回 → 回查 MySQL 发布状态。"""
    try:
        hits = lexical_index.search_lexical(db, query, top_k=top_k)
    except Exception:  # noqa: BLE001
        logger.warning("sparse 召回失败:BM25 不可用", exc_info=False)
        return []

    if not hits:
        return []

    chunk_ids = [hit.chunk_id for hit in hits]
    published = {
        item["chunk_id"]: item
        for item in knowledge_repository.get_published_chunks_by_ids(db, chunk_ids)
    }

    candidates: list[ranking_service.Candidate] = []
    for hit in hits:
        meta = published.get(hit.chunk_id)
        if meta is None:
            continue
        candidates.append(
            ranking_service.Candidate(
                chunk_id=hit.chunk_id,
                sparse_rank=hit.rank,
                sparse_score=hit.score,
                meta=meta,
            )
        )
    return candidates


def retrieve_local(
    db: Session,
    request: RetrievalRequest,
    *,
    embedding: Any = None,
    vectors: Any = None,
    index_version: Optional[str] = None,
    dense_top_k: int = 20,
    bm25_top_k: int = 20,
    final_top_k: int = 6,
    max_chars: int = 6000,
    conversation_cities: Any = None,
) -> LocalRetrievalResult:
    """本地混合检索总入口。"""
    analysis = analyze_query(request.question, conversation_cities, request.locale)
    queries = _candidate_queries(analysis)
    if not queries:
        return LocalRetrievalResult(status=STATUS_EMPTY, analysis=analysis)

    dense_candidates: list[ranking_service.Candidate] = []
    sparse_candidates: list[ranking_service.Candidate] = []
    warnings: list[str] = []
    dense_ok = False
    sparse_ok = False

    for query in queries:
        if embedding is not None and vectors is not None:
            found = retrieve_dense(
                db,
                query,
                embedding=embedding,
                vectors=vectors,
                top_k=dense_top_k,
                index_version=index_version,
            )
            if found:
                dense_ok = True
                dense_candidates.extend(found)

        sparse_found = retrieve_sparse(db, query, top_k=bm25_top_k)
        if sparse_found:
            sparse_ok = True
            sparse_candidates.extend(sparse_found)

    if not dense_candidates and not sparse_candidates:
        # 区分"知识库为空"与"两条通道都失败"
        corpus_size = 0
        try:
            corpus_size = lexical_index.get_index_size(db)
        except Exception:  # noqa: BLE001
            corpus_size = 0

        if corpus_size == 0:
            return LocalRetrievalResult(status=STATUS_EMPTY, analysis=analysis, warnings=tuple(warnings))

        warnings.append("dense_and_sparse_failed")
        return LocalRetrievalResult(
            status=STATUS_UNAVAILABLE, analysis=analysis, warnings=tuple(warnings)
        )

    # 每路先各自去重并按 rank 排序(同一 chunk 可能被多个 query 命中)
    dense_sorted = _dedupe_by_rank(dense_candidates, "dense_rank")
    sparse_sorted = _dedupe_by_rank(sparse_candidates, "sparse_rank")

    merged = ranking_service.rrf_merge(dense_sorted, sparse_sorted)
    merged = ranking_service.attach_metadata(merged, _meta_index(dense_sorted + sparse_sorted))
    merged = ranking_service.apply_city_soft_boost(
        merged, analysis.explicit_adcodes, analysis.soft_adcodes
    )
    merged = ranking_service.rerank_optional(merged, analysis.text)
    merged = ranking_service.deduplicate_evidence(merged)
    selected = ranking_service.select_context(
        merged, max_items=final_top_k, max_chars=max_chars
    )

    hits = tuple(_to_knowledge_hit(candidate) for candidate in selected)

    status = STATUS_OK
    if (dense_candidates and not sparse_ok) or (sparse_candidates and not dense_ok):
        status = STATUS_PARTIAL
        warnings.append("partial_recall")
    if not hits:
        status = STATUS_EMPTY

    return LocalRetrievalResult(
        hits=hits,
        status=status,
        analysis=analysis,
        dense_ok=dense_ok,
        sparse_ok=sparse_ok,
        warnings=tuple(warnings),
    )


def _dedupe_by_rank(
    candidates: Sequence[ranking_service.Candidate], field_name: str
) -> list[ranking_service.Candidate]:
    """同一 chunk 被多个 query 命中时保留最好(rank 最小)的那一条。"""
    best: dict[int, ranking_service.Candidate] = {}
    for candidate in candidates:
        rank = getattr(candidate, field_name) or 10**6
        current = best.get(candidate.chunk_id)
        if current is None or rank < (getattr(current, field_name) or 10**6):
            best[candidate.chunk_id] = candidate
    return sorted(best.values(), key=lambda item: getattr(item, field_name) or 10**6)


def _meta_index(candidates: Sequence[ranking_service.Candidate]) -> dict[int, dict[str, Any]]:
    return {candidate.chunk_id: candidate.meta for candidate in candidates if candidate.meta}


def _to_knowledge_hit(candidate: ranking_service.Candidate) -> KnowledgeHit:
    meta = candidate.meta
    return KnowledgeHit(
        chunk_id=candidate.chunk_id,
        document_id=int(meta.get("document_id") or 0),
        content=candidate.content,
        score=candidate.rrf_score,
        title=str(meta.get("title") or ""),
        source_url=meta.get("source_url"),
        source_name=meta.get("source_name"),
        category=str(meta.get("category") or ""),
        language=str(meta.get("language") or "zh-CN"),
        page_number=meta.get("page_number"),
        published_at=meta.get("published_at"),
        fetched_at=meta.get("fetched_at"),
        city_adcodes=candidate.adcodes,
        source_type="local",
    )


__all__ = [
    "LocalRetrievalResult",
    "STATUS_DISABLED",
    "STATUS_EMPTY",
    "STATUS_OK",
    "STATUS_PARTIAL",
    "STATUS_UNAVAILABLE",
    "retrieve_dense",
    "retrieve_local",
    "retrieve_sparse",
]
