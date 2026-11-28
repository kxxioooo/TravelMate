"""历史来源排除表(任务书 §4.3 / §5.1)。

用户删除某条历史来源后,该 message **不再参与**跨会话检索,也不再被重新抽取;
但原始聊天记录本身保留(用户仍可正常回看)。
"""

from datetime import datetime, timezone

from sqlalchemy import (
    BigInteger,
    DateTime,
    ForeignKey,
    Integer,
    UniqueConstraint,
)
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base


def _utcnow() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


class MemoryExclusion(Base):
    __tablename__ = "memory_exclusions"
    __table_args__ = (
        UniqueConstraint("user_id", "message_id", name="uq_memory_exclusions_user_message"),
    )

    id: Mapped[int] = mapped_column(
        BigInteger().with_variant(Integer, "sqlite"), primary_key=True, autoincrement=True
    )
    user_id: Mapped[int] = mapped_column(
        BigInteger().with_variant(Integer, "sqlite"), ForeignKey("users.id"), nullable=False
    )
    message_id: Mapped[int] = mapped_column(
        BigInteger().with_variant(Integer, "sqlite"),
        ForeignKey("messages.id"),
        nullable=False,
    )
    created_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, default=_utcnow)

    def __repr__(self) -> str:  # pragma: no cover - 调试用
        return f"<MemoryExclusion user_id={self.user_id} message_id={self.message_id}>"
