#!/usr/bin/env python3
"""RAG 知识入库 CLI(任务书《RAG》§6.8)。

为什么是 CLI 而不是 HTTP:embedding 很重,绝不能放在 FastAPI 请求线程里跑。

用法:
    cd backend
    python scripts/rag_ingest.py --manifest app/data/seed_knowledge/manifest.json
    python scripts/rag_ingest.py --manifest ... --dry-run     # 只校验不写库
    python scripts/rag_ingest.py --file app/data/seed_knowledge/xihu.md \
        --title 杭州西湖 --adcode 330100 --category culture

退出码:0 全部成功;1 有失败;2 参数错误。
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

BACKEND_ROOT = Path(__file__).resolve().parents[1]
if str(BACKEND_ROOT) not in sys.path:
    sys.path.insert(0, str(BACKEND_ROOT))

from app.core.config import get_settings  # noqa: E402
from app.db.session import SessionLocal  # noqa: E402
from app.services.rag import document_loader  # noqa: E402
from app.services.rag.chunking_service import build_chunks  # noqa: E402
from app.services.rag.document_cleaner import clean_document_text  # noqa: E402
from app.services.rag.embedding_provider import get_embedding_provider  # noqa: E402
from app.services.rag.indexing_service import ingest_file, ingest_manifest  # noqa: E402
from app.services.rag.vector_store import get_vector_store  # noqa: E402


def _dry_run(path: Path, meta_payload: dict, chunk_size: int, chunk_overlap: int) -> int:
    """只做读取/清洗/分块/校验,不写任何库。"""
    try:
        meta = document_loader.validate_source_metadata(meta_payload)
        loaded = document_loader.load_document(path, meta)
        body = clean_document_text(loaded.text)
        chunks = build_chunks(loaded, chunk_size=chunk_size, chunk_overlap=chunk_overlap)
    except Exception as exc:  # noqa: BLE001
        print(f"[dry-run] FAILED {path.name}: {type(exc).__name__}: {exc}")
        return 1

    print(f"[dry-run] OK {path.name}")
    print(f"  标题: {meta.title}")
    print(f"  审核状态: {'approved=true → 会入库' if meta.approved else 'approved=false → 会跳过(未审核不得发布)'}")
    if meta.source_url:
        print(f"  来源: {meta.source_url[:80]}")
    if meta.license_note:
        print(f"  许可: {meta.license_note[:80]}")
    print(f"  adcode: {', '.join(meta.city_adcodes) or '(无)'} | 类别: {meta.category} | 语言: {meta.language}")
    print(f"  正文字符数: {len(body)}")
    print(f"  章节数: {len(loaded.sections)}")
    print(f"  片段数: {len(chunks)}")
    for chunk in chunks[:3]:
        preview = chunk.content.replace("\n", " ")[:60]
        print(f"    #{chunk.chunk_index} [{chunk.heading_path}] {len(chunk.content)}字: {preview}…")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="TravelMate RAG 知识入库")
    parser.add_argument("--manifest", help="manifest.json 路径(批量导入)")
    parser.add_argument("--file", help="单个文件路径")
    parser.add_argument("--title", default="", help="单文件模式的标题")
    parser.add_argument("--adcode", default="", help="主城市 adcode(可空)")
    parser.add_argument("--category", default="culture")
    parser.add_argument("--language", default="zh-CN")
    parser.add_argument("--source-url", default="")
    parser.add_argument("--license-note", default="")
    parser.add_argument("--dry-run", action="store_true", help="只校验,不写库")
    args = parser.parse_args(argv)

    if not args.manifest and not args.file:
        parser.print_help()
        return 2

    settings = get_settings()
    chunk_size = int(settings.rag_chunk_size)
    chunk_overlap = int(settings.rag_chunk_overlap)

    print(
        f"provider={settings.rag_embedding_provider} "
        f"chunk={chunk_size} overlap={chunk_overlap} "
        f"collection={settings.rag_collection}"
    )

    if args.dry_run:
        if args.manifest:
            import json

            raw = json.loads(Path(args.manifest).read_text(encoding="utf-8"))
            entries = raw.get("documents") if isinstance(raw, dict) else raw
            failures = 0
            for entry in entries or []:
                path = document_loader.resolve_under_seed_root(entry.get("file") or entry.get("path"))
                failures += _dry_run(path, entry.get("meta") or entry, chunk_size, chunk_overlap)
            return 0 if failures == 0 else 1

        path = document_loader.resolve_under_seed_root(args.file)
        payload = {
            "title": args.title or path.stem,
            "primary_adcode": args.adcode or None,
            "city_adcodes": [args.adcode] if args.adcode else [],
            "category": args.category,
            "language": args.language,
            "source_url": args.source_url or None,
            "license_note": args.license_note or None,
        }
        return _dry_run(path, payload, chunk_size, chunk_overlap)

    embedding = get_embedding_provider(settings)
    vectors = get_vector_store(settings)

    db = SessionLocal()
    try:
        if args.manifest:
            results = ingest_manifest(
                db,
                args.manifest,
                embedding=embedding,
                vectors=vectors,
                chunk_size=chunk_size,
                chunk_overlap=chunk_overlap,
            )
        else:
            payload = {
                "title": args.title or Path(args.file).stem,
                "primary_adcode": args.adcode or None,
                "city_adcodes": [args.adcode] if args.adcode else [],
                "category": args.category,
                "language": args.language,
                "source_url": args.source_url or None,
                "license_note": args.license_note or None,
            }
            results = [
                ingest_file(
                    db,
                    args.file,
                    payload,
                    embedding=embedding,
                    vectors=vectors,
                    chunk_size=chunk_size,
                    chunk_overlap=chunk_overlap,
                )
            ]
    finally:
        db.close()

    failures = 0
    skipped = 0
    published = 0
    for index, result in enumerate(results, start=1):
        if result.ok and result.skipped:
            skipped += 1
            print(
                f"[{index}] SKIP({result.reason}) document_id={result.document_id} "
                f"version={result.index_version}"
            )
        elif result.ok:
            published += 1
            print(
                f"[{index}] OK document_id={result.document_id} "
                f"chunks={result.chunk_count} version={result.index_version}"
            )
        else:
            failures += 1
            print(f"[{index}] FAILED document_id={result.document_id} reason={result.reason}")

    print(f"\n完成:{published} 已发布 / {skipped} 跳过 / {failures} 失败")
    if skipped:
        print("提示:skipped=not_approved 表示该资料未通过人工审核,按导入指南要求不予发布。")
    return 0 if failures == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
