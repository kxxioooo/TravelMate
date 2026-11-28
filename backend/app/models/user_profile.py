"""用户画像(任务书 §5.1)。

画像是**派生摘要**,不是可独立编辑的事实源:
它由显式偏好 + 已确认的记忆条目确定性合并而成,任何时候都能重建。
因此这里只存结果与版本号,不存"用户直接编辑的一段文本"。
"""

from datetime import datetime, timezone

from sqlalchemy import BigInteger, DateTime, ForeignKey, Integer, Text
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base


def _utcnow() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


class UserProfile(Base):
    __tablename__ = "user_profiles"

    user_id: Mapped[int] = mapped_column(
        BigInteger().with_variant(Integer, "sqlite"),
        ForeignKey("users.id"),
        primary_key=True,
    )
    #: 给人看的简短摘要(确定性模板生成,不含内部 ID)
    summary: Mapped[str] = mapped_column(Text, nullable=False, default="")
    #: 结构化画像 JSON 文本
    profile_json: Mapped[str] = mapped_column(Text, nullable=False, default="{}")
    #: 每次真实变化才递增,读方据此判断是否需要重建上下文
    version: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, default=_utcnow, onupdate=_utcnow
    )

    def __repr__(self) -> str:  # pragma: no cover - 调试用
        return f"<UserProfile user_id={self.user_id} version={self.version}>"
