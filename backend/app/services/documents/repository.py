"""文档记录的数据访问层(任务书 v0.3.5 §4.3)。

所有函数都**强制 owner 过滤**:`user_id` 只能来自已认证的 `get_current_user`,
绝不接受前端或模型传入的值。删除/过期清理都只影响调用者自己的数据。

并发安全:
- Job 用 `(user_id, idempotency_key)` 唯一约束防重复生成(重复请求回读已有 job);
- 状态机只允许 `pending → running`、`running → succeeded/failed`,避免双执行。
"""

from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone
from typing import Any, Optional

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.models.conversation import Conversation
from app.models.document_generation_job import DocumentGenerationJob
from app.models.generated_document import GeneratedDocument
from app.models.message import Message
from app.services.documents.contracts import (
    DOC_DELETED,
    DOC_EXPIRED,
    DOC_READY,
    JOB_FAILED,
    JOB_PENDING,
    JOB_RUNNING,
    JOB_SUCCEEDED,
    DocumentError,
    ERROR_NOT_FOUND,
    build_download_url,
    make_artifact_filename,
)

logger = logging.getLogger(__name__)


def _utcnow() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


# --------------------------------------------------------------------------- #
# Job
# --------------------------------------------------------------------------- #
def create_or_get_generation_job(
    db: Session,
    *,
    user_id: int,
    conversation_id: int,
    doc_format: str,
    template_id: str,
    idempotency_key: str,
    request_text: str = "",
    request_message_id: Optional[int] = None,
) -> tuple[DocumentGenerationJob, bool]:
    """基于 `(user_id, idempotency_key)` 幂等创建;返回 `(job, created)`。

    并发下唯一约束冲突时回读已有记录,保证同一请求只有一个收费生成。
    """
    conversation = db.execute(
        select(Conversation).where(
            Conversation.id == int(conversation_id),
            Conversation.user_id == int(user_id),
        )
    ).scalar_one_or_none()
    if conversation is None:
        raise DocumentError(ERROR_NOT_FOUND, "会话不存在或不属于当前用户")

    key = str(idempotency_key or "").strip()[:128]
    if key:
        existing = db.execute(
            select(DocumentGenerationJob).where(
                DocumentGenerationJob.user_id == int(user_id),
                DocumentGenerationJob.idempotency_key == key,
            )
        ).scalar_one_or_none()
        if existing is not None:
            return existing, False

    job = DocumentGenerationJob(
        user_id=int(user_id),
        conversation_id=int(conversation_id),
        request_message_id=request_message_id,
        requested_format=str(doc_format),
        template_id=str(template_id or ""),
        idempotency_key=key,
        status=JOB_PENDING,
        requirements_json=(request_text or "")[:4000],
    )
    db.add(job)
    try:
        db.flush()
    except IntegrityError:
        # 并发冲突:回滚这次插入后回读
        db.rollback()
        if key:
            existing = db.execute(
                select(DocumentGenerationJob).where(
                    DocumentGenerationJob.user_id == int(user_id),
                    DocumentGenerationJob.idempotency_key == key,
                )
            ).scalar_one_or_none()
            if existing is not None:
                return existing, False
        raise DocumentError(ERROR_NOT_FOUND, "生成任务创建冲突,请重试") from None

    return job, True


def mark_job_running(db: Session, job_id: str) -> Optional[DocumentGenerationJob]:
    """只有 `pending` 能转 `running`;已被别人取走则返回 None(不重复执行)。"""
    job = db.get(DocumentGenerationJob, str(job_id))
    if job is None:
        return None
    if job.status != JOB_PENDING:
        return None
    job.status = JOB_RUNNING
    job.started_at = _utcnow()
    job.attempts = int(job.attempts or 0) + 1
    db.flush()
    return job


def mark_job_failed(db: Session, job_id: str, error_code: str) -> None:
    """失败受控落库;**不保存 traceback**。"""
    job = db.get(DocumentGenerationJob, str(job_id))
    if job is None:
        return
    job.status = JOB_FAILED
    job.error_code = str(error_code or "")[:64] or None
    job.finished_at = _utcnow()
    db.flush()


def mark_job_ready(db: Session, job_id: str) -> None:
    """只有已存在 ready 文档时才能把 job 标成功。"""
    job = db.get(DocumentGenerationJob, str(job_id))
    if job is None:
        return
    ready = db.execute(
        select(GeneratedDocument).where(
            GeneratedDocument.job_id == job.id,
            GeneratedDocument.status == DOC_READY,
        )
    ).scalar_one_or_none()
    if ready is None:
        raise DocumentError(ERROR_NOT_FOUND, "没有 ready 文档,不能把任务标为成功")
    job.status = JOB_SUCCEEDED
    job.error_code = None
    job.finished_at = _utcnow()
    db.flush()


def get_owned_job(db: Session, user_id: int, job_id: str) -> Optional[DocumentGenerationJob]:
    return db.execute(
        select(DocumentGenerationJob).where(
            DocumentGenerationJob.id == str(job_id),
            DocumentGenerationJob.user_id == int(user_id),
        )
    ).scalar_one_or_none()


def count_user_documents_since(db: Session, user_id: int, since: datetime) -> int:
    """每日配额:统计该用户自 `since` 起创建的文档数(含已删除,防止反复创建绕过)。"""
    rows = db.execute(
        select(GeneratedDocument).where(
            GeneratedDocument.user_id == int(user_id),
            GeneratedDocument.created_at >= since,
        )
    ).scalars()
    return len(list(rows))


