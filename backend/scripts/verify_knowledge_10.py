#!/usr/bin/env python3
"""Verify the 10 approved TravelMate knowledge files against MySQL and Milvus Lite.

Commands, run from backend/:
  python scripts/verify_knowledge_10.py --check
  python scripts/verify_knowledge_10.py --ingest
  python scripts/verify_knowledge_10.py --repair-vectors

This program intentionally fails closed. It does not treat an approved manifest,
a success message from ingestion, or a Milvus total row count as verification.
"""
from __future__ import annotations

import argparse
import json
import math
import sys
from datetime import datetime, timezone
from pathlib import Path

from sqlalchemy import select

# 本文件位于 <repo>/backend/scripts/,所以 backend 根是 parents[1]
BACKEND_ROOT = Path(__file__).resolve().parents[1]
if str(BACKEND_ROOT) not in sys.path:
    sys.path.insert(0, str(BACKEND_ROOT))

from app.core.config import get_settings  # noqa: E402
from app.db.session import SessionLocal  # noqa: E402
from app.models.knowledge_chunk import CHUNK_DELETED, CHUNK_READY, KnowledgeChunk  # noqa: E402
from app.models.knowledge_document import DOC_STATUS_PUBLISHED, KnowledgeDocument  # noqa: E402
from app.services.rag.embedding_provider import get_embedding_provider  # noqa: E402
from app.services.rag.indexing_service import ingest_manifest  # noqa: E402
from app.services.rag.vector_store import get_vector_store  # noqa: E402

DEFAULT_MANIFEST = BACKEND_ROOT / "app/data/knowledge_sources/manifest.json"


def _source_file(entry: dict, manifest_path: Path) -> Path:
    root = manifest_path.parent.resolve()
    relative = entry.get("path") or entry.get("file")
    if not isinstance(relative, str) or not relative:
        raise ValueError("manifest entry missing path")
    path = (root / relative).resolve()
    if not path.is_relative_to(root) or not path.is_file():
        raise ValueError(f"missing or unsafe source file: {relative}")
    return path


def load_manifest(manifest_path: Path) -> list[dict]:
    raw = json.loads(manifest_path.read_text(encoding="utf-8"))
    entries = raw.get("documents") if isinstance(raw, dict) else raw
    if not isinstance(entries, list) or len(entries) != 10:
        raise ValueError("manifest must have exactly ten documents")
    urls: set[str] = set()
    files: set[str] = set()
    for item in entries:
        if not isinstance(item, dict) or item.get("approved") is not True:
            raise ValueError("each document must be explicitly approved")
        src = item.get("source_url")
        if not isinstance(src, str) or not src.startswith("https://"):
            raise ValueError("each entry must carry an https source URL")
        path = _source_file(item, manifest_path)
        if src in urls or str(path) in files:
            raise ValueError("duplicate URL or file in manifest")
        urls.add(src)
        files.add(str(path))
    return entries


def find_document(db, entry: dict) -> KnowledgeDocument:
    rows = db.scalars(select(KnowledgeDocument).where(
        KnowledgeDocument.source_url == entry["source_url"],
        KnowledgeDocument.title == entry["title"],
    )).all()
    published = [d for d in rows if d.status == DOC_STATUS_PUBLISHED]
    if len(published) != 1:
        raise ValueError(f"expected exactly one published document; found {len(published)}")
    return published[0]


def load_chunks(db, doc: KnowledgeDocument, version: str) -> list[KnowledgeChunk]:
    rows = db.scalars(select(KnowledgeChunk).where(
        KnowledgeChunk.document_id == doc.id,
        KnowledgeChunk.index_status != CHUNK_DELETED,
    ).order_by(KnowledgeChunk.chunk_index)).all()
    if not rows:
        raise ValueError("document has zero chunks")
    if doc.index_version != version:
        raise ValueError(f"document index version mismatch: {doc.index_version!r} vs {version!r}")
    for c in rows:
        if c.index_status != CHUNK_READY or not c.vector_id or not c.content.strip():
            raise ValueError(f"chunk {c.id} not ready / missing vector id / empty content")
    if len({c.vector_id for c in rows}) != len(rows):
        raise ValueError("duplicate vector IDs among chunks")
    return rows


def get_existing_vector_ids(vectors, ids: set[str]) -> set[str]:
    """Query actual per-chunk Milvus keys, not overall collection row count."""
    if not ids:
        return set()
    client = vectors._ensure_loaded()  # uses existing lazy-loaded Milvus wrapper
    if not client.has_collection(vectors.collection):
        return set()
    found: set[str] = set()
    ordered = sorted(ids)
    for start in range(0, len(ordered), 50):
        batch = ordered[start:start + 50]
        # vector_ids are SHA256 derived by the server, never arbitrary user strings.
        expr = f"vector_id in {json.dumps(batch, ensure_ascii=False)}"
        rows = client.query(
            collection_name=vectors.collection,
            filter=expr,
            output_fields=["vector_id", "chunk_id", "document_id", "index_version"],
            limit=100,
        )
        for row in rows:
            vector_id = str(row.get("vector_id", ""))
            if vector_id in ids:
                found.add(vector_id)
    return found


