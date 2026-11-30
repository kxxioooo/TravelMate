"""文档生成的唯一编排入口(任务书 v0.3.5 §4.4)。

顺序**不可颠倒**:
1. 校验服务开关 / 身份 / 会话归属 / 每日配额 / 幂等键;
2. 创建 Job(pending)→ 抢占为 running(状态机防双执行);
3. 构建并校验行程草稿(失败 → 受控错误,不写"已生成");
4. 选模板 + 渲染 + verify + 大小/SHA 校验;
5. 原子落盘 → 事务内写 Document(ready)+ Job succeeded;
6. 只返回安全 artifact 元数据。

**一致性红线**:文件没生成成功绝不写 ready;DB 提交失败要删掉已落盘的文件;
已有相同幂等键的 ready 文档直接复用,不重复收费。
"""

from __future__ import annotations

import asyncio
import logging
from typing import Any, Mapping, Optional

from sqlalchemy.orm import Session

from app.core.config import get_settings
from app.schemas.documents import DocumentArtifact, DocumentGenerationOutcome
from app.services.documents import (
    itinerary_builder,
    ppt_renderer,
    repository,
    storage,
    template_registry,
    word_renderer,
)
from app.services.documents.contracts import (
    DOC_READY,
    ERROR_DISABLED,
    ERROR_EXPIRED,
    ERROR_GENERATION_FAILED,
    ERROR_NOT_FOUND,
    ERROR_NOT_READY,
    ERROR_QUOTA_EXCEEDED,
    ERROR_STORAGE,
    ERROR_TIMEOUT,
    DocumentError,
    RenderResult,
    VerificationResult,
    normalize_document_format,
)
from app.services.documents.contracts import GenerationRequest

logger = logging.getLogger(__name__)

#: 格式 → MIME(下载响应头用)
MIME_TYPES = {
    "docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    "pptx": "application/vnd.openxmlformats-officedocument.presentationml.presentation",
}


def select_renderer(doc_format: str) -> tuple[Any, Any]:
    """只接受两个枚举值;模型不能指定 Python 函数名或路径。"""
    fmt = normalize_document_format(doc_format)
    if fmt == "docx":
        return word_renderer.render_word, word_renderer.verify_docx
    if fmt == "pptx":
        return ppt_renderer.render_pptx, ppt_renderer.verify_pptx
    raise DocumentError(ERROR_GENERATION_FAILED, f"不支持的格式:{doc_format}")


def create_temp_artifact(job: Any, doc_format: str, settings: Any = None) -> str:
    """在**私有目录**下分配临时文件(不在 static/public)。"""
    settings = settings or get_settings()
    path = storage.allocate_temp_path(
        settings.doc_storage_root, int(job.user_id), str(job.id), str(doc_format)
    )
    return str(path)


def render_and_verify(
    draft: Any,
    doc_format: str,
    temp_path: str,
    template: Any,
    settings: Any = None,
) -> RenderResult:
    """渲染 + 双重校验(renderer 自己的 verify + storage 的 ZIP/大小检查)。"""
    settings = settings or get_settings()
    renderer, verifier = select_renderer(doc_format)

    max_slides = int(getattr(settings, "doc_max_slides", 40) or 40)
    if doc_format == "pptx":
        result = renderer(draft, temp_path, None, max_slides=max_slides)
    else:
        result = renderer(draft, temp_path, None)

    verification: VerificationResult = verifier(result.path, draft)
    if not verification.ok:
        raise DocumentError(
            ERROR_GENERATION_FAILED, f"{doc_format} 内容校验失败:{verification.detail}"
        )

    file_check = storage.validate_generated_file(
        result.path, doc_format, int(getattr(settings, "doc_max_file_bytes", 10 * 1024 * 1024))
    )
    if not file_check.ok:
        raise DocumentError(ERROR_GENERATION_FAILED, f"文件校验失败:{file_check.detail}")

    return result


def finalize_artifact(
    job: Any,
    temp_path: str,
    doc_format: str,
    title: str,
    settings: Any = None,
) -> dict[str, Any]:
    """原子落盘并计算元数据(可被 DB 回滚时清理)。"""
    import pathlib

    from app.services.documents.contracts import make_artifact_filename

    settings = settings or get_settings()
    document_id = repository.new_document_id()
    key = storage.build_storage_key(int(job.user_id), doc_format, document_id)
    final_path = storage.finalize_file(temp_path, settings.doc_storage_root, key)

    try:
        size_bytes = int(pathlib.Path(final_path).stat().st_size)
    except OSError:
        size_bytes = 0

    return {
        "document_id": document_id,
        "storage_key": key,
        "final_path": final_path,
        "filename": make_artifact_filename(title, doc_format),
        "size_bytes": size_bytes,
        "sha256": storage.calculate_file_sha256(final_path),
        "mime_type": MIME_TYPES[doc_format],
    }


