"""知识片段(任务书《RAG》§5.2)。

引用给前端时**只用 MySQL chunk id**,不让前端接触 Milvus 的 id 或过滤表达式。
``vector_id`` 是确定性生成的稳定标识(同文档同序号同版本 → 同一个 id),
便于重建索引时做幂等覆盖。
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


CHUNK_PENDING = "pending"
CHUNK_READY = "ready"
CHUNK_FAILED = "failed"
CHUNK_DELETED = "deleted"


class KnowledgeChunk(Base):
    __tablename__ = "knowledge_chunks"
    __table_args__ = (
        UniqueConstraint("document_id", "chunk_index", name="uq_knowledge_chunks_doc_index"),
        UniqueConstraint("vector_id", name="uq_knowledge_chunks_vector_id"),
        Index("ix_knowledge_chunks_doc_status", "document_id", "index_status"),
    )

    id: Mapped[int] = mapped_column(
        BigInteger().with_variant(Integer, "sqlite"), primary_key=True, autoincrement=True
    )
    document_id: Mapped[int] = mapped_column(
        BigInteger().with_variant(Integer, "sqlite"),
        ForeignKey("knowledge_documents.id"),
        nullable=False,
    )
    chunk_index: Mapped[int] = mapped_column(Integer, nullable=False)
    #: 章节路径,如 `成都/历史文化/武侯祠`
    heading_path: Mapped[str] = mapped_column(String(600), nullable=False, default="")
    content: Mapped[str] = mapped_column(Text, nullable=False)
    content_hash: Mapped[str] = mapped_column(String(64), nullable=False, default="")

    #: 相对规范化正文的字符偏移(尽量精确;拿不到就留空)
    char_start: Mapped[int | None] = mapped_column(Integer, nullable=True)
    char_end: Mapped[int | None] = mapped_column(Integer, nullable=True)
    #: PDF 真实页号(从 1 开始),非 PDF 留空
    page_number: Mapped[int | None] = mapped_column(Integer, nullable=True)

    language: Mapped[str] = mapped_column(String(12), nullable=False, default="zh-CN")
    #: 片段关联城市(JSON 文本)
    adcodes_json: Mapped[str] = mapped_column(Text, nullable=False, default="[]")

    #: 确定性向量标识:`doc:{id}:chunk:{i}:v:{version}` 的稳定 hash
    vector_id: Mapped[str] = mapped_column(String(96), nullable=False)
    index_status: Mapped[str] = mapped_column(String(20), nullable=False, default=CHUNK_PENDING)

    created_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, default=_utcnow)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, default=_utcnow, onupdate=_utcnow
    )

    def __repr__(self) -> str:  # pragma: no cover - 调试用
        return (
            f"<KnowledgeChunk doc={self.document_id} index={self.chunk_index} "
            f"status={self.index_status!r}>"
        )
