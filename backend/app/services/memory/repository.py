"""私有数据的读写与 owner 校验(任务书 §4.3 / §5.1)。

铁律:
1. 任何函数都必须带 ``user_id``,且 user_id 只能来自认证层(current_user.id);
2. 按 message_id 读消息时必须 join ``conversations`` 再校验 ``user_id``,禁止裸查;
3. 被用户排除(exclusions)的消息不参与检索,也不重新抽取,但原始记录保留。
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Iterable, Optional, Sequence

from sqlalchemy import exists, select
from sqlalchemy.orm import Session

from app.models.conversation import Conversation
from app.models.memory_exclusion import MemoryExclusion
from app.models.memory_item import MemoryItem
from app.models.memory_settings import MemorySettings
from app.models.memory_source import MemorySource
from app.models.message import Message
from app.models.user_profile import UserProfile


def _utcnow() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


@dataclass(frozen=True)
class HistoryCandidate:
    """跨会话历史候选(只含检索需要的字段,不带 ORM 对象)。"""

    message_id: int
    conversation_id: int
    created_at: Optional[datetime]
    content: str


@dataclass(frozen=True)
class SettingsSnapshot:
    """一次读取的授权快照(含 revision,便于并发时判断是否过期)。"""

    history_enabled: bool
    profile_learning_enabled: bool
    revision: int
    learning_start_message_id: Optional[int]
    history_start_message_id: Optional[int]


# --------------------------------------------------------------------------- #
# 授权设置
# --------------------------------------------------------------------------- #
def get_settings_row(db: Session, user_id: int, *, create: bool = True) -> Optional[MemorySettings]:
    """读取(必要时惰性创建)该用户的授权行。默认两个开关都是 False。"""
    row = db.get(MemorySettings, user_id)
    if row is not None or not create:
        return row

    row = MemorySettings(user_id=user_id, history_enabled=False, profile_learning_enabled=False)
    db.add(row)
    try:
        db.commit()
    except Exception:  # noqa: BLE001 - 并发首建时唯一键冲突是正常的
        db.rollback()
        row = db.get(MemorySettings, user_id)
    else:
        db.refresh(row)
    return row


def get_settings_snapshot(db: Session, user_id: int) -> SettingsSnapshot:
    """拿一份只读快照;不做写入,避免读路径上产生事务。"""
    row = get_settings_row(db, user_id, create=False)
    if row is None:
        return SettingsSnapshot(False, False, 0, None, None)
    return SettingsSnapshot(
        history_enabled=bool(row.history_enabled),
        profile_learning_enabled=bool(row.profile_learning_enabled),
        revision=int(row.revision or 0),
        learning_start_message_id=row.learning_start_message_id,
        history_start_message_id=row.history_start_message_id,
    )


# --------------------------------------------------------------------------- #
# 跨会话历史候选
# --------------------------------------------------------------------------- #
def fetch_history_candidates(
    db: Session,
    user_id: int,
    current_conversation_id: Optional[int],
    *,
    since_days: int = 180,
    limit: int = 500,
    since_message_id: Optional[int] = None,
) -> list[HistoryCandidate]:
    """取"同一用户、其它会话、用户本人发的、未被排除"的历史消息。

    只取 ``role == 'user'``:助手的回答不能当作用户事实来源(任务书 §4.1)。
    """
    since = _utcnow() - timedelta(days=max(1, since_days))

    exclusions = select(MemoryExclusion.id).where(
        MemoryExclusion.user_id == user_id,
        MemoryExclusion.message_id == Message.id,
    )

    stmt = (
        select(Message.id, Message.conversation_id, Message.created_at, Message.content)
        .join(Conversation, Conversation.id == Message.conversation_id)
        .where(
            Conversation.user_id == user_id,
            Message.role == "user",
            Message.created_at >= since,
            ~exists(exclusions),
        )
        .order_by(Message.created_at.desc(), Message.id.desc())
        .limit(max(1, limit))
    )

    if current_conversation_id is not None:
        stmt = stmt.where(Conversation.id != current_conversation_id)
    if since_message_id is not None:
        stmt = stmt.where(Message.id > since_message_id)

    return [
        HistoryCandidate(
            message_id=row[0],
            conversation_id=row[1],
            created_at=row[2],
            content=row[3] or "",
        )
        for row in db.execute(stmt).all()
    ]


def get_owned_message(db: Session, user_id: int, message_id: int) -> Optional[Message]:
    """按 message_id 取消息,但**必须**通过会话归属校验(禁止裸查)。"""
    stmt = (
        select(Message)
        .join(Conversation, Conversation.id == Message.conversation_id)
        .where(Message.id == message_id, Conversation.user_id == user_id)
    )
    return db.scalar(stmt)


def list_history_sources(
    db: Session, user_id: int, *, limit: int = 50, offset: int = 0
) -> list[dict]:
    """管理页用:当前用户可管理的历史来源(带排除状态)。

    只返回自己会话里的 user 消息,不返回他人数据。
    """
    exclusion = (
        select(MemoryExclusion.id)
        .where(
            MemoryExclusion.user_id == user_id,
            MemoryExclusion.message_id == Message.id,
        )
        .exists()
    )
    stmt = (
        select(
            Message.id,
            Message.conversation_id,
            Message.created_at,
            Message.content,
            exclusion.label("excluded"),
        )
        .join(Conversation, Conversation.id == Message.conversation_id)
        .where(Conversation.user_id == user_id, Message.role == "user")
        .order_by(Message.created_at.desc(), Message.id.desc())
        .offset(max(0, offset))
        .limit(max(1, min(limit, 100)))
    )
    rows = db.execute(stmt).all()
    return [
        {
            "message_id": row[0],
            "conversation_id": row[1],
            "created_at": row[2],
            "preview": (row[3] or "")[:120],
            "excluded": bool(row[4]),
        }
        for row in rows
    ]


# --------------------------------------------------------------------------- #
# 排除
# --------------------------------------------------------------------------- #
def is_excluded(db: Session, user_id: int, message_id: int) -> bool:
    stmt = select(MemoryExclusion.id).where(
        MemoryExclusion.user_id == user_id, MemoryExclusion.message_id == message_id
    )
    return db.scalar(stmt) is not None


def add_exclusion(db: Session, user_id: int, message_id: int) -> MemoryExclusion:
    """把一条消息加入排除表(幂等)。"""
    existing = db.scalar(
        select(MemoryExclusion).where(
            MemoryExclusion.user_id == user_id, MemoryExclusion.message_id == message_id
        )
    )
    if existing is not None:
        return existing

    row = MemoryExclusion(user_id=user_id, message_id=message_id)
    db.add(row)
    db.flush()
    return row


# --------------------------------------------------------------------------- #
# 记忆条目 / 来源 / 画像
# --------------------------------------------------------------------------- #
def get_item(db: Session, user_id: int, item_id: int) -> Optional[MemoryItem]:
    stmt = select(MemoryItem).where(MemoryItem.user_id == user_id, MemoryItem.id == item_id)
    return db.scalar(stmt)


def get_item_by_key(db: Session, user_id: int, key: str) -> Optional[MemoryItem]:
    stmt = select(MemoryItem).where(MemoryItem.user_id == user_id, MemoryItem.key == key)
    return db.scalar(stmt)


def list_items(
    db: Session,
    user_id: int,
    *,
    status: Optional[str] = None,
    limit: int = 50,
    offset: int = 0,
) -> list[MemoryItem]:
    stmt = select(MemoryItem).where(MemoryItem.user_id == user_id)
    if status:
        stmt = stmt.where(MemoryItem.status == status)
    stmt = stmt.order_by(MemoryItem.updated_at.desc(), MemoryItem.id.desc())
    stmt = stmt.offset(max(0, offset)).limit(max(1, min(limit, 100)))
    return list(db.scalars(stmt))


def list_active_items(db: Session, user_id: int) -> list[MemoryItem]:
    stmt = (
        select(MemoryItem)
        .where(MemoryItem.user_id == user_id, MemoryItem.status == "active")
        .order_by(MemoryItem.key)
    )
    return list(db.scalars(stmt))


def list_sources(db: Session, item_id: int) -> list[MemorySource]:
    stmt = (
        select(MemorySource)
        .where(MemorySource.memory_item_id == item_id)
        .order_by(MemorySource.observed_at.desc())
    )
    return list(db.scalars(stmt))


def sources_for_items(db: Session, item_ids: Sequence[int]) -> list[MemorySource]:
    if not item_ids:
        return []
    stmt = select(MemorySource).where(MemorySource.memory_item_id.in_(list(item_ids)))
    return list(db.scalars(stmt))


def upsert_source(
    db: Session,
    *,
    user_id: int,
    item_id: int,
    message_id: Optional[int],
    source_type: str = "inferred",
) -> Optional[MemorySource]:
    """记一条来源(同一 item+message 幂等),并校验 item 属于该用户。"""
    item = db.get(MemoryItem, item_id)
    if item is None or item.user_id != user_id:
        return None

    if message_id is not None:
        existing = db.scalar(
            select(MemorySource).where(
                MemorySource.memory_item_id == item_id,
                MemorySource.message_id == message_id,
            )
        )
        if existing is not None:
            return existing

    row = MemorySource(
        memory_item_id=item_id, message_id=message_id, source_type=source_type
    )
    db.add(row)
    db.flush()
    return row


def delete_sources_for_message(db: Session, user_id: int, message_id: int) -> list[int]:
    stmt = (
        select(MemorySource)
        .join(MemoryItem, MemoryItem.id == MemorySource.memory_item_id)
        .where(MemoryItem.user_id == user_id, MemorySource.message_id == message_id)
    )
    rows = list(db.scalars(stmt))
    affected = sorted({row.memory_item_id for row in rows})
    for row in rows:
        db.delete(row)
    db.flush()
    return affected


def get_profile(db: Session, user_id: int) -> Optional[UserProfile]:
    return db.get(UserProfile, user_id)


def upsert_profile(
    db: Session, user_id: int, *, summary: str, profile_json: str
) -> UserProfile:
    """写入画像;内容没变就不递增 version(避免无意义的缓存失效)。"""
    row = db.get(UserProfile, user_id)
    if row is None:
        row = UserProfile(
            user_id=user_id, summary=summary, profile_json=profile_json, version=1
        )
        db.add(row)
        db.flush()
        return row

    if row.summary == summary and row.profile_json == profile_json:
        return row

    row.summary = summary
    row.profile_json = profile_json
    row.version = int(row.version or 0) + 1
    db.flush()
    return row


def max_own_message_id(db: Session, user_id: int) -> Optional[int]:
    """当前用户自己消息里最大的 id(用于设置"只学这之后"的游标)。"""
    stmt = (
        select(Message.id)
        .join(Conversation, Conversation.id == Message.conversation_id)
        .where(Conversation.user_id == user_id)
        .order_by(Message.id.desc())
        .limit(1)
    )
    return db.scalar(stmt)


def iter_user_messages_after(
    db: Session, user_id: int, message_id: Optional[int], *, limit: int = 200
) -> Iterable[Message]:
    """按 id 升序取该用户 id 大于游标的 user 消息(重建/回填用)。"""
    stmt = (
        select(Message)
        .join(Conversation, Conversation.id == Message.conversation_id)
        .where(Conversation.user_id == user_id, Message.role == "user")
        .order_by(Message.id)
        .limit(max(1, limit))
    )
    if message_id is not None:
        stmt = stmt.where(Message.id > message_id)
    return db.scalars(stmt)
