"""本地词法索引(BM25)(任务书《RAG》§7.2)。

为什么保留词法检索:
- dense 检索对专有名词(武侯祠、雷峰塔)与精确术语不敏感;
- 词法检索不依赖模型,Embedding 挂掉时它是**唯一还能用的召回通道**。

缓存策略:
- 进程内缓存 BM25 索引 + 与之一一对应的 chunk_id 数组;
- 用"语料签名"(片段 id 序列的哈希)判断是否需要重建;
- 文档发布/下线后调用 ``invalidate_index()`` 强制重建,
  避免已删除的知识仍然命中。
"""

from __future__ import annotations

import hashlib
import logging
import re
import threading
import unicodedata
from dataclasses import dataclass
from typing import Any, Optional, Sequence

from sqlalchemy.orm import Session

from app.services.rag import knowledge_repository

logger = logging.getLogger(__name__)

_CJK = re.compile(r"[\u4e00-\u9fff]")
_WORD = re.compile(r"[a-zA-Z][a-zA-Z0-9'\-]*|\d+(?:\.\d+)?")

#: 中英混合停用词(只影响词法召回,不改原文)
_STOPWORDS = {
    "的", "了", "是", "在", "和", "与", "或", "也", "都", "就", "还", "很",
    "请问", "帮我", "可以", "一下", "什么", "怎么", "如何", "哪些", "介绍",
    "the", "a", "an", "is", "are", "was", "were", "be", "to", "of", "in",
    "on", "at", "for", "with", "and", "or", "but", "what", "how", "which",
    "please", "tell", "me", "about", "guide", "introduce",
}

#: 被排除的查询词(纯虚词短句)
_MIN_TOKEN_LEN = 1


class LexicalIndexError(RuntimeError):
    """词法索引不可用。"""


@dataclass(frozen=True)
class LexicalHit:
    chunk_id: int
    rank: int
    score: float


_lock = threading.Lock()
_cache_bm25: Any = None
_cache_ids: list[int] = []
_cache_tokens: list[set[str]] = []
_cache_signature: str = ""


def _load_jieba():
    try:
        import jieba

        jieba.setLogLevel(logging.WARNING)
        return jieba
    except Exception:  # noqa: BLE001 - 没 jieba 时退化为单字 + 英文词
        return None


_JIEBA = _load_jieba()


def tokenize_zh_en(text: str) -> list[str]:
    """中英统一分词:jieba 切中文,正则切英文/数字,去停用词。"""
    if not text:
        return []

    normalized = unicodedata.normalize("NFKC", str(text)).casefold()
    tokens: list[str] = []

    if _JIEBA is not None:
        for raw in _JIEBA.cut(normalized):
            piece = raw.strip()
            if not piece:
                continue
            if _CJK.search(piece):
                if piece in _STOPWORDS or len(piece) < _MIN_TOKEN_LEN:
                    continue
                tokens.append(piece)
            else:
                tokens.extend(_ascii_tokens(piece))
    else:
        tokens.extend(char for char in normalized if _CJK.match(char))
        tokens.extend(_ascii_tokens(normalized))

    tokens.extend(_ascii_tokens(normalized))

    seen: set[str] = set()
    result: list[str] = []
    for token in tokens:
        if not token or token in seen or token in _STOPWORDS:
            continue
        if len(token) == 1 and not _CJK.search(token) and not token.isdigit():
            continue
        seen.add(token)
        result.append(token)
    return result


def _ascii_tokens(piece: str) -> list[str]:
    return [match.group(0) for match in _WORD.finditer(piece)]


def _signature(corpus: Sequence[dict[str, Any]]) -> str:
    ids = ",".join(str(row.get("chunk_id")) for row in corpus)
    return hashlib.sha256(ids.encode("utf-8")).hexdigest()[:16]


def invalidate_index() -> None:
    """文档发布/下线后调用:下次检索时重建。"""
    global _cache_bm25, _cache_ids, _cache_tokens, _cache_signature
    with _lock:
        _cache_bm25 = None
        _cache_ids = []
        _cache_tokens = []
        _cache_signature = ""


def build_bm25_index(
    corpus: Sequence[dict[str, Any]]
) -> tuple[Any, list[int], list[set[str]]]:
    """构建 BM25Okapi;返回 (bm25, chunk_id 数组, 每篇的 token 集合)。"""
    if not corpus:
        return None, [], []

    try:
        from rank_bm25 import BM25Okapi
    except Exception as exc:  # noqa: BLE001
        raise LexicalIndexError("缺少 rank-bm25,无法做词法检索") from exc

    tokenized = [tokenize_zh_en(row.get("content") or "") or [""] for row in corpus]
    bm25 = BM25Okapi(tokenized)
    ids = [int(row.get("chunk_id")) for row in corpus]
    token_sets = [set(tokens) for tokens in tokenized]
    return bm25, ids, token_sets


def _ensure_index(db: Session) -> tuple[Any, list[int], list[set[str]]]:
    """按语料签名懒加载/重建索引。"""
    global _cache_bm25, _cache_ids, _cache_tokens, _cache_signature

    corpus = knowledge_repository.load_published_corpus(db)
    if not corpus:
        return None, [], []

    signature = _signature(corpus)
    with _lock:
        if _cache_bm25 is not None and _cache_signature == signature:
            return _cache_bm25, _cache_ids, _cache_tokens

        bm25, ids, token_sets = build_bm25_index(corpus)
        _cache_bm25 = bm25
        _cache_ids = ids
        _cache_tokens = token_sets
        _cache_signature = signature
        return bm25, ids, token_sets


def search_lexical(db: Session, query: str, top_k: int = 20) -> list[LexicalHit]:
    """BM25 检索,返回 (chunk_id, rank, score);分数只在本引擎内可比。

    门槛:必须与查询有**真实词交集**。小语料下 BM25 的 IDF 可能为负,
    所以不能用 "score > 0" 当唯一判据。
    """
    if not query or top_k <= 0:
        return []

    try:
        bm25, ids, token_sets = _ensure_index(db)
    except Exception:  # noqa: BLE001 - 词法失败只影响召回,不抛给上层
        logger.warning("BM25 索引不可用", exc_info=False)
        return []

    if bm25 is None or not ids:
        return []

    tokens = tokenize_zh_en(query)
    query_set = set(tokens)
    if not query_set:
        return []

    try:
        scores = [float(value) for value in bm25.get_scores(tokens)]
    except Exception:  # noqa: BLE001
        return []

    ranked: list[tuple[float, int]] = []
    for index, chunk_id in enumerate(ids):
        doc_tokens = token_sets[index] if index < len(token_sets) else set()
        if not (query_set & doc_tokens):
            continue
        score = scores[index] if index < len(scores) else 0.0
        ranked.append((score, chunk_id))

    # 分数降序;同分按 chunk_id 升序(稳定、可复现)
    ranked.sort(key=lambda item: (-item[0], item[1]))

    return [
        LexicalHit(chunk_id=chunk_id, rank=rank, score=score)
        for rank, (score, chunk_id) in enumerate(ranked[: max(1, top_k)], start=1)
    ]


def get_index_size(db: Session) -> int:
    try:
        _, ids, _ = _ensure_index(db)
        return len(ids)
    except Exception:  # noqa: BLE001
        return 0


__all__ = [
    "LexicalHit",
    "LexicalIndexError",
    "build_bm25_index",
    "get_index_size",
    "invalidate_index",
    "search_lexical",
    "tokenize_zh_en",
]
