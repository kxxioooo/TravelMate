"""文档生成任务(任务书《AI Agent 文档生成》§10.1)。

Job 是"一次生成请求"的状态机载体:
``pending → running → succeeded | failed | cancelled``。

ID 用 UUID 字符串(与 Artifact 一致),便于在 URL 里使用且不可枚举。
"""

from __future__ import annotations

import uuid
from datetime import datetime, timezone

from sqlalchemy import (
    BigInteger,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
)
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base


def _utcnow() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def new_uuid() -> str:
    return str(uuid.uuid4())


class DocumentGenerationJob(Base):
    __tablename__ = "document_generation_jobs"
    __table_args__ = (
        UniqueConstraint("user_id", "idempotency_key", name="uq_doc_jobs_user_idem"),
        Index("ix_doc_jobs_user_created", "user_id", "created_at"),
        Index("ix_doc_jobs_conversation_created", "conversation_id", "created_at"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_uuid)
    user_id: Mapped[int] = mapped_column(
        BigInteger().with_variant(Integer, "sqlite"), ForeignKey("users.id"), nullable=False
    )
    conversation_id: Mapped[int] = mapped_column(
        BigInteger().with_variant(Integer, "sqlite"),
        ForeignKey("conversations.id"),
        nullable=False,
    )
    #: 发起本次生成的那条用户消息(校验属于本会话/本人)
    request_message_id: Mapped[int | None] = mapped_column(
        BigInteger().with_variant(Integer, "sqlite"),
        ForeignKey("messages.id"),
        nullable=True,
    )
    requested_format: Mapped[str] = mapped_column(String(8), nullable=False, default="docx")
    template_id: Mapped[str] = mapped_column(String(64), nullable=False, default="")
    #: 幂等键:同一用户 + 同一轮 + 同一格式 + 同一请求文本 → 复用同一个 Job
    idempotency_key: Mapped[str] = mapped_column(String(128), nullable=False, default="")
    status: Mapped[str] = mapped_column(String(20), nullable=False, default="pending")
    error_code: Mapped[str | None] = mapped_column(String(64), nullable=True)

    created_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, default=_utcnow)
    started_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    #: 只保存必要的脱敏字段(城市/天数/格式),不存完整隐私对话
    requirements_json: Mapped[str | None] = mapped_column(Text, nullable=True)

    def __repr__(self) -> str:  # pragma: no cover - 调试用
        return f"<DocumentGenerationJob {self.id} {self.requested_format} {self.status}>"
