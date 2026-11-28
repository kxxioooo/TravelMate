"""知识库的 MySQL 权威读写(任务书《RAG》§6.7)。

职责边界:
- 所有"文档/片段状态"的真相都在这里;
- 检索命中必须回到这里回查(``status='published'`` + ``index_status='ready'``);
- 引用给前端时只用 ``KnowledgeChunk.id``,不暴露 Milvus 内部 id 或过滤表达式;
- 后台列表对普通用户**不返回未发布内容**。
"""

from __future__ import annotations

import hashlib
import json
from datetime import datetime, timezone
from typing import Any, Iterable, Optional, Sequence

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.models.knowledge_chunk import (
    CHUNK_DELETED,
    CHUNK_PENDING,
    CHUNK_READY,
    KnowledgeChunk,
)
from app.models.knowledge_document import (
    DOC_STATUS_ARCHIVED,
    DOC_STATUS_DRAFT,
    DOC_STATUS_PUBLISHED,
    KnowledgeDocument,
)
from app.models.rag_ingestion_job import (
    JOB_FAILED,
    JOB_RUNNING,
    JOB_SUCCEEDED,
    RagIngestionJob,
)
from app.services.rag.chunking_service import ChunkDraft
from app.services.rag.document_loader import SourceMeta


def _utcnow() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _dump(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False)


def build_vector_id(document_id: int, chunk_index: int, index_version: str) -> str:
    """确定性 vector_id:同文档同序号同版本永远得到同一个 id(幂等覆盖)。"""
    raw = f"doc{document_id}:c{chunk_index}:{index_version}"
    if len(raw) <= 96:
        return raw
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:96]


# --------------------------------------------------------------------------- #
# 文档
# --------------------------------------------------------------------------- #
def create_document(
    db: Session,
    meta: SourceMeta,
    body_text: str,
    content_hash: str,
    *,
    index_version: str = "",
) -> KnowledgeDocument:
    """建立 draft 文档(还没有片段与向量)。"""
    document = KnowledgeDocument(
        source_type=meta.source_type,
        title=meta.title,
        source_url=meta.source_url,
        source_name=meta.source_name,
        author=meta.author,
        license_note=meta.license_note,
        language=meta.language,
        primary_adcode=meta.primary_adcode,
        city_adcodes_json=_dump(list(meta.city_adcodes)),
        category=meta.category,
        published_at=meta.published_at,
        fetched_at=_utcnow(),
        content_hash=content_hash,
        body_text=body_text,
        status=DOC_STATUS_DRAFT,
        index_version=index_version,
    )
    db.add(document)
    db.flush()
    return document


def replace_document_chunks(
    db: Session,
    document_id: int,
    chunks: Sequence[ChunkDraft],
    index_version: str,
) -> list[KnowledgeChunk]:
    """写入新版本片段(旧片段先标记 deleted,等新版本就绪后再清理)。"""
    existing = list(
        db.scalars(select(KnowledgeChunk).where(KnowledgeChunk.document_id == document_id))
    )
    for row in existing:
        row.index_status = CHUNK_DELETED
    db.flush()

    created: list[KnowledgeChunk] = []
    for draft in chunks:
        chunk = KnowledgeChunk(
            document_id=document_id,
            chunk_index=draft.chunk_index,
            heading_path=draft.heading_path,
            content=draft.content,
            content_hash=draft.content_hash
            or hashlib.sha256(draft.content.encode("utf-8")).hexdigest(),
            char_start=draft.char_start,
            char_end=draft.char_end,
            page_number=draft.page_number,
            language=draft.language,
            adcodes_json=_dump(list(draft.adcodes)),
            vector_id=build_vector_id(document_id, draft.chunk_index, index_version),
            index_status=CHUNK_PENDING,
        )
        db.add(chunk)
        created.append(chunk)

    db.flush()
    return created


def mark_chunks_ready(db: Session, chunk_ids: Sequence[int]) -> int:
    if not chunk_ids:
        return 0
    rows = list(
        db.scalars(select(KnowledgeChunk).where(KnowledgeChunk.id.in_(list(chunk_ids))))
    )
    for row in rows:
        row.index_status = CHUNK_READY
    db.flush()
    return len(rows)


