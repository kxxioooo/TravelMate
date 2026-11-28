"""记忆来源(任务书 §5.1):一条记忆是从哪条消息/哪次显式偏好来的。

作用:
- 可追溯:用户能看到"这条记忆来自哪句话";
- 可清理:删除某条来源后,相关 inferred 条目要能失效(§5.3);
- `message_id` 可空:显式偏好、用户手填没有对应消息。
"""

from datetime import datetime, timezone

from sqlalchemy import (
    BigInteger,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
    UniqueConstraint,
)
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base


def _utcnow() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


class MemorySource(Base):
    __tablename__ = "memory_sources"
    __table_args__ = (
        # 同一份来源对同一条记忆只记一次
        UniqueConstraint("memory_item_id", "message_id", name="uq_memory_sources_item_message"),
        Index("ix_memory_sources_message_id", "message_id"),
    )

    id: Mapped[int] = mapped_column(
        BigInteger().with_variant(Integer, "sqlite"), primary_key=True, autoincrement=True
    )
    memory_item_id: Mapped[int] = mapped_column(
        BigInteger().with_variant(Integer, "sqlite"),
        ForeignKey("memory_items.id"),
        nullable=False,
    )
    #: 可空:explicit / manual 来源没有具体消息
    message_id: Mapped[int | None] = mapped_column(
        BigInteger().with_variant(Integer, "sqlite"),
        ForeignKey("messages.id"),
        nullable=True,
    )
    source_type: Mapped[str] = mapped_column(String(16), nullable=False, default="inferred")
    observed_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, default=_utcnow)

    def __repr__(self) -> str:  # pragma: no cover - 调试用
        return f"<MemorySource item={self.memory_item_id} message={self.message_id}>"
