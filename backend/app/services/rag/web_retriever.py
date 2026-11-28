"""按需联网检索(任务书《RAG》§8.1 / §8.4)。

触发规则(全部满足才联网):
1. 问题有**时效性**诉求(最新/政策/票价/营业时间),或本地知识证据不足;
2. ``RAG_ENABLED`` 与 ``RAG_WEB_ENABLED`` 都开着;
3. 有可用的搜索提供方(否则明确 ``unavailable``,**绝不谎称查到**)。

不联网的情况:闲聊、纯概念解释、已有实时工具结果、用户未授权的个人信息。
"""

from __future__ import annotations

import hashlib
import logging
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Optional, Sequence
from urllib.parse import urlparse

from app.services.rag import web_content_service, web_search_provider
from app.services.rag.contracts import KnowledgeHit
from app.services.rag.query_analyzer import QueryAnalysis

logger = logging.getLogger(__name__)

#: 同一域名最多占几条(防止单一站点刷满结果)
MAX_PER_DOMAIN = 2
#: 单篇网页最多截取多少字符作为证据
MAX_WEB_EVIDENCE_CHARS = 1500


class WebStatus:
    OK = "ok"
    DISABLED = "disabled"
    UNAVAILABLE = "unavailable"
    NOT_NEEDED = "not_needed"
    EMPTY = "empty"


@dataclass(frozen=True)
class WebRetrievalResult:
    hits: tuple[KnowledgeHit, ...] = ()
    status: str = WebStatus.NOT_NEEDED
    warnings: tuple[str, ...] = field(default_factory=tuple)


def should_search_web(
    analysis: QueryAnalysis,
    local_evidence: Sequence[Any] = (),
    *,
    web_enabled: bool = False,
    provider_enabled: bool = False,
) -> bool:
    """是否值得联网:时效性 or 本地证据不足,且联网确实可用。"""
    if not web_enabled or not provider_enabled:
        return False
    if analysis.is_smalltalk:
        return False
    # 纯概念/知识问题且本地已有足够证据 → 不联网,省费用
    if local_evidence and len(local_evidence) >= 3 and not analysis.needs_freshness:
        return False
    return bool(analysis.needs_freshness or not local_evidence)


def rank_web_hits(hits: Sequence[web_search_provider.SearchHit], query: str) -> list[web_search_provider.SearchHit]:
    """排序:相关性 > 有明确发布日期 > 有摘要长度。

    **不**给"未知发布日期"硬加时效分 —— 未知就是未知。
    """
    text = (query or "").casefold()

    def score(hit: web_search_provider.SearchHit) -> tuple:
        title_hit = 1 if text and text in hit.title.casefold() else 0
        has_date = 1 if hit.published_at is not None else 0
        snippet_len = len(hit.snippet)
        return (-title_hit, -has_date, -snippet_len, hit.url)

    return sorted(hits, key=score)


def merge_web_evidence(hits: Sequence[web_search_provider.SearchHit]) -> list[web_search_provider.SearchHit]:
    """按规范化 URL 与标题去重,并限制同域名占比。"""
    seen_urls: set[str] = set()
    seen_titles: set[str] = set()
    per_domain: dict[str, int] = {}
    result: list[web_search_provider.SearchHit] = []

    for hit in hits:
        url_key = hit.url.rstrip("/").casefold()
        title_key = hit.title.strip().casefold()
        if url_key in seen_urls or (title_key and title_key in seen_titles):
            continue

        domain = (urlparse(hit.url).hostname or "").lower()
        if per_domain.get(domain, 0) >= MAX_PER_DOMAIN:
            continue

        seen_urls.add(url_key)
        if title_key:
            seen_titles.add(title_key)
        per_domain[domain] = per_domain.get(domain, 0) + 1
        result.append(hit)

    return result


