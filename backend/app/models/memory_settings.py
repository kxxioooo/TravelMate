"""记忆授权开关:每个用户一行(任务书 §4.3 / §5.1)。

两个开关相互独立:
- `history_enabled`:是否允许把**其它会话**的用户消息检索给本轮回答用;
- `profile_learning_enabled`:是否允许从对话里抽取长期偏好进画像。

默认都是 False —— 用户主动授权前,不检索、不学习。
"""

from datetime import datetime, timezone

from sqlalchemy import BigInteger, Boolean, DateTime, ForeignKey, Integer
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base


def _utcnow() -> datetime:
    """统一的"不带时区的 UTC 现在"(MySQL DATETIME 不存 tzinfo)。"""
    return datetime.now(timezone.utc).replace(tzinfo=None)


class MemorySettings(Base):
    __tablename__ = "memory_settings"

    user_id: Mapped[int] = mapped_column(
        BigInteger().with_variant(Integer, "sqlite"),
        ForeignKey("users.id"),
        primary_key=True,
    )
    history_enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    profile_learning_enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)

    # 游标:只处理"此刻之后"的消息,清除记忆后旧记录不会被重新学回来(§5.3)
    learning_start_message_id: Mapped[int | None] = mapped_column(
        BigInteger().with_variant(Integer, "sqlite"), nullable=True
    )
    history_start_message_id: Mapped[int | None] = mapped_column(
        BigInteger().with_variant(Integer, "sqlite"), nullable=True
    )

    # 单调递增:前端/服务端用它判断"授权是否变化过",避免并发拿到过期快照
    revision: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, default=_utcnow, onupdate=_utcnow
    )

    def __repr__(self) -> str:  # pragma: no cover - 调试用
        return (
            f"<MemorySettings user_id={self.user_id} "
            f"history={self.history_enabled} learning={self.profile_learning_enabled}>"
        )
