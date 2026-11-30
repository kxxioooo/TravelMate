"""文档的查询、下载与删除接口(任务书 v0.3.5 §4.6)。

鉴权与安全:
- 全部 `Depends(get_current_user)`;
- `user_id` 只来自已认证身份,**绝不接受前端传入**;
- 下载只使用数据库里已批准的 `storage_key` + `storage.get_storage_path`,
  不拼接任何请求参数到物理路径;
- 非本人一律 404(不泄漏"是否存在"),过期文件 410。
"""

from __future__ import annotations

import logging
from typing import Optional
from urllib.parse import quote

from fastapi import APIRouter, Depends, Query
from fastapi.responses import FileResponse
from sqlalchemy.orm import Session

from app.api.deps import get_current_user
from app.core.config import get_settings
from app.core.errors import AppError
from app.db.session import get_db
from app.models.user import User
from app.schemas.documents import DocumentArtifact
from app.services.documents import generation_service, repository
from app.services.documents.contracts import (
    ERROR_EXPIRED,
    ERROR_NOT_FOUND,
    ERROR_NOT_READY,
    ERROR_STORAGE,
    DocumentError,
)

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/documents", tags=["documents"])

NOT_FOUND_DETAIL = "文档不存在"
EXPIRED_DETAIL = "文档已过期"
NOT_READY_DETAIL = "文档尚未就绪"
STORAGE_DETAIL = "文件已不可用"


def _not_found() -> AppError:
    return AppError(ERROR_NOT_FOUND, detail=NOT_FOUND_DETAIL, status_code=404)


@router.get("", response_model=list[DocumentArtifact])
def list_documents_endpoint(
    conversation_id: Optional[int] = Query(default=None),
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> list[DocumentArtifact]:
    """列出本人的文档(可按会话过滤);只返回安全元数据。"""
    documents = repository.list_owned_documents(db, current_user.id, conversation_id)
    return [generation_service.to_document_artifact(item) for item in documents]


@router.get("/jobs/{job_id}")
def get_job_endpoint(
    job_id: str,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> dict:
    """状态轮询:只暴露安全状态与 error_code。"""
    job = repository.get_owned_job(db, current_user.id, job_id)
    if job is None:
        raise _not_found()
    return {
        "job_id": job.id,
        "status": job.status,
        "format": job.requested_format,
        "error_code": job.error_code,
        "created_at": job.created_at,
        "finished_at": job.finished_at,
    }


@router.get("/{document_id}", response_model=DocumentArtifact)
def get_document_endpoint(
    document_id: str,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> DocumentArtifact:
    document = repository.get_owned_document(db, current_user.id, document_id)
    if document is None:
        raise _not_found()
    if repository._is_expired(document, repository._utcnow()):  # noqa: SLF001
        raise AppError(ERROR_EXPIRED, detail=EXPIRED_DETAIL, status_code=410)
    return generation_service.to_document_artifact(document)


@router.get("/{document_id}/download")
def download_document_endpoint(
    document_id: str,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> FileResponse:
    """鉴权下载:owner + ready + 未过期 + 文件存在。"""
    document = repository.get_owned_document(db, current_user.id, document_id)
    if document is None:
        raise _not_found()

    try:
        path = generation_service.resolve_download_path(document, get_settings())
    except DocumentError as exc:
        status = 410 if exc.code == ERROR_EXPIRED else 404 if exc.code == ERROR_NOT_FOUND else 409
        detail = (
            EXPIRED_DETAIL
            if exc.code == ERROR_EXPIRED
            else NOT_READY_DETAIL
            if exc.code == ERROR_NOT_READY
            else STORAGE_DETAIL
            if exc.code == ERROR_STORAGE
            else NOT_FOUND_DETAIL
        )
        raise AppError(exc.code, detail=detail, status_code=status) from exc

    # 非 ASCII 文件名用 RFC 5987 的 filename* 传,避免响应头乱码
    ascii_fallback = document.filename.encode("ascii", "ignore").decode() or "document"
    encoded = quote(document.filename)
    return FileResponse(
        path=path,
        media_type=document.mime_type,
        headers={
            "Content-Disposition": (
                f"attachment; filename=\"{ascii_fallback}\"; filename*=UTF-8''{encoded}"
            ),
            "Cache-Control": "private, no-store",
        },
    )


@router.delete("/{document_id}")
def delete_document_endpoint(
    document_id: str,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> dict:
    """仅本人可删;标记删除并删除物理文件(幂等)。"""
    document = repository.get_owned_document(db, current_user.id, document_id)
    if document is None:
        raise _not_found()

    storage_key = document.storage_key
    repository.delete_owned_document(db, current_user.id, document_id)
    db.commit()

    try:
        from app.services.documents import storage

        storage.delete_storage_object(get_settings().doc_storage_root, storage_key)
    except Exception:  # noqa: BLE001 - 文件删除失败不回滚"已删除"状态
        logger.warning("delete document file failed")

    return {"deleted": True, "id": document_id}
