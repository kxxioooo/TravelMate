"""检索编排(任务书《RAG》§9.4)。

一次问答里依次尝试,互不阻塞、逐个失败隔离:

    query analysis
    → 本地混合检索(文化/攻略知识)
    → 按需联网(时效性 / 本地证据不足)
    → 记忆适配器(个性化,尊重授权)
    → 实时事实工具提示(**不重复执行工具**)
    → EvidenceBundle(带状态与 warnings)

关键约束:
- ``user_id`` 由服务端传入,模型无法决定;
- 任何单条通道失败都只影响该通道,不把整轮问答打挂;
- ``RAG_ENABLED=false`` 时**完全不检索**,返回 ``disabled`` 状态。
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Any, Optional, Sequence

from sqlalchemy.orm import Session

from app.services.rag import evidence_service, local_retriever, memory_adapter, query_analyzer, realtime_facts_adapter, web_retriever
from app.services.rag.contracts import CityTag, EvidenceBundle, EvidenceItem, KnowledgeHit

logger = logging.getLogger(__name__)

STATUS_DISABLED = "disabled"
STATUS_OK = "ok"
STATUS_PARTIAL = "partial"
STATUS_EMPTY = "empty"
STATUS_UNAVAILABLE = "unavailable"


@dataclass(frozen=True)
class RetrievalOutcome:
    """检索结果 + 供上层使用的元信息。"""

    bundle: EvidenceBundle
    analysis: Any = None
    tool_hints: tuple[dict[str, Any], ...] = ()
    memory_context: Any = None


async def retrieve_all(
    question: str,
    db: Session,
    *,
    user_id: int,
    conversation_cities: Any = None,
    conversation_id: Optional[int] = None,
    locale: str = "zh-CN",
    settings: Any = None,
    embedding: Any = None,
    vectors: Any = None,
    index_version: Optional[str] = None,
    allow_web: bool = True,
    max_items: int = 6,
    max_chars: int = 6000,
    memory: Optional[memory_adapter.MemoryAdapter] = None,
) -> RetrievalOutcome:
    """RAG 检索总入口。"""
    if settings is None:
        from app.core.config import get_settings

        settings = get_settings()

    if not bool(getattr(settings, "rag_enabled", False)):
        return RetrievalOutcome(
            bundle=EvidenceBundle(status=STATUS_DISABLED, searched=False),
        )

    analysis = query_analyzer.analyze_query(question, conversation_cities, locale)

    if analysis.is_smalltalk:
        return RetrievalOutcome(
            bundle=EvidenceBundle(status=STATUS_EMPTY, searched=False),
            analysis=analysis,
        )

    hits: list[KnowledgeHit] = []
    warnings: list[str] = []
    searched = False
    statuses: list[str] = []

    # 1) 本地知识
    if bool(getattr(settings, "rag_local_enabled", True)) and analysis.needs_knowledge:
        searched = True
        try:
            local = local_retriever.retrieve_local(
                db,
                _request(question, analysis, locale, max_items),
                embedding=embedding,
                vectors=vectors,
                index_version=index_version,
                dense_top_k=int(getattr(settings, "rag_dense_top_k", 20) or 20),
                bm25_top_k=int(getattr(settings, "rag_bm25_top_k", 20) or 20),
                final_top_k=int(getattr(settings, "rag_final_top_k", max_items) or max_items),
                max_chars=max_chars,
                conversation_cities=conversation_cities,
            )
            hits.extend(local.hits)
            statuses.append(local.status)
            warnings.extend(local.warnings)
        except Exception as exc:  # noqa: BLE001 - 单通道失败隔离
            logger.warning("本地检索失败:%s", type(exc).__name__)
            warnings.append(f"local_failed:{type(exc).__name__}")
            statuses.append(STATUS_UNAVAILABLE)

    # 2) 按需联网
    if allow_web:
        provider = web_retriever.web_search_provider.get_search_provider(settings)
        if web_retriever.should_search_web(
            analysis,
            hits,
            web_enabled=bool(getattr(settings, "rag_web_enabled", False)),
            provider_enabled=bool(getattr(provider, "enabled", False)),
        ):
            searched = True
            try:
                web = await web_retriever.retrieve_web(
                    analysis, settings=settings, provider=provider
                )
                hits.extend(web.hits)
                statuses.append(web.status)
                warnings.extend(web.warnings)
            except Exception as exc:  # noqa: BLE001
                logger.warning("联网检索失败:%s", type(exc).__name__)
                warnings.append(f"web_failed:{type(exc).__name__}")
                statuses.append(web_retriever.WebStatus.UNAVAILABLE)

    # 3) 个性化(尊重授权)
    memory_context = None
    adapter = memory
    if bool(getattr(settings, "rag_memory_enabled", True)):
        if adapter is None:
            adapter = memory_adapter.build_memory_adapter(db, user_id)
        try:
            if analysis.needs_personalization:
                memory_context = adapter.build_personalization_context(question)
                # 历史证据不塞进公开知识证据里(它是私人数据,编号也不该混在一起)
                if memory_context is not None and memory_context.history:
                    warnings.append("personal_history_used")
        except Exception as exc:  # noqa: BLE001
            logger.warning("记忆适配失败:%s", type(exc).__name__)
            warnings.append(f"memory_failed:{type(exc).__name__}")

    # 4) 实时事实提示(只提示,不执行工具)
    tool_hints: tuple[dict[str, Any], ...] = ()
    if realtime_facts_adapter.is_realtime_fact_query(analysis):
        tool_hints = tuple(realtime_facts_adapter.get_factual_tool_hint(analysis))

    # 5) 组装证据
    items = evidence_service.to_evidence_items(hits)
    items, dropped = evidence_service.validate_evidence(items)
    items = evidence_service.limit_context_budget(items, max_chars)

    status = _combine_status(statuses, has_evidence=bool(items))
    return RetrievalOutcome(
        bundle=EvidenceBundle(
            items=tuple(items),
            searched=searched,
            status=status,
            warnings=tuple(sorted(set(warnings + dropped))),
            has_realtime_facts=bool(tool_hints),
        ),
        analysis=analysis,
        tool_hints=tool_hints,
        memory_context=memory_context,
    )


def _request(question: str, analysis: Any, locale: str, top_k: int):
    from app.services.rag.contracts import RetrievalRequest

    tags = tuple(
        CityTag(city_name=name, adcode=code)
        for name, code in zip(
            getattr(analysis, "explicit_city_names", ()) or (),
            getattr(analysis, "explicit_adcodes", ()) or (),
        )
    )
    return RetrievalRequest(
        question=question,
        city_tags=tags,
        locale=locale,
        top_k=top_k,
        allow_web=False,
    )


def _combine_status(statuses: Sequence[str], *, has_evidence: bool) -> str:
    if not statuses:
        return STATUS_EMPTY if not has_evidence else STATUS_OK
    if all(status == local_retriever.STATUS_DISABLED for status in statuses):
        return STATUS_DISABLED
    if not has_evidence:
        if local_retriever.STATUS_UNAVAILABLE in statuses:
            return STATUS_UNAVAILABLE
        return STATUS_EMPTY
    if any(status == local_retriever.STATUS_PARTIAL for status in statuses):
        return STATUS_PARTIAL
    if any(status in {local_retriever.STATUS_UNAVAILABLE, web_retriever.WebStatus.UNAVAILABLE} for status in statuses):
        return STATUS_PARTIAL
    return STATUS_OK


__all__ = [
    "RetrievalOutcome",
    "STATUS_DISABLED",
    "STATUS_EMPTY",
    "STATUS_OK",
    "STATUS_PARTIAL",
    "STATUS_UNAVAILABLE",
    "retrieve_all",
]