def repair_missing_vectors(doc, chunks, missing: set[str], vectors, embedding, version: str) -> int:
    subset = [c for c in chunks if c.vector_id in missing]
    if not subset:
        return 0
    vectors.ensure_collection(_embedding_dim(embedding))
    values = embedding.embed_documents([c.content for c in subset])
    if len(values) != len(subset):
        raise ValueError("embedding batch output count mismatch")
    rows = []
    for chunk, embedding_vector in zip(subset, values):
        if len(embedding_vector) != _embedding_dim(embedding) or not all(math.isfinite(x) for x in embedding_vector):
            raise ValueError("invalid embedding dimension or value")
        rows.append({
            "vector_id": chunk.vector_id,
            "embedding": list(embedding_vector),
            "chunk_id": chunk.id,
            "document_id": doc.id,
            "status": "published",
            "category": doc.category,
            "primary_adcode": doc.primary_adcode or "",
            "index_version": version,
        })
    inserted = vectors.upsert(rows)
    if inserted != len(rows):
        raise ValueError(f"upsert wrote {inserted}/{len(rows)} rows")
    return inserted


def check_all(db, entries, vectors, embedding, *, repair: bool) -> tuple[list[dict], bool]:
    version = str(embedding.version)
    results = []
    all_ok = True
    for entry in entries:
        row = {"title": entry["title"], "source_url": entry["source_url"], "ok": False}
        try:
            doc = find_document(db, entry)
            chunks = load_chunks(db, doc, version)
            expected = {c.vector_id for c in chunks}
            actual = get_existing_vector_ids(vectors, expected)
            missing = expected - actual
            repaired = 0
            if missing and repair:
                repaired = repair_missing_vectors(doc, chunks, missing, vectors, embedding, version)
                actual = get_existing_vector_ids(vectors, expected)
                missing = expected - actual
            row.update({
                "document_id": doc.id,
                "expected_chunks": len(expected),
                "found_vectors": len(actual),
                "repaired": repaired,
                "missing_vector_ids": sorted(missing),
                "index_version": version,
                "ok": not missing,
            })
            if not missing:
                # Verify that actual semantic retrieval (not just an ID query) works.
                # This uses the same BGE-M3 query encoder and filtered Milvus collection.
                query_vector = embedding.embed_query(chunks[0].content)
                hits = vectors.search(
                    query_vector,
                    top_k=min(10, len(chunks)),
                    filter_expr=(f'status == "published" and '
                                 f'document_id == {doc.id} and '
                                 f'index_version == "{version}"'),
                )
                if not any(hit.get("vector_id") in expected for hit in hits):
                    row["ok"] = False
                    row["reason"] = "semantic search did not retrieve a matching chunk"
                row["semantic_hits"] = len(hits)
            if missing:
                row["reason"] = f"{len(missing)} vectors missing"
        except Exception as exc:
            row["reason"] = f"{type(exc).__name__}: {exc}"
        all_ok &= bool(row["ok"])
        results.append(row)
        print(f"[{'OK' if row['ok'] else 'FAIL'}] {row['title']}: "
              f"vectors={row.get('found_vectors', 0)}/{row.get('expected_chunks', '?')}, "
              f"{row.get('reason', '')}")
    return results, all_ok


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    modes = parser.add_mutually_exclusive_group(required=True)
    modes.add_argument("--check", action="store_true", help="read-only verification")
    modes.add_argument("--ingest", action="store_true", help="run existing ingestion, then verify")
    modes.add_argument("--repair-vectors", action="store_true", help="repair missing same-version vectors, then verify")
    parser.add_argument("--manifest", type=Path, default=DEFAULT_MANIFEST)
    parser.add_argument(
        "--report",
        type=Path,
        default=BACKEND_ROOT / "var" / "knowledge_10_report.json",
        help="检查报告输出路径(默认 backend/var/,不污染仓库根)",
    )
    args = parser.parse_args(argv)
    try:
        manifest_path = args.manifest.resolve()
        entries = load_manifest(manifest_path)
        settings = get_settings()
        if settings.rag_embedding_provider.lower() != "bge-m3":
            raise ValueError("Production verification requires RAG_EMBEDDING_PROVIDER=bge-m3")
        embedding = get_embedding_provider(settings)
        vectors = get_vector_store(settings)
        if args.ingest:
            with SessionLocal() as db:
                ingest_results = ingest_manifest(
                    db, manifest_path, embedding=embedding, vectors=vectors,
                    chunk_size=int(settings.rag_chunk_size),
                    chunk_overlap=int(settings.rag_chunk_overlap),
                )
                failures = [r for r in ingest_results if not r.ok]
                if failures:
                    print(f"Ingestion reported {len(failures)} failures; continuing to verification", file=sys.stderr)
        with SessionLocal() as db:
            results, ok = check_all(db, entries, vectors, embedding, repair=args.repair_vectors)
        payload = {
            "checked_at": datetime.now(timezone.utc).isoformat(),
            "provider": settings.rag_embedding_provider,
            "embedding_version": embedding.version,
            "collection": settings.rag_collection,
            "documents_expected": 10,
            "documents_verified": sum(bool(r["ok"]) for r in results),
            "success": ok,
            "documents": results,
        }
        args.report.parent.mkdir(parents=True, exist_ok=True)
        args.report.write_text(json.dumps(payload, ensure_ascii=False, indent=2, default=str), encoding="utf-8")
        print(f"Report: {args.report}")
        return 0 if ok else 1
    except Exception as exc:
        print(f"Verification failed: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