def mark_chunks_failed(db: Session, chunk_ids: Sequence[int]) -> int:
    if not chunk_ids:
        return 0
    rows = list(
        db.scalars(select(KnowledgeChunk).where(KnowledgeChunk.id.in_(list(chunk_ids))))
    )
    for row in rows:
        row.index_status = "failed"
    db.flush()
    return len(rows)


def publish_document(
    db: Session, document_id: int, expected_chunk_count: Optional[int] = None
) -> KnowledgeDocument:
    """只有全部片段 ready 才允许发布;否则抛错(不允许"半成品上线")。"""
    document = db.get(KnowledgeDocument, document_id)
    if document is None:
        raise ValueError(f"文档不存在: {document_id}")

    total = db.scalar(
        select(func.count(KnowledgeChunk.id)).where(
            KnowledgeChunk.document_id == document_id,
            KnowledgeChunk.index_status != CHUNK_DELETED,
        )
    )
    ready = db.scalar(
        select(func.count(KnowledgeChunk.id)).where(
            KnowledgeChunk.document_id == document_id,
            KnowledgeChunk.index_status == CHUNK_READY,
        )
    )

    if not total or not ready or ready != total:
        raise ValueError(f"片段未全部就绪(total={total}, ready={ready}),拒绝发布")
    if expected_chunk_count is not None and ready != expected_chunk_count:
        raise ValueError(f"片段数量不符(期望 {expected_chunk_count},实际 {ready})")

    document.status = DOC_STATUS_PUBLISHED
    document.updated_at = _utcnow()
    db.flush()
    return document


def archive_document(db: Session, document_id: int) -> KnowledgeDocument:
    """先撤销读权限(状态改 archived),再删向量。读路径立即不可见。"""
    document = db.get(KnowledgeDocument, document_id)
    if document is None:
        raise ValueError(f"文档不存在: {document_id}")
    document.status = DOC_STATUS_ARCHIVED
    document.updated_at = _utcnow()
    db.flush()
    return document


def list_documents(
    db: Session,
    *,
    status: Optional[str] = None,
    category: Optional[str] = None,
    adcode: Optional[str] = None,
    page: int = 1,
    size: int = 20,
    include_unpublished: bool = False,
) -> dict[str, Any]:
    """后台分页列表;默认只看 published(普通用户视角)。"""
    statement = select(KnowledgeDocument)
    if status:
        statement = statement.where(KnowledgeDocument.status == status)
    elif not include_unpublished:
        statement = statement.where(KnowledgeDocument.status == DOC_STATUS_PUBLISHED)
    if category:
        statement = statement.where(KnowledgeDocument.category == category)
    if adcode:
        statement = statement.where(KnowledgeDocument.primary_adcode == adcode)

    total = db.scalar(select(func.count()).select_from(statement.subquery())) or 0
    page = max(1, int(page))
    size = max(1, min(int(size), 100))
    rows = list(
        db.scalars(
            statement.order_by(KnowledgeDocument.id.desc())
            .offset((page - 1) * size)
            .limit(size)
        )
    )
    return {
        "total": int(total),
        "page": page,
        "size": size,
        "items": [
            {
                "id": row.id,
                "title": row.title,
                "source_type": row.source_type,
                "source_url": row.source_url,
                "category": row.category,
                "language": row.language,
                "primary_adcode": row.primary_adcode,
                "status": row.status,
                "index_version": row.index_version,
                "published_at": row.published_at,
                "updated_at": row.updated_at,
            }
            for row in rows
        ],
    }


# --------------------------------------------------------------------------- #
# 片段检索(回查权威数据)
# --------------------------------------------------------------------------- #
_PUBLISHED_FILTER = (
    KnowledgeDocument.status == DOC_STATUS_PUBLISHED,
    KnowledgeChunk.index_status == CHUNK_READY,
)


