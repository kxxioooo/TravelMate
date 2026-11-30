"""每个用户的助手功能开关(任务书 v0.3.5 §6.3)。

只存**用户选择**,不存服务端能力:
- 跨会话历史共享 / 画像学习 → 继续用现有 `memory_settings`(不重复建表);
- 联网搜索 / 多智能体辩论 → 这张表。

默认值按任务书:联网 **关**、辩论 **开**。
没有行时由 service 返回默认值(懒创建,幂等),不读别的用户。
"""

from __future__ import annotations

from datetime import datetime, timezone

from sqlalchemy import BigInteger, Boolean, DateTime, ForeignKey, Integer
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base


def _utcnow() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


class AssistantSettings(Base):
    __tablename__ = "assistant_settings"

    #: 与 `users.id` 完全一致:MySQL 上是 BIGINT,SQLite 用 INTEGER 才能自增
    user_id: Mapped[int] = mapped_column(
        BigInteger().with_variant(Integer, "sqlite"),
        ForeignKey("users.id", ondelete="CASCADE"),
        primary_key=True,
    )
    web_search_enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    multi_agent_debate_enabled: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=True
    )
    updated_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, default=_utcnow)
    #: 乐观并发控制:客户端带来的旧 revision 不能覆盖新值
    revision: Mapped[int] = mapped_column(Integer, nullable=False, default=0)

    def __repr__(self) -> str:  # pragma: no cover - 调试用
        return (
            f"<AssistantSettings user={self.user_id} web={self.web_search_enabled} "
            f"debate={self.multi_agent_debate_enabled} rev={self.revision}>"
        )
