"""搜索提供方(任务书《RAG》§8.2)。

三种状态必须能被上层区分:
- ``DisabledSearchProvider``:没配置 / 没 Key → 明确返回"联网未启用",**不构造假链接**;
- ``TavilySearchProvider``:有 Key 才启用;
- 未实现的供应商:直接抛错,不静默降级。

供应商没给发布时间就是 ``None`` —— 绝不把 ``retrieved_at`` 冒充 ``published_at``。
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Optional, Protocol, Sequence, runtime_checkable

logger = logging.getLogger(__name__)

PROVIDER_NONE = "none"
PROVIDER_TAVILY = "tavily"


class SearchDisabled(RuntimeError):
    """联网检索被禁用(没有 Provider 或没有 Key)。"""


class SearchError(RuntimeError):
    """联网检索失败(超时 / 限流 / 供应商错误)。"""


@dataclass(frozen=True)
class SearchHit:
    """统一的搜索结果(与供应商无关)。"""

    title: str
    url: str
    snippet: str = ""
    published_at: Optional[datetime] = None
    provider: str = PROVIDER_NONE
    score: float = 0.0
    raw: dict[str, Any] = field(default_factory=dict)

    def to_payload(self) -> dict[str, Any]:
        return {
            "title": self.title,
            "url": self.url,
            "snippet": self.snippet,
            "published_at": self.published_at.isoformat() if self.published_at else None,
            "provider": self.provider,
            "score": round(float(self.score), 4),
        }


@runtime_checkable
class SearchProvider(Protocol):
    name: str
    enabled: bool

    async def search(self, query: str, max_results: int = 5) -> list[SearchHit]: ...


class DisabledSearchProvider:
    """联网未启用:任何 search 都抛 ``SearchDisabled``,由上层显示"未启用"。"""

    name = PROVIDER_NONE
    enabled = False

    async def search(self, query: str, max_results: int = 5) -> list[SearchHit]:
        raise SearchDisabled("联网检索未启用(WEB_SEARCH_PROVIDER=none 或缺少 API Key)")


class TavilySearchProvider:
    """Tavily 搜索(官方 HTTP API,不引入 SDK 依赖)。"""

    name = PROVIDER_TAVILY
    enabled = True

    def __init__(self, api_key: str, *, timeout: float = 8.0, max_results: int = 5) -> None:
        self._api_key = (api_key or "").strip()
        self._timeout = float(timeout)
        self._max_results = int(max_results)

    async def search(self, query: str, max_results: int = 5) -> list[SearchHit]:
        if not self._api_key:
            raise SearchDisabled("Tavily 缺少 API Key")

        text = (query or "").strip()
        if not text:
            return []

        limit = max(1, min(int(max_results or self._max_results), 10))

        try:
            import httpx
        except Exception as exc:  # noqa: BLE001
            raise SearchError("缺少 httpx,无法联网检索") from exc

        payload = {
            "api_key": self._api_key,
            "query": text,
            "max_results": limit,
            "include_answer": False,
            "include_raw_content": False,
            "search_depth": "basic",
        }

        try:
            async with httpx.AsyncClient(timeout=self._timeout) as client:
                response = await client.post("https://api.tavily.com/search", json=payload)
        except Exception as exc:  # noqa: BLE001
            raise SearchError(f"联网检索失败:{type(exc).__name__}") from exc

        if response.status_code >= 400:
            raise SearchError(f"联网检索失败:HTTP {response.status_code}")

        try:
            data = response.json()
        except Exception as exc:  # noqa: BLE001
            raise SearchError("联网检索返回非法 JSON") from exc

        hits: list[SearchHit] = []
        for item in data.get("results") or []:
            hit = normalize_search_hit(item, provider=self.name)
            if hit is not None:
                hits.append(hit)
        return hits[:limit]


def normalize_search_hit(raw: Any, *, provider: str = PROVIDER_NONE) -> Optional[SearchHit]:
    """校验并规范化一条搜索结果:只要 https、必须有标题与 URL。"""
    if not isinstance(raw, dict):
        return None

    url = str(raw.get("url") or "").strip()
    if not url.startswith("https://"):
        return None

    title = str(raw.get("title") or "").strip()
    if not title:
        return None

    published = _parse_datetime(raw.get("published_date") or raw.get("published_at"))

    return SearchHit(
        title=title[:300],
        url=url[:2048],
        snippet=str(raw.get("content") or raw.get("snippet") or "").strip()[:2000],
        published_at=published,
        provider=provider,
        score=float(raw.get("score") or 0.0),
        raw={k: v for k, v in raw.items() if k in {"score", "published_date"}},
    )


def get_search_provider(settings: Any) -> SearchProvider:
    """按配置返回搜索提供方;未知供应商直接报错,不静默降级。"""
    name = str(getattr(settings, "web_search_provider", PROVIDER_NONE) or "").strip().lower()
    api_key = str(getattr(settings, "tavily_api_key", "") or "").strip()
    enabled = bool(getattr(settings, "rag_web_enabled", False))
    timeout = float(getattr(settings, "web_search_timeout_seconds", 8.0) or 8.0)
    max_results = int(getattr(settings, "web_search_max_results", 5) or 5)

    if not enabled or name in {"", PROVIDER_NONE}:
        return DisabledSearchProvider()

    if name == PROVIDER_TAVILY:
        if not api_key:
            logger.warning("WEB_SEARCH_PROVIDER=tavily 但没有 TAVILY_API_KEY,按禁用处理")
            return DisabledSearchProvider()
        return TavilySearchProvider(api_key, timeout=timeout, max_results=max_results)

    raise SearchError(f"未知的 WEB_SEARCH_PROVIDER={name!r};支持 none / tavily")


def dedupe_hits(hits: Sequence[SearchHit]) -> list[SearchHit]:
    """按 URL(去掉尾部斜杠)去重,保留分数高的。"""
    best: dict[str, SearchHit] = {}
    for hit in hits:
        key = hit.url.rstrip("/").casefold()
        current = best.get(key)
        if current is None or hit.score > current.score:
            best[key] = hit
    return list(best.values())


def _parse_datetime(value: Any) -> Optional[datetime]:
    if value is None or value == "":
        return None
    if isinstance(value, datetime):
        return value
    text = str(value).strip()
    if not text:
        return None
    for fmt in ("%Y-%m-%d", "%Y-%m-%dT%H:%M:%S", "%Y-%m-%dT%H:%M:%SZ", "%Y/%m/%d"):
        try:
            return datetime.strptime(text[: len(fmt) + 2].strip(), fmt)
        except Exception:  # noqa: BLE001
            continue
    return None


__all__ = [
    "DisabledSearchProvider",
    "PROVIDER_NONE",
    "PROVIDER_TAVILY",
    "SearchDisabled",
    "SearchError",
    "SearchHit",
    "SearchProvider",
    "TavilySearchProvider",
    "dedupe_hits",
    "get_search_provider",
    "normalize_search_hit",
]
