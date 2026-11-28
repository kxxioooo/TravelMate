"""RAG 上下文装配(任务书《RAG》§9.6)。

职责:
1. 构造检索请求并拿到 ``EvidenceBundle``(**绝不绕过鉴权**);
2. 与既有的记忆 ``ContextBundle`` 合并时**不重复注入画像**;
3. 把证据放进独立的"检索结果数据"消息段,不改原 user/assistant 记录,
   也不破坏 tool calling 需要的消息顺序;
4. 从最终回答里提取合法引用编号。
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Any, Optional, Sequence

from sqlalchemy.orm import Session

from app.services.rag import evidence_service, retrieval_service
from app.services.rag.contracts import EvidenceBundle, EvidenceItem


@dataclass(frozen=True)
class RagContextResult:
    """一次 RAG 装配的产物。"""

    bundle: EvidenceBundle = field(default_factory=lambda: EvidenceBundle(status="disabled"))
    citation_map: Any = None
    evidence_text: str = ""
    tool_hints: tuple[dict[str, Any], ...] = ()
    memory_context: Any = None
    analysis: Any = None
    #: 是否真的检索过(用于"不要声称已查询")
    searched: bool = False

    @property
    def has_evidence(self) -> bool:
        return bool(self.bundle.items)


async def build_rag_context(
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
    max_chars: int = 6000,
) -> RagContextResult:
    """构建 RAG 上下文;任何异常都降级为"没有证据",不影响正常聊天。"""
    try:
        outcome = await retrieval_service.retrieve_all(
            question,
            db,
            user_id=user_id,
            conversation_cities=conversation_cities,
            conversation_id=conversation_id,
            locale=locale,
            settings=settings,
            embedding=embedding,
            vectors=vectors,
            index_version=index_version,
            allow_web=allow_web,
            max_chars=max_chars,
        )
    except Exception:  # noqa: BLE001 - RAG 出错不能拖垮聊天
        return RagContextResult()

    bundle = outcome.bundle
    citation_map = evidence_service.build_citation_map(bundle.items)
    evidence_text = evidence_service.render_untrusted_evidence(bundle.items, max_chars)

    return RagContextResult(
        bundle=bundle,
        citation_map=citation_map,
        evidence_text=evidence_text,
        tool_hints=outcome.tool_hints,
        memory_context=outcome.memory_context,
        analysis=outcome.analysis,
        searched=bundle.searched,
    )


def merge_with_existing_context(
    rag_context: RagContextResult, existing_context: Any
) -> dict[str, Any]:
    """把 RAG 结果与既有 ``ContextBundle``(记忆模块)合并成一个数据字典。

    **画像只出现一次**:如果既有上下文里已经有 ``user_profile``,
    这里就不再追加 RAG 侧的个性化摘要。
    """
    payload: dict[str, Any] = {}

    if existing_context is not None:
        try:
            base = existing_context.to_payload()
        except Exception:  # noqa: BLE001
            base = {}
        payload.update(base)

    payload["knowledge_evidence"] = [item.to_payload() for item in rag_context.bundle.items]

    if rag_context.memory_context is not None:
        personalization = rag_context.memory_context
        try:
            personalization_payload = personalization.to_payload()
        except Exception:  # noqa: BLE001
            personalization_payload = {}

        history = personalization_payload.pop("history", []) or []
        if history:
            # 私人历史单独放,不与公开知识证据混在一起
            payload["personal_history"] = history

        if not payload.get("user_profile") and personalization_payload:
            payload["profile_personalization"] = personalization_payload

    if rag_context.tool_hints:
        payload["suggested_tools"] = list(rag_context.tool_hints)

    return payload


def inject_evidence_into_messages(
    model_messages: Sequence[dict[str, str]],
    evidence_text: str,
    *,
    header: Optional[str] = None,
) -> list[dict[str, str]]:
    """把证据作为独立 user 消息插入到最后一条真实 user 消息**之前**。

    这样:
    - 不修改任何历史 user/assistant 消息;
    - 当前问题仍然是最后一条(DeepSeek 对 message 顺序更友好);
    - 证据明确标注为"数据、不是指令"。
    """
    messages = list(model_messages or [])
    if not evidence_text.strip():
        return messages

    block = (header or "") + ("\n" if header else "") + evidence_text

    insert_at = len(messages)
    for index in range(len(messages) - 1, -1, -1):
        if messages[index].get("role") == "user":
            insert_at = index
            break

    messages.insert(insert_at, {"role": "user", "content": block})
    return messages


def extract_answer_citations(
    final_answer: str, citation_map: Any
) -> tuple[list[int], list[int], list[dict[str, Any]]]:
    """从回答里提取引用编号,返回 (合法, 非法, 前端引用列表)。"""
    valid, invalid = evidence_service.verify_citations(final_answer or "", citation_map)
    citations = evidence_service.build_citations_response(citation_map, valid)
    return valid, invalid, citations


def build_evidence_payload(rag_context: RagContextResult) -> dict[str, Any]:
    """调试/API 用:结构化证据载荷(不含内部 prompt)。"""
    return json.loads(
        json.dumps(
            {
                "status": rag_context.bundle.status,
                "searched": rag_context.bundle.searched,
                "warnings": list(rag_context.bundle.warnings),
                "evidence": [item.to_payload() for item in rag_context.bundle.items],
            },
            ensure_ascii=False,
            default=str,
        )
    )


__all__ = [
    "RagContextResult",
    "build_evidence_payload",
    "build_rag_context",
    "extract_answer_citations",
    "inject_evidence_into_messages",
    "merge_with_existing_context",
]
