"""记忆适配器(任务书《RAG》§9.1)。

**只做适配,绝不复制既有逻辑**:画像、跨会话历史、授权开关全部来自已经实现的
``app.services.memory``(上一份任务书的产物)。

三条红线:
1. 关闭授权后强制不召回;
2. 不额外保存第二份"RAG 用户画像";
3. 用户历史绝不写入公共知识库 / Milvus。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Optional, Sequence

from sqlalchemy.orm import Session


@dataclass(frozen=True)
class MemoryPermissions:
    """授权状态快照(带 revision 便于判断是否过期)。"""

    history_enabled: bool = False
    profile_learning_enabled: bool = False
    revision: int = 0

    @property
    def any_enabled(self) -> bool:
        return self.history_enabled or self.profile_learning_enabled


@dataclass(frozen=True)
class ProfileSnippet:
    """精简画像(只含旅行相关字段)。"""

    summary: str = ""
    data: dict[str, Any] = field(default_factory=dict)
    version: int = 0
    updated_at: Optional[datetime] = None


@dataclass(frozen=True)
class HistorySnippet:
    """一条历史证据(保留原 conversation_id,便于审计与隔离)。"""

    message_id: int
    conversation_id: int
    excerpt: str
    created_at: Optional[datetime] = None
    score: float = 0.0


@dataclass(frozen=True)
class PersonalizationContext:
    """喂给模型的个性化片段(标注来源类型,不当成事实)。"""

    summary: str = ""
    interests: tuple[str, ...] = ()
    food_likes: tuple[str, ...] = ()
    food_avoids: tuple[str, ...] = ()
    daily_budget: Optional[dict[str, Any]] = None
    pace: Optional[str] = None
    history: tuple[HistorySnippet, ...] = ()

    def to_payload(self) -> dict[str, Any]:
        return {
            "summary": self.summary,
            "interests": list(self.interests),
            "food_likes": list(self.food_likes),
            "food_avoids": list(self.food_avoids),
            "daily_budget": self.daily_budget,
            "pace": self.pace,
            "history": [
                {
                    "message_id": item.message_id,
                    "conversation_id": item.conversation_id,
                    "excerpt": item.excerpt,
                    "created_at": item.created_at.isoformat() if item.created_at else None,
                }
                for item in self.history
            ],
        }


class MemoryAdapter:
    """把既有记忆模块适配成 RAG 需要的接口。"""

    def __init__(self, db: Session, user_id: int) -> None:
        self._db = db
        self._user_id = int(user_id)

    # -- 授权 -------------------------------------------------------------- #
    def get_memory_permissions(self) -> MemoryPermissions:
        from app.services.memory import repository

        snapshot = repository.get_settings_snapshot(self._db, self._user_id)
        return MemoryPermissions(
            history_enabled=snapshot.history_enabled,
            profile_learning_enabled=snapshot.profile_learning_enabled,
            revision=snapshot.revision,
        )

    # -- 画像 -------------------------------------------------------------- #
    def get_profile_summary(self) -> Optional[ProfileSnippet]:
        from app.services.memory import profile as profile_service
        from app.services.memory import repository

        permissions = self.get_memory_permissions()
        if not permissions.profile_learning_enabled:
            # 关闭学习 → 不注入画像(显式偏好仍由既有 ContextBundle 负责)
            return None

        row = repository.get_profile(self._db, self._user_id)
        if row is None:
            return None

        return ProfileSnippet(
            summary=row.summary or "",
            data=_safe_json(row.profile_json),
            version=int(row.version or 0),
            updated_at=row.updated_at,
        )

    # -- 跨会话历史 -------------------------------------------------------- #
    def retrieve_related_history(
        self, query: str, limit: int = 5, conversation_id: Optional[int] = None
    ) -> list[HistorySnippet]:
        from app.services.memory import retrieval

        permissions = self.get_memory_permissions()
        if not permissions.history_enabled:
            return []

        hits = retrieval.retrieve(
            self._db,
            self._user_id,
            conversation_id,
            query,
            top_k=max(1, min(int(limit), 10)),
        )
        return [
            HistorySnippet(
                message_id=hit.message_id,
                conversation_id=hit.conversation_id,
                excerpt=hit.excerpt,
                created_at=hit.created_at,
                score=hit.score,
            )
            for hit in hits
        ]

    # -- 组装 -------------------------------------------------------------- #
    def build_personalization_context(
        self, query: str, *, limit: int = 5
    ) -> PersonalizationContext:
        profile = self.get_profile_summary()
        history = self.retrieve_related_history(query, limit=limit)

        if profile is None and not history:
            return PersonalizationContext()

        data = profile.data if profile else {}
        return PersonalizationContext(
            summary=profile.summary if profile else "",
            interests=tuple(_as_list(data.get("attraction.interests"))),
            food_likes=tuple(_as_list(data.get("food.likes"))),
            food_avoids=tuple(_as_list(data.get("food.avoids"))),
            daily_budget=data.get("budget.daily_cny") if isinstance(data, dict) else None,
            pace=data.get("pace.style") or data.get("preference.travel_pace"),
            history=tuple(history),
        )


def build_memory_adapter(db: Session, user_id: int) -> MemoryAdapter:
    return MemoryAdapter(db, user_id)


def empty_memory_adapter() -> MemoryAdapter:
    """测试用:没有任何授权、不读他人的数据。"""

    class _Empty(MemoryAdapter):
        def __init__(self) -> None:  # noqa: D107 - 故意不持有 db
            self._db = None
            self._user_id = 0

        def get_memory_permissions(self) -> MemoryPermissions:
            return MemoryPermissions()

        def get_profile_summary(self) -> Optional[ProfileSnippet]:
            return None

        def retrieve_related_history(self, query: str, limit: int = 5, conversation_id: Optional[int] = None) -> list[HistorySnippet]:
            return []

    return _Empty()


def _safe_json(raw: Any) -> dict[str, Any]:
    import json

    if isinstance(raw, dict):
        return raw
    try:
        value = json.loads(raw) if isinstance(raw, str) else {}
        return value if isinstance(value, dict) else {}
    except Exception:  # noqa: BLE001
        return {}


def _as_list(value: Any) -> list[str]:
    if value is None:
        return []
    items = value if isinstance(value, list) else [value]
    return [str(item) for item in items if str(item).strip()]


__all__ = [
    "HistorySnippet",
    "MemoryAdapter",
    "MemoryPermissions",
    "PersonalizationContext",
    "ProfileSnippet",
    "build_memory_adapter",
    "empty_memory_adapter",
]