async def retrieve_web(
    analysis: QueryAnalysis,
    *,
    settings: Any,
    provider: Optional[web_search_provider.SearchProvider] = None,
    top_k: int = 4,
    fetch_pages: bool = True,
) -> WebRetrievalResult:
    """联网检索总入口。任何失败都返回带状态的结果,不抛给上层。"""
    web_enabled = bool(getattr(settings, "rag_web_enabled", False))
    if not web_enabled:
        return WebRetrievalResult(status=WebStatus.DISABLED)

    search_provider = provider or web_search_provider.get_search_provider(settings)
    if not getattr(search_provider, "enabled", False):
        return WebRetrievalResult(
            status=WebStatus.DISABLED, warnings=("web_search_provider_disabled",)
        )

    query = analysis.text
    if not query:
        return WebRetrievalResult(status=WebStatus.NOT_NEEDED)

    max_results = int(getattr(settings, "web_search_max_results", 5) or 5)
    try:
        raw_hits = await search_provider.search(query, max_results=max_results)
    except web_search_provider.SearchDisabled:
        return WebRetrievalResult(status=WebStatus.DISABLED)
    except Exception as exc:  # noqa: BLE001 - 搜索失败不能拖垮聊天
        logger.warning("联网检索失败:%s", type(exc).__name__)
        return WebRetrievalResult(
            status=WebStatus.UNAVAILABLE, warnings=(f"web_search_failed:{type(exc).__name__}",)
        )

    if not raw_hits:
        return WebRetrievalResult(status=WebStatus.EMPTY)

    ranked = rank_web_hits(raw_hits, query)
    deduped = merge_web_evidence(ranked)

    max_bytes = int(getattr(settings, "web_page_max_bytes", 1_048_576) or 1_048_576)
    timeout = float(getattr(settings, "web_search_timeout_seconds", 8.0) or 8.0)
    ttl = int(getattr(settings, "web_cache_ttl_seconds", 3600) or 3600)

    hits: list[KnowledgeHit] = []
    warnings: list[str] = []

    for index, hit in enumerate(deduped[: max(1, top_k)]):
        text = hit.snippet
        snippet_only = True

        if fetch_pages:
            cached = web_content_service.get_cached_page(hit.url)
            document = cached
            if document is None:
                try:
                    document = await web_content_service.fetch_permitted_page(
                        hit.url, max_bytes=max_bytes, timeout=timeout
                    )
                    web_content_service.set_cached_page(hit.url, document, ttl)
                except web_content_service.UrlNotAllowed as exc:
                    warnings.append(f"url_blocked:{type(exc).__name__}")
                    document = None
                except Exception as exc:  # noqa: BLE001 - 抓取失败退回摘要
                    warnings.append(f"fetch_failed:{type(exc).__name__}")
                    document = None

            if document is not None and len(document.text) >= 80:
                text = document.text
                snippet_only = False

        if not text:
            continue

        hits.append(
            KnowledgeHit(
                # 网页证据没有 MySQL chunk_id:用负数占位,避免与本地 id 冲突
                chunk_id=-(index + 1),
                document_id=0,
                content=text[:MAX_WEB_EVIDENCE_CHARS],
                score=float(getattr(hit, "score", 0.0) or 0.0),
                title=hit.title,
                source_url=hit.url,
                source_name=(urlparse(hit.url).hostname or ""),
                category="web",
                language=analysis.locale,
                page_number=None,
                published_at=hit.published_at,
                fetched_at=datetime.now(timezone.utc).replace(tzinfo=None),
                city_adcodes=tuple(analysis.explicit_adcodes),
                source_type="web",
            )
        )

        if snippet_only:
            warnings.append("snippet_only")

    status = WebStatus.OK if hits else WebStatus.EMPTY
    return WebRetrievalResult(hits=tuple(hits), status=status, warnings=tuple(sorted(set(warnings))))


def cache_key(query: str, provider_name: str) -> str:
    """缓存键只看公开查询与提供方,**不含任何个人化内容**。"""
    return hashlib.sha256(f"{provider_name}:{query}".encode("utf-8")).hexdigest()[:32]


__all__ = [
    "MAX_PER_DOMAIN",
    "WebRetrievalResult",
    "WebStatus",
    "cache_key",
    "merge_web_evidence",
    "rank_web_hits",
    "retrieve_web",
    "should_search_web",
]