def get_published_chunks_by_ids(db: Session, chunk_ids: Sequence[int]) -> list[dict[str, Any]]:
    """按 id 回查已发布片段(join 文档;一次查询,不产生 N+1)。"""
    ids = [int(value) for value in chunk_ids if value]
    if not ids:
        return []

    statement = (
        select(KnowledgeChunk, KnowledgeDocument)
        .join(KnowledgeDocument, KnowledgeDocument.id == KnowledgeChunk.document_id)
        .where(KnowledgeChunk.id.in_(ids), *_PUBLISHED_FILTER)
    )

    rows = db.execute(statement).all()
    by_id: dict[int, dict[str, Any]] = {}
    for chunk, document in rows:
        by_id[chunk.id] = {
            "chunk_id": chunk.id,
            "document_id": document.id,
            "content": chunk.content,
            "title": document.title,
            "source_url": document.source_url,
            "source_name": document.source_name,
            "category": document.category,
            "language": chunk.language,
            "page_number": chunk.page_number,
            "published_at": document.published_at,
            "fetched_at": document.fetched_at,
            "city_adcodes": _load_list(chunk.adcodes_json) or _load_list(document.city_adcodes_json),
            "heading_path": chunk.heading_path,
        }

    # 保持调用方传入的顺序
    return [by_id[chunk_id] for chunk_id in ids if chunk_id in by_id]


def load_published_corpus(
    db: Session, *, limit: int = 2000, category: Optional[str] = None
) -> list[dict[str, Any]]:
    """加载已发布片段供 BM25 使用(初版限流,避免无限内存全量缓存)。"""
    statement = (
        select(KnowledgeChunk, KnowledgeDocument)
        .join(KnowledgeDocument, KnowledgeDocument.id == KnowledgeChunk.document_id)
        .where(*_PUBLISHED_FILTER)
        .order_by(KnowledgeChunk.updated_at.desc(), KnowledgeChunk.id.desc())
        .limit(max(1, min(int(limit), 5000)))
    )
    if category:
        statement = statement.where(KnowledgeDocument.category == category)

    result: list[dict[str, Any]] = []
    for chunk, document in db.execute(statement).all():
        result.append(
            {
                "chunk_id": chunk.id,
                "document_id": document.id,
                "content": chunk.content,
                "title": document.title,
                "category": document.category,
                "primary_adcode": document.primary_adcode,
                "adcodes": _load_list(chunk.adcodes_json),
                "language": chunk.language,
            }
        )
    return result


# --------------------------------------------------------------------------- #
# 入库任务
# --------------------------------------------------------------------------- #
def create_job(
    db: Session,
    *,
    document_id: Optional[int] = None,
    action: str = "ingest",
    index_version: str = "",
    created_by_user_id: Optional[int] = None,
) -> RagIngestionJob:
    job = RagIngestionJob(
        document_id=document_id,
        action=action,
        status=JOB_RUNNING,
        started_at=_utcnow(),
        index_version=index_version,
        created_by_user_id=created_by_user_id,
    )
    db.add(job)
    db.flush()
    return job


def finish_job(db: Session, job: RagIngestionJob, processed_chunks: int = 0) -> RagIngestionJob:
    job.status = JOB_SUCCEEDED
    job.finished_at = _utcnow()
    job.processed_chunks = int(processed_chunks)
    db.flush()
    return job


def fail_job(
    db: Session, job: RagIngestionJob, error_code: str, error_detail: Optional[str] = None
) -> RagIngestionJob:
    job.status = JOB_FAILED
    job.finished_at = _utcnow()
    job.error_code = error_code[:80]
    # 只保留有限长度,且不写入任何凭证/系统绝对路径
    job.error_detail = (error_detail or "")[:2000] or None
    db.flush()
    return job


def get_job(db: Session, job_id: int) -> Optional[RagIngestionJob]:
    return db.get(RagIngestionJob, job_id)


def _load_list(raw: Any) -> list[str]:
    if isinstance(raw, list):
        return [str(value) for value in raw]
    try:
        value = json.loads(raw) if isinstance(raw, str) else []
        return [str(item) for item in value] if isinstance(value, list) else []
    except Exception:  # noqa: BLE001
        return []