def to_document_artifact(document: Any) -> DocumentArtifact:
    """ORM → Pydantic artifact(仅安全字段)。"""
    return DocumentArtifact.model_validate(repository.to_document_artifact(document))


async def generate_document_async(
    db: Session, request: GenerationRequest
) -> DocumentGenerationOutcome:
    """异步包装:整体受 `DOC_GENERATION_TIMEOUT_SECONDS` 限制。"""
    settings = get_settings()
    timeout = float(getattr(settings, "doc_generation_timeout_seconds", 150.0) or 150.0)
    try:
        return await asyncio.wait_for(_generate(db, request, settings), timeout=timeout)
    except asyncio.TimeoutError:
        return DocumentGenerationOutcome(
            status="failed", error_code=ERROR_TIMEOUT, message="文档生成超时,请稍后重试"
        )


def generate_document(db: Session, request: GenerationRequest) -> DocumentGenerationOutcome:
    """仅用于同步入口(脚本 / 无事件循环的调用者)。

    async 路由和 Agent 工具必须调用 ``generate_document_async()``。
    绝不能在已运行的事件循环里再新建 loop 绕过限制(Session 不是线程安全的)。
    """
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return asyncio.run(generate_document_async(db, request))
    raise RuntimeError(
        "generate_document() cannot run inside an active event loop; "
        "use await generate_document_async(db, request) instead"
    )


async def _generate(
    db: Session, request: GenerationRequest, settings: Any
) -> DocumentGenerationOutcome:
    doc_format = normalize_document_format(getattr(request, "doc_format", "docx"))

    # 1) 服务开关
    if not bool(getattr(settings, "document_export_enabled", False)):
        return DocumentGenerationOutcome(
            status="failed", error_code=ERROR_DISABLED, message="文档导出功能未开启"
        )

    # 2) 每日配额
    since = repository._utcnow().replace(hour=0, minute=0, second=0, microsecond=0)  # noqa: SLF001
    used = repository.count_user_documents_since(db, int(request.user_id), since)
    limit = int(getattr(settings, "doc_max_per_user_per_day", 20) or 20)
    if used >= limit:
        return DocumentGenerationOutcome(
            status="failed", error_code=ERROR_QUOTA_EXCEEDED, message="今日文档生成次数已用完"
        )

    # 3) 幂等:同一 key 已有 ready 文档直接复用
    job, created = repository.create_or_get_generation_job(
        db,
        user_id=int(request.user_id),
        conversation_id=int(request.conversation_id),
        doc_format=doc_format,
        template_id=str(getattr(request, "template_id", "") or ""),
        idempotency_key=str(getattr(request, "idempotency_key", "") or ""),
        request_text=str(getattr(request, "request_text", "") or ""),
        request_message_id=getattr(request, "request_message_id", None),
    )
    existing = [item for item in repository.list_owned_documents(db, int(request.user_id), int(request.conversation_id)) if item.job_id == job.id]
    if existing:
        return DocumentGenerationOutcome(
            status="ready", artifact=to_document_artifact(existing[0]), job_id=job.id
        )

    if not created and job.status in ("succeeded", "failed"):
        # 之前跑过且没有可用文档:允许再试一次(幂等键相同但结果失败时重试)
        if job.status == "failed":
            job.status = "pending"

    running = repository.mark_job_running(db, job.id)
    if running is None:
        return DocumentGenerationOutcome(
            status="failed",
            error_code=ERROR_NOT_READY,
            message="该文档正在生成中,请稍后再试",
            job_id=job.id,
        )
    db.commit()

    temp_path: str = ""
    final_path: str = ""
    try:
        # 4) 草稿
        draft, outcome = await itinerary_builder.build_itinerary_draft(
            db, request, locale=str(getattr(request, "locale", "zh-CN") or "zh-CN")
        )
        if draft is None:
            error_code = str(outcome.get("error_code") or ERROR_GENERATION_FAILED)
            repository.mark_job_failed(db, job.id, error_code)
            db.commit()
            return DocumentGenerationOutcome(
                status="needs_clarification"
                if outcome.get("missing_fields")
                else "failed",
                error_code=error_code,
                message=str(outcome.get("message") or ""),
                missing_fields=list(outcome.get("missing_fields") or []),
                job_id=job.id,
            )

        # 5) 模板 + 渲染 + 校验
        template = template_registry.resolve_template(
            getattr(request, "template_id", None), doc_format, str(getattr(request, "locale", "zh-CN"))
        )
        temp_path = create_temp_artifact(job, doc_format, settings)
        result = render_and_verify(draft, doc_format, temp_path, template, settings)

        # 6) 落盘 + DB
        meta = finalize_artifact(job, result.path, doc_format, draft.title, settings)
        temp_path = ""
        final_path = str(meta["final_path"])

        document = repository.create_generated_document(
            db,
            job=job,
            filename=str(meta["filename"]),
            doc_format=doc_format,
            mime_type=str(meta["mime_type"]),
            storage_key=str(meta["storage_key"]),
            size_bytes=int(meta["size_bytes"]),
            sha256=str(meta["sha256"]),
            template_version=template.version,
            expires_at=repository.default_expiry(int(getattr(settings, "doc_ttl_hours", 168) or 168)),
            content_summary=f"{draft.title}({draft.travel_days} 天)",
        )
        repository.mark_job_ready(db, job.id)
        db.commit()

        return DocumentGenerationOutcome(
            status="ready", artifact=to_document_artifact(document), job_id=job.id
        )

    except DocumentError as exc:
        db.rollback()
        repository.mark_job_failed(db, job.id, exc.code)
        db.commit()
        _cleanup_paths(temp_path, final_path)
        return DocumentGenerationOutcome(
            status="failed", error_code=exc.code, message=exc.message, job_id=job.id
        )
    except Exception as exc:  # noqa: BLE001
        logger.exception("document generation crashed")
        db.rollback()
        repository.mark_job_failed(db, job.id, ERROR_GENERATION_FAILED)
        db.commit()
        _cleanup_paths(temp_path, final_path)
        return DocumentGenerationOutcome(
            status="failed",
            error_code=ERROR_GENERATION_FAILED,
            message=f"文档生成失败:{type(exc).__name__}",
            job_id=job.id,
        )


