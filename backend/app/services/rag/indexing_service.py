"""入库编排(任务书《RAG》§6.8)。

严格顺序(**任何一步失败都不允许把文档标成 published**):

    来源审核 → 读取 → 清洗去重 → 分块 → MySQL staging(draft)
    → embedding → 向量 upsert → 回查校验 → MySQL publish(ready + published)

MySQL 与 Milvus 无法用同一个 ACID 事务覆盖,所以用**状态机 + 补偿清理**:
- 写库失败:整篇回滚,job 记 failed;
- 向量写失败:片段留在 pending,failure 记 job,文档保持 draft(读路径不可见);
- 数量/维数校验不过:同样不发布。
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

from sqlalchemy.orm import Session

from app.models.knowledge_document import DOC_STATUS_FAILED, KnowledgeDocument
from app.services.rag import document_cleaner, document_loader
from app.services.rag.chunking_service import build_chunks
from app.services.rag.knowledge_repository import (
    archive_document,
    create_document,
    create_job,
    fail_job,
    finish_job,
    get_published_chunks_by_ids,
    mark_chunks_failed,
    mark_chunks_ready,
    publish_document,
    replace_document_chunks,
)
from app.services.rag.vector_store import build_filter

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class IngestionResult:
    """一次入库的结果(CLI 与 API 都用它汇报)。"""

    ok: bool
    document_id: Optional[int] = None
    chunk_count: int = 0
    index_version: str = ""
    skipped: bool = False
    reason: str = ""
    warnings: tuple[str, ...] = field(default_factory=tuple)


def ingest_file(
    db: Session,
    path: str | Path,
    meta: Any,
    *,
    embedding: Any,
    vectors: Any,
    chunk_size: int = 700,
    chunk_overlap: int = 120,
    already_validated: bool = False,
) -> IngestionResult:
    """把一份文档入库并发布。返回 IngestionResult,不抛异常给调用方。

    **审核闸门**:``meta.approved`` 不是 true 时直接跳过,不写库、不生成向量。
    导入指南要求"未经审核的资料不得自动发布",这里就是那道闸门的实现位置。
    """
    index_version = str(getattr(embedding, "version", "") or "unknown")

    job = create_job(db, action="ingest", index_version=index_version)
    db.commit()

    document: Optional[KnowledgeDocument] = None
    try:
        # 1) 来源审核(元数据校验 + approved 闸门)
        source_meta = meta if already_validated else document_loader.validate_source_metadata(meta)

        if not getattr(source_meta, "approved", False):
            finish_job(db, job, 0)
            db.commit()
            return IngestionResult(
                ok=True,
                skipped=True,
                reason="not_approved",
                index_version=index_version,
            )

        # 2) 读取
        loaded = document_loader.load_document(path, source_meta)

        # 3) 清洗 + 去重
        body = document_cleaner.clean_document_text(loaded.text)
        if not body.strip():
            raise document_loader.DocumentLoadError("清洗后正文为空")
        body = document_cleaner.sanitize_untrusted_text(body)
        content_hash = document_cleaner.calculate_sha256(body)

        existing = document_cleaner.deduplicate_documents(
            db, content_hash, source_meta.source_url
        )
        if existing is not None:
            finish_job(db, job, 0)
            db.commit()
            return IngestionResult(
                ok=True,
                document_id=existing.id,
                skipped=True,
                reason="duplicate_content_hash",
                index_version=index_version,
            )

        # 4) 分块
        chunks = build_chunks(loaded, chunk_size=chunk_size, chunk_overlap=chunk_overlap)

        # 5) MySQL staging
        document = create_document(
            db, source_meta, body, content_hash, index_version=index_version
        )
        chunk_rows = replace_document_chunks(
            db, document.id, chunks, index_version
        )
        db.commit()

        # 6) embedding
        texts = [row.content for row in chunk_rows]
        try:
            vectors_list = embedding.embed_documents(texts)
        except Exception as exc:  # noqa: BLE001
            mark_chunks_failed(db, [row.id for row in chunk_rows])
            document.status = DOC_STATUS_FAILED
            fail_job(db, job, "embedding_failed", str(exc))
            db.commit()
            return IngestionResult(
                ok=False,
                document_id=document.id,
                index_version=index_version,
                reason=f"embedding_failed: {type(exc).__name__}",
            )

        if len(vectors_list) != len(chunk_rows):
            mark_chunks_failed(db, [row.id for row in chunk_rows])
            document.status = DOC_STATUS_FAILED
            fail_job(db, job, "embedding_count_mismatch")
            db.commit()
            return IngestionResult(
                ok=False,
                document_id=document.id,
                index_version=index_version,
                reason="embedding_count_mismatch",
            )

        # 7) 向量 upsert(带维数校验)
        rows = []
        expected_dim = int(getattr(embedding, "dim", 0) or 0)
        for chunk, vector in zip(chunk_rows, vectors_list):
            if expected_dim and len(vector) != expected_dim:
                mark_chunks_failed(db, [row.id for row in chunk_rows])
                document.status = DOC_STATUS_FAILED
                fail_job(db, job, "vector_dim_mismatch")
                db.commit()
                return IngestionResult(
                    ok=False,
                    document_id=document.id,
                    index_version=index_version,
                    reason="vector_dim_mismatch",
                )
            rows.append(
                {
                    "vector_id": chunk.vector_id,
                    "embedding": list(vector),
                    "chunk_id": chunk.id,
                    "document_id": document.id,
                    "status": "published",
                    "category": source_meta.category or "",
                    "primary_adcode": source_meta.primary_adcode or "",
                    "index_version": index_version,
                }
            )

        try:
            vectors.ensure_collection(expected_dim or len(rows[0]["embedding"]))
            written = vectors.upsert(rows)
        except Exception as exc:  # noqa: BLE001
            mark_chunks_failed(db, [row.id for row in chunk_rows])
            document.status = DOC_STATUS_FAILED
            fail_job(db, job, "vector_upsert_failed", str(exc))
            db.commit()
            return IngestionResult(
                ok=False,
                document_id=document.id,
                index_version=index_version,
                reason=f"vector_upsert_failed: {type(exc).__name__}",
            )

        if written != len(rows):
            mark_chunks_failed(db, [row.id for row in chunk_rows])
            document.status = DOC_STATUS_FAILED
            fail_job(db, job, "vector_count_mismatch")
            db.commit()
            return IngestionResult(
                ok=False,
                document_id=document.id,
                index_version=index_version,
                reason="vector_count_mismatch",
            )

        # 8) 回查校验:必须能从向量库检索到其中一条
        try:
            probe = vectors.search(
                rows[0]["embedding"],
                top_k=1,
                filter_expr=build_filter(status="published", index_version=index_version),
            )
        except Exception:  # noqa: BLE001 - 回查失败视为不可靠,不发布
            probe = []

        if not probe:
            mark_chunks_failed(db, [row.id for row in chunk_rows])
            document.status = DOC_STATUS_FAILED
            fail_job(db, job, "vector_verify_failed")
            db.commit()
            return IngestionResult(
                ok=False,
                document_id=document.id,
                index_version=index_version,
                reason="vector_verify_failed",
            )

        # 9) publish
        mark_chunks_ready(db, [row.id for row in chunk_rows])
        publish_document(db, document.id, expected_chunk_count=len(chunk_rows))
        finish_job(db, job, len(chunk_rows))
        db.commit()

        return IngestionResult(
            ok=True,
            document_id=document.id,
            chunk_count=len(chunk_rows),
            index_version=index_version,
            warnings=loaded.warnings,
        )

    except Exception as exc:  # noqa: BLE001 - 任何失败都不发布
        db.rollback()
        try:
            if document is not None:
                refreshed = db.get(KnowledgeDocument, document.id)
                if refreshed is not None:
                    refreshed.status = DOC_STATUS_FAILED
            fail_job(db, job, "ingest_failed", f"{type(exc).__name__}: {exc}")
            db.commit()
        except Exception:  # noqa: BLE001
            db.rollback()
        return IngestionResult(
            ok=False,
            index_version=index_version,
            reason=f"{type(exc).__name__}: {exc}",
        )


def remove_document(db: Session, document_id: int, *, vectors: Any) -> bool:
    """下线:先 archive(读路径立即不可见),再删向量。"""
    from sqlalchemy import select

    from app.models.knowledge_chunk import KnowledgeChunk

    document = db.get(KnowledgeDocument, document_id)
    if document is None:
        return False

    job = create_job(db, document_id=document_id, action="delete", index_version=document.index_version)
    try:
        archive_document(db, document_id)
        db.commit()

        chunk_rows = list(
            db.scalars(select(KnowledgeChunk).where(KnowledgeChunk.document_id == document_id))
        )
        vector_ids = [row.vector_id for row in chunk_rows if row.vector_id]
        deleted = vectors.delete(vector_ids) if vector_ids else 0
        finish_job(db, job, deleted)
        db.commit()
        return True
    except Exception as exc:  # noqa: BLE001
        db.rollback()
        fail_job(db, job, "delete_failed", f"{type(exc).__name__}: {exc}")
        db.commit()
        return False


def reconcile_index(db: Session, *, vectors: Any, index_version: str) -> dict[str, Any]:
    """对比 MySQL 已发布片段与向量库,报告缺失/孤儿(只报告,不自动修)。"""
    from sqlalchemy import select

    from app.models.knowledge_chunk import KnowledgeChunk

    published = list(
        db.scalars(
            select(KnowledgeChunk).where(KnowledgeChunk.index_status == "ready")
        )
    )
    expected_ids = {row.vector_id for row in published if row.vector_id}
    actual_count = vectors.count()

    return {
        "index_version": index_version,
        "mysql_ready_chunks": len(published),
        "expected_vectors": len(expected_ids),
        "vector_store_rows": actual_count,
        "missing_vectors": max(0, len(expected_ids) - actual_count),
        "suspicious_extra": max(0, actual_count - len(expected_ids)),
    }


def ingest_manifest(
    db: Session,
    manifest_path: str | Path,
    *,
    embedding: Any,
    vectors: Any,
    chunk_size: int = 700,
    chunk_overlap: int = 120,
) -> list[IngestionResult]:
    """批量导入 manifest.json;单文档失败只影响它自己。"""
    raw = json.loads(Path(manifest_path).read_text(encoding="utf-8"))
    entries = raw.get("documents") if isinstance(raw, dict) else raw
    if not isinstance(entries, list):
        raise ValueError("manifest 格式不正确:应为数组或 {documents: [...]}")

    results: list[IngestionResult] = []
    for entry in entries:
        try:
            file_path = entry.get("path") or entry.get("file")
            meta = entry.get("meta") or entry
            results.append(
                ingest_file(
                    db,
                    file_path,
                    meta,
                    embedding=embedding,
                    vectors=vectors,
                    chunk_size=chunk_size,
                    chunk_overlap=chunk_overlap,
                )
            )
        except Exception as exc:  # noqa: BLE001 - 单条失败隔离
            results.append(IngestionResult(ok=False, reason=f"{type(exc).__name__}: {exc}"))
    return results
