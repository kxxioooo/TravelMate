"""入库任务(任务书《RAG》§5.3)。

状态机:``pending -> running -> succeeded | failed``,允许幂等重试。
后台管理接口只暴露状态与错误**类别**,绝不回传 API Key、系统路径或凭证。
"""

from datetime import datetime, timezone

from sqlalchemy import BigInteger, DateTime, Integer, String, Text
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base


def _utcnow() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


JOB_PENDING = "pending"
JOB_RUNNING = "running"
JOB_SUCCEEDED = "succeeded"
JOB_FAILED = "failed"


class RagIngestionJob(Base):
    __tablename__ = "rag_ingestion_jobs"

    id: Mapped[int] = mapped_column(
        BigInteger().with_variant(Integer, "sqlite"), primary_key=True, autoincrement=True
    )
    #: 可空:全局重建索引这类任务不属于单个文档
    document_id: Mapped[int | None] = mapped_column(
        BigInteger().with_variant(Integer, "sqlite"), nullable=True
    )
    #: ingest / reindex / delete
    action: Mapped[str] = mapped_column(String(20), nullable=False, default="ingest")
    status: Mapped[str] = mapped_column(String(20), nullable=False, default=JOB_PENDING)

    started_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    processed_chunks: Mapped[int] = mapped_column(Integer, nullable=False, default=0)

    #: 机器可读的错误码(不放大段堆栈给前端)
    error_code: Mapped[str | None] = mapped_column(String(80), nullable=True)
    error_detail: Mapped[str | None] = mapped_column(Text, nullable=True)
    index_version: Mapped[str] = mapped_column(String(80), nullable=False, default="")
    created_by_user_id: Mapped[int | None] = mapped_column(
        BigInteger().with_variant(Integer, "sqlite"), nullable=True
    )

    created_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, default=_utcnow)

    def __repr__(self) -> str:  # pragma: no cover - 调试用
        return f"<RagIngestionJob id={self.id} action={self.action!r} status={self.status!r}>"