def _cleanup_paths(*paths: str) -> None:
    """DB 失败时清掉已落盘文件,避免"孤儿文件"。"""
    import pathlib

    for raw in paths:
        if not raw:
            continue
        try:
            pathlib.Path(raw).unlink(missing_ok=True)
        except Exception:  # noqa: BLE001
            logger.warning("cleanup failed for a generated document")


def cleanup_expired_documents(db: Session, now: Optional[Any] = None) -> dict[str, int]:
    """过期清理:只删自己列表里的文档与对应文件;单个失败不影响其它。"""
    settings = get_settings()
    expired = repository.list_expired_documents(db, now)
    deleted = 0
    failed = 0
    for document in expired:
        try:
            # delete_storage_object 返回 False 表示"路径异常或 IO 失败"(文件不存在是幂等成功),
            # 此时**不能**把 DB 状态改成 expired,必须计入失败。
            removed = storage.delete_storage_object(settings.doc_storage_root, document.storage_key)
            if not removed:
                failed += 1
                continue
            repository.expire_document(db, document)
            deleted += 1
        except Exception:  # noqa: BLE001
            failed += 1
    db.commit()
    return {"expired": deleted, "failed": failed}


def resolve_download_path(document: Any, settings: Any = None) -> str:
    """下载前的最小校验:状态 ready、未过期、文件存在。"""
    settings = settings or get_settings()
    if str(document.status) != DOC_READY:
        raise DocumentError(ERROR_NOT_READY, "文档尚未就绪")
    if document.expires_at and document.expires_at <= repository._utcnow():  # noqa: SLF001
        raise DocumentError(ERROR_EXPIRED, "文档已过期")

    path = storage.get_storage_path(settings.doc_storage_root, document.storage_key)
    if not path.exists():
        raise DocumentError(ERROR_STORAGE, "文件已不存在")
    return str(path)


__all__ = [
    "MIME_TYPES",
    "cleanup_expired_documents",
    "create_temp_artifact",
    "finalize_artifact",
    "generate_document",
    "generate_document_async",
    "render_and_verify",
    "resolve_download_path",
    "select_renderer",
    "to_document_artifact",
]