# --------------------------------------------------------------------------- #
# Document
# --------------------------------------------------------------------------- #
def create_generated_document(
    db: Session,
    *,
    job: DocumentGenerationJob,
    filename: str,
    doc_format: str,
    mime_type: str,
    storage_key: str,
    size_bytes: int,
    sha256: str,
    template_version: str,
    expires_at: Optional[datetime] = None,
    content_summary: str = "",
) -> GeneratedDocument:
    """写入 ready 文档记录(调用前文件必须已落盘并验证过)。"""
    document = GeneratedDocument(
        id=new_document_id(),
        job_id=job.id,
        user_id=job.user_id,
        conversation_id=job.conversation_id,
        filename=make_artifact_filename(_strip_ext(filename) or "travel", doc_format),
        doc_format=str(doc_format),
        mime_type=mime_type,
        storage_key=str(storage_key),
        size_bytes=int(size_bytes),
        sha256=str(sha256),
        template_version=str(template_version or ""),
        status=DOC_READY,
        expires_at=expires_at,
        content_summary=(content_summary or "")[:500],
    )
    db.add(document)
    db.flush()
    return document


def _strip_ext(value: str) -> str:
    """去掉已有的 .docx/.pptx 后缀,避免生成 "x.docx_1234.docx" 这种双后缀。"""
    import re

    return re.sub(r"\.(docx|pptx)$", "", str(value or "").strip(), flags=re.IGNORECASE)


def new_document_id() -> str:
    """生成文档主键(UUID4 字符串)。"""
    import uuid

    return str(uuid.uuid4())


def list_owned_documents(
    db: Session, user_id: int, conversation_id: Optional[int] = None
) -> list[GeneratedDocument]:
    """严格 owner 过滤;只返回未删除、未过期的文件。"""
    now = _utcnow()
    query = select(GeneratedDocument).where(
        GeneratedDocument.user_id == int(user_id),
        GeneratedDocument.status == DOC_READY,
        GeneratedDocument.deleted_at.is_(None),
    )
    if conversation_id is not None:
        query = query.where(GeneratedDocument.conversation_id == int(conversation_id))
    documents = list(db.execute(query).scalars())
    return [item for item in documents if not _is_expired(item, now)]


def get_owned_document(
    db: Session, user_id: int, document_id: str
) -> Optional[GeneratedDocument]:
    """非本人一律返回 None(路由层统一 404,不泄漏"是否存在")。"""
    return db.execute(
        select(GeneratedDocument).where(
            GeneratedDocument.id == str(document_id),
            GeneratedDocument.user_id == int(user_id),
            GeneratedDocument.deleted_at.is_(None),
        )
    ).scalar_one_or_none()


def list_conversation_documents_for_messages(
    db: Session, user_id: int, conversation_id: int
) -> dict[int, list[GeneratedDocument]]:
    """按 `assistant_message_id` 分组,供刷新历史时重建附件卡片。"""
    now = _utcnow()
    documents = db.execute(
        select(GeneratedDocument).where(
            GeneratedDocument.user_id == int(user_id),
            GeneratedDocument.conversation_id == int(conversation_id),
            GeneratedDocument.status == DOC_READY,
            GeneratedDocument.deleted_at.is_(None),
            GeneratedDocument.assistant_message_id.is_not(None),
        )
    ).scalars()
    grouped: dict[int, list[GeneratedDocument]] = {}
    for document in documents:
        if _is_expired(document, now):
            continue
        grouped.setdefault(int(document.assistant_message_id), []).append(document)
    return grouped


def attach_document_to_assistant_message(
    db: Session, *, user_id: int, document_id: str, message_id: int
) -> bool:
    """把文档绑到同用户、同会话的 assistant 消息上。"""
    document = get_owned_document(db, user_id, document_id)
    if document is None:
        return False
    message = db.get(Message, int(message_id))
    if message is None:
        return False
    if getattr(message, "conversation_id", None) != document.conversation_id:
        return False
    if str(getattr(message, "role", "")) != "assistant":
        return False
    document.assistant_message_id = int(message_id)
    db.flush()
    return True


def delete_owned_document(db: Session, user_id: int, document_id: str) -> bool:
    """标记删除(物理文件由 generation_service 清理),幂等。"""
    document = get_owned_document(db, user_id, document_id)
    if document is None:
        return False
    document.status = DOC_DELETED
    document.deleted_at = _utcnow()
    db.flush()
    return True


def list_expired_documents(db: Session, now: Optional[datetime] = None) -> list[GeneratedDocument]:
    moment = now or _utcnow()
    documents = db.execute(
        select(GeneratedDocument).where(
            GeneratedDocument.status == DOC_READY,
            GeneratedDocument.deleted_at.is_(None),
            GeneratedDocument.expires_at.is_not(None),
        )
    ).scalars()
    return [item for item in documents if item.expires_at and item.expires_at <= moment]


def expire_document(db: Session, document: GeneratedDocument) -> None:
    document.status = DOC_EXPIRED
    db.flush()


def _is_expired(document: GeneratedDocument, now: datetime) -> bool:
    return bool(document.expires_at and document.expires_at <= now)


# --------------------------------------------------------------------------- #
# 映射
# --------------------------------------------------------------------------- #
def to_document_artifact(document: GeneratedDocument) -> dict[str, Any]:
    """只暴露安全元数据:**没有 storage_key,没有磁盘路径**。"""
    return {
        "id": document.id,
        "job_id": document.job_id,
        "filename": document.filename,
        "format": document.doc_format,
        "status": document.status,
        "mime_type": document.mime_type,
        "size_bytes": int(document.size_bytes or 0),
        "created_at": document.created_at,
        "expires_at": document.expires_at,
        "download_url": build_download_url(document.id),
        "assistant_message_id": document.assistant_message_id,
    }


def default_expiry(ttl_hours: int) -> datetime:
    return _utcnow() + timedelta(hours=max(1, int(ttl_hours)))
