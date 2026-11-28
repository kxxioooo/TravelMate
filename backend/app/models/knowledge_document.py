"""知识文档(任务书《RAG》§5.1)。

MySQL 是知识元数据、治理状态与引用映射的**权威来源**;
Milvus 只保存可重建的向量。原始正文必须留在 ``body_text``,
这样向量库整个丢掉也能重建索引。
"""

from datetime import datetime, timezone

from sqlalchemy import (
    BigInteger,
    DateTime,
    Index,
    Integer,
    String,
    Text,
)
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base


def _utcnow() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


#: 文档状态机:draft -> processing -> published(失败落 failed,下线落 archived)
DOC_STATUS_DRAFT = "draft"
DOC_STATUS_PROCESSING = "processing"
DOC_STATUS_PUBLISHED = "published"
DOC_STATUS_FAILED = "failed"
DOC_STATUS_ARCHIVED = "archived"


class KnowledgeDocument(Base):
    __tablename__ = "knowledge_documents"
    __table_args__ = (
        Index("ix_knowledge_docs_status_category", "status", "category"),
        Index("ix_knowledge_docs_status_adcode", "status", "primary_adcode"),
        Index("ix_knowledge_docs_content_hash", "content_hash"),
    )

    id: Mapped[int] = mapped_column(
        BigInteger().with_variant(Integer, "sqlite"), primary_key=True, autoincrement=True
    )
    #: seed_file / admin_upload / approved_web
    source_type: Mapped[str] = mapped_column(String(24), nullable=False, default="seed_file")
    title: Mapped[str] = mapped_column(String(300), nullable=False)
    #: 已核实的规范来源 URL;本地资料可以为空
    source_url: Mapped[str | None] = mapped_column(String(2048), nullable=True)
    source_name: Mapped[str | None] = mapped_column(String(200), nullable=True)
    author: Mapped[str | None] = mapped_column(String(200), nullable=True)
    license_note: Mapped[str | None] = mapped_column(String(500), nullable=True)

    language: Mapped[str] = mapped_column(String(12), nullable=False, default="zh-CN")
    #: 主要城市;为空**不表示**无效(全国性资料)
    primary_adcode: Mapped[str | None] = mapped_column(String(20), nullable=True)
    #: 可关联 0~N 个城市(JSON 文本)
    city_adcodes_json: Mapped[str] = mapped_column(Text, nullable=False, default="[]")

    #: history / culture / itinerary / faq / transport_guide ...
    category: Mapped[str] = mapped_column(String(40), nullable=False, default="culture")
    #: 来源发布时刻,**不可猜**;拿不到就留空
    published_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    #: 获取时刻,不能伪装成发布时间
    fetched_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)

    #: 规范正文 SHA256,用于去重
    content_hash: Mapped[str] = mapped_column(String(64), nullable=False, default="")
    #: 规范化全文(重建索引的唯一依据)
    body_text: Mapped[str] = mapped_column(Text, nullable=False, default="")

    status: Mapped[str] = mapped_column(String(20), nullable=False, default=DOC_STATUS_DRAFT)
    #: embedding + 分块版本标识,切换索引时用来区分新旧
    index_version: Mapped[str] = mapped_column(String(80), nullable=False, default="")

    created_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, default=_utcnow)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, default=_utcnow, onupdate=_utcnow
    )

    def __repr__(self) -> str:  # pragma: no cover - 调试用
        return f"<KnowledgeDocument id={self.id} status={self.status!r} title={self.title!r}>"
