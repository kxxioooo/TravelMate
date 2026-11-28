"""消息引用的持久化(任务书《RAG》§11.1 的 ``GET /rag/citations/{message_id}``)。

为什么不给 ``messages`` 加列:
任务书 §5.6 要求迁移"只新增 RAG 表",不得改动既有表结构;
所以引用单独存一张表,通过 ``message_id`` 关联。

同一 ``message_id`` 下 ``ordinal`` 唯一,保证 ``[1] [2]`` 与来源一一对应。
"""

from datetime import datetime, timezone

from sqlalchemy import (
    BigInteger,
    Boolean,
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


class RagMessageCitation(Base):
    __tablename__ = "rag_message_citations"
    __table_args__ = (
        UniqueConstraint("message_id", "ordinal", name="uq_rag_citations_message_ordinal"),
        Index("ix_rag_citations_message", "message_id"),
    )

    id: Mapped[int] = mapped_column(
        BigInteger().with_variant(Integer, "sqlite"), primary_key=True, autoincrement=True
    )
    message_id: Mapped[int] = mapped_column(
        BigInteger().with_variant(Integer, "sqlite"),
        ForeignKey("messages.id"),
        nullable=False,
    )
    #: 与回答正文里的 [n] 对应
    ordinal: Mapped[int] = mapped_column(Integer, nullable=False)
    #: local / web / tool
    source_type: Mapped[str] = mapped_column(String(16), nullable=False, default="local")
    #: 本地是 chunk id 字符串,联网是 URL
    source_id: Mapped[str] = mapped_column(String(2048), nullable=False, default="")

    title: Mapped[str] = mapped_column(String(300), nullable=False, default="")
    url: Mapped[str | None] = mapped_column(String(2048), nullable=True)
    snippet: Mapped[str | None] = mapped_column(Text, nullable=True)
    published_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    retrieved_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    page_number: Mapped[int | None] = mapped_column(Integer, nullable=True)
    #: 是否来自本轮实时工具(而不是静态资料)
    is_current: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default="0"
    )

    created_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, default=_utcnow)

    def __repr__(self) -> str:  # pragma: no cover - 调试用
        return f"<RagMessageCitation message={self.message_id} ordinal={self.ordinal}>"
