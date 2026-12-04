"""ContextBundle:喂给模型的**结构化动态上下文**(任务书 §6.1)。

和 ``agent_service.build_agent_context()`` 的区别:
- 后者是**工具运行时**上下文(db / user_id / cities / locale);
- 本模块产出的是**回答生成**用的数据,最终被序列化成一条"非指令"的 user 消息。

红线:
1. 绝不把 DB Session、user_id、API key、ORM 对象序列化给模型;
2. 动态数据只保留必要字段(名称、证据文本、时间、来源编号、画像值);
3. 当前问题永远不能被裁剪掉;
4. 预算裁剪顺序:先砍低相关证据,再砍画像,最后才动标签与近期消息。
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field, replace
from typing import Any, Optional, Sequence

from sqlalchemy.orm import Session

from app.core.locale import DEFAULT_LOCALE
from app.services.memory import profile as profile_service
from app.services.memory import repository, retrieval

#: 与 Settings 里的 MEMORY_* 默认值保持一致(调用方可覆盖)
DEFAULT_RELATED_HISTORY = 5
DEFAULT_EXCERPT_CHARS = 300
DEFAULT_PROFILE_CHARS = 600
DEFAULT_CONTEXT_CHARS = 2500


@dataclass(frozen=True)
class ContextBundle:
    """本轮动态上下文(不可变;裁剪会返回新实例)。"""

    city_tags: tuple[dict[str, Any], ...] = ()
    recent_messages: tuple[dict[str, Any], ...] = ()
    related_history: tuple[dict[str, Any], ...] = ()
    profile: Optional[dict[str, Any]] = None
    knowledge: tuple[dict[str, Any], ...] = ()  # 本轮为空,RAG 迭代填充
    locale: str = DEFAULT_LOCALE
    memory_revision: int = 0

    @property
    def is_empty(self) -> bool:
        return not (
            self.city_tags
            or self.recent_messages
            or self.related_history
            or self.profile
            or self.knowledge
        )

    def to_payload(self) -> dict[str, Any]:
        """结构化载荷(键名与系统提示词里"动态参考数据"的说明一致)。"""
        return {
            "conversation_city_tags": [dict(tag) for tag in self.city_tags],
            "related_history": [dict(item) for item in self.related_history],
            "user_profile": dict(self.profile) if self.profile else None,
            "knowledge_evidence": [dict(item) for item in self.knowledge],
            "locale": self.locale,
        }


def _city_tag_payload(cities: Sequence[Any]) -> list[dict[str, Any]]:
    tags: list[dict[str, Any]] = []
    for city in cities or []:
        if isinstance(city, dict):
            name = city.get("city_name")
            adcode = city.get("adcode")
        else:
            name = getattr(city, "city_name", None)
            adcode = getattr(city, "adcode", None)
        if not name:
            continue
        tags.append({"city_name": str(name), "adcode": str(adcode or "")})
    return tags


def _trim_text(text: Any, limit: int) -> str:
    value = str(text or "").strip()
    if limit > 0 and len(value) > limit:
        return value[: max(0, limit - 1)] + "…"
    return value


def build_context_bundle(
    db: Session,
    user_id: int,
    conversation: Any,
    question: str,
    recent_history: Optional[Sequence[dict]] = None,
    *,
    locale: str = DEFAULT_LOCALE,
    settings: Optional[repository.SettingsSnapshot] = None,
    history_sharing_enabled: bool = False,
    profile_learning_enabled: bool = False,
    related_history_limit: int = DEFAULT_RELATED_HISTORY,
    excerpt_chars: int = DEFAULT_EXCERPT_CHARS,
    profile_chars: int = DEFAULT_PROFILE_CHARS,
    include_profile: bool = True,
) -> ContextBundle:
    """装配本轮上下文。任何子步骤失败都只让对应部分为空,不抛错。

    记忆授权以**会话创建时的不可变快照**为准:
    - ``history_sharing_enabled=False`` 时**不调用**跨会话历史召回,结果为空;
    - ``profile_learning_enabled=False`` 时**不读取/注入**画像摘要。
    用户级 MemorySettings 只保留给旧数据兼容与来源排除,不能覆盖会话快照。
    """
    snapshot = settings or repository.get_settings_snapshot(db, user_id)

    city_tags = _city_tag_payload(getattr(conversation, "cities", []) or [])

    recent: list[dict[str, Any]] = []
    for item in recent_history or []:
        role = str(item.get("role") or "")
        content = str(item.get("content") or "")
        if role not in {"user", "assistant"} or not content:
            continue
        recent.append({"role": role, "content": content})

    related: list[dict[str, Any]] = []
    if history_sharing_enabled:
        history_hits = retrieval.retrieve(
            db,
            user_id,
            getattr(conversation, "id", None),
            question,
            recent_history=recent_history,
            city_tags=city_tags,
            settings_snapshot=snapshot,
            top_k=related_history_limit,
            excerpt_max_chars=excerpt_chars,
        )
        for hit in history_hits:
            payload = hit.to_payload()
            payload["excerpt"] = _trim_text(payload.get("excerpt"), excerpt_chars)
            related.append(payload)

    profile_payload: Optional[dict[str, Any]] = None
    if include_profile and profile_learning_enabled:
        context_profile = profile_service.get_profile_for_context(db, user_id, question)
        if context_profile is not None:
            profile_payload = context_profile.to_payload()
            if profile_chars > 0:
                profile_payload["summary"] = _trim_text(
                    profile_payload.get("summary"), profile_chars
                )

    return ContextBundle(
        city_tags=tuple(city_tags),
        recent_messages=tuple(recent),
        related_history=tuple(related),
        profile=profile_payload,
        locale=locale,
        memory_revision=int(snapshot.revision or 0),
    )


def serialize_context(bundle: ContextBundle) -> str:
    """序列化成结构化 JSON(用 json.dumps,禁止手工拼接未转义字符串)。"""
    return json.dumps(bundle.to_payload(), ensure_ascii=False)


def fit_context_budget(
    bundle: ContextBundle,
    question: str,
    limit: int = DEFAULT_CONTEXT_CHARS,
) -> ContextBundle:
    """按字符预算裁剪动态上下文。

    ``question`` 只用于衡量当前问题的体量,**永远不参与裁剪**。
    裁剪顺序:低相关证据 → 画像 → 城市标签(最后才动)。
    """
    if limit <= 0:
        return replace(bundle, related_history=(), profile=None, knowledge=())

    question_len = len(question or "")
    budget = max(200, limit - question_len)

    related = list(bundle.related_history)
    profile_payload = dict(bundle.profile) if bundle.profile else None
    knowledge = list(bundle.knowledge)

    def current_len() -> int:
        sample = replace(
            bundle,
            related_history=tuple(related),
            profile=profile_payload,
            knowledge=tuple(knowledge),
        )
        return len(serialize_context(sample))

    # 1) 先砍最不相关的证据(已按分数降序)
    while related and current_len() > budget:
        related.pop()

    # 2) 再砍知识证据
    while knowledge and current_len() > budget:
        knowledge.pop()

    # 3) 再砍画像(先砍 summary,再整体丢弃)
    if profile_payload is not None and current_len() > budget:
        profile_payload.pop("summary", None)
    while profile_payload and current_len() > budget:
        profile_payload.pop(next(iter(profile_payload)))

    return replace(
        bundle,
        related_history=tuple(related),
        profile=profile_payload,
        knowledge=tuple(knowledge),
    )
