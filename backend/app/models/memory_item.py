"""长期记忆条目(任务书 §5.1)。

设计要点:
- `key` 是**受控语义键**(如 `food.avoids` / `budget.daily_cny`),不允许模型自由生成无限 key;
- `source_type`:explicit(来自显式偏好)/ manual(用户手填)/ inferred(从对话推断);
- `status`:pending(待用户确认,不进画像)/ active(生效)/ suppressed(已删除,值已清空);
- 删除不物理删行:保留 key 与状态,避免下次抽取又把它学回来(§5.1 末段)。
"""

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


class MemoryItem(Base):
    __tablename__ = "memory_items"
    __table_args__ = (
        # 同一用户同一语义键只保留一行:upsert 依据
        UniqueConstraint("user_id", "key", name="uq_memory_items_user_key"),
        Index("ix_memory_items_user_status", "user_id", "status"),
    )

    id: Mapped[int] = mapped_column(
        BigInteger().with_variant(Integer, "sqlite"), primary_key=True, autoincrement=True
    )
    user_id: Mapped[int] = mapped_column(
        BigInteger().with_variant(Integer, "sqlite"), ForeignKey("users.id"), nullable=False
    )
    key: Mapped[str] = mapped_column(String(64), nullable=False)
    #: JSON 文本(数组或对象)—— 用 Text 保持 MySQL/SQLite 一致,序列化在 service 层做
    value_json: Mapped[str] = mapped_column(Text, nullable=False, default="null")
    source_type: Mapped[str] = mapped_column(String(16), nullable=False, default="inferred")
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="pending")
    created_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, default=_utcnow)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, default=_utcnow, onupdate=_utcnow
    )
    confirmed_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    revision: Mapped[int] = mapped_column(Integer, nullable=False, default=1)

    def __repr__(self) -> str:  # pragma: no cover - 调试用
        return f"<MemoryItem user_id={self.user_id} key={self.key!r} status={self.status!r}>"
