"""已生成文档(任务书《AI Agent 文档生成》§10.2)。

关键设计:
- ``storage_key`` 是**私有相对对象名**(不含用户名/手机号/绝对路径),绝不返回前端;
- ``user_id`` / ``conversation_id`` 冗余存一份,便于严格的 owner 过滤;
- ``assistant_message_id`` 允许暂时为空:文件已生成但最终回复失败时,
  仍能让用户从"我的文件"列表找回(标记 ready 而未关联)。
"""

from __future__ import annotations

from datetime import datetime, timezone

from sqlalchemy import (
    BigInteger,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
)
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base


def _utcnow() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


class GeneratedDocument(Base):
    __tablename__ = "generated_documents"
    __table_args__ = (
        Index("ix_gen_docs_user_created", "user_id", "created_at"),
        Index("ix_gen_docs_user_expires_status", "user_id", "expires_at", "status"),
        Index("ix_gen_docs_assistant_message", "assistant_message_id"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    job_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("document_generation_jobs.id"), nullable=False
    )
    user_id: Mapped[int] = mapped_column(
        BigInteger().with_variant(Integer, "sqlite"), ForeignKey("users.id"), nullable=False
    )
    conversation_id: Mapped[int | None] = mapped_column(
        BigInteger().with_variant(Integer, "sqlite"),
        ForeignKey("conversations.id"),
        nullable=True,
    )
    #: 生成完成后关联到的 assistant 消息(可能短暂为空)
    assistant_message_id: Mapped[int | None] = mapped_column(
        BigInteger().with_variant(Integer, "sqlite"),
        ForeignKey("messages.id"),
        nullable=True,
    )

    filename: Mapped[str] = mapped_column(String(255), nullable=False)
    doc_format: Mapped[str] = mapped_column("format", String(8), nullable=False)
    mime_type: Mapped[str] = mapped_column(String(128), nullable=False)
    #: 私有存储相对对象名,绝不返回前端
    storage_key: Mapped[str] = mapped_column(String(300), nullable=False, default="")
    size_bytes: Mapped[int] = mapped_column(
        BigInteger().with_variant(Integer, "sqlite"), nullable=False, default=0
    )
    sha256: Mapped[str] = mapped_column(String(64), nullable=False, default="")
    template_version: Mapped[str] = mapped_column(String(64), nullable=False, default="")
    status: Mapped[str] = mapped_column(String(20), nullable=False, default="pending")

    created_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, default=_utcnow)
    expires_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    deleted_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    #: 最简描述(防止把整篇隐私正文存进表里)
    content_summary: Mapped[str] = mapped_column(String(500), nullable=False, default="")

    def __repr__(self) -> str:  # pragma: no cover - 调试用
        return f"<GeneratedDocument {self.id} {self.doc_format} {self.status}>"
