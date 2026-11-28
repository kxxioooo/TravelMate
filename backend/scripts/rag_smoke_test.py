#!/usr/bin/env python3
"""RAG 知识库冒烟测试(导入指南第四步要求)。

用法:
    cd backend
    python scripts/rag_smoke_test.py --query "成都武侯祠历史"
    python scripts/rag_smoke_test.py --query "故宫" --top-k 5 --json

判定标准(导入指南):**必须返回真实已发布文档中与问题相关的片段及其来源/文档 ID**,
不能用预设的假结果代替检索。所以本脚本:

1. 走真实链路:embedding → Milvus 向量召回 ∥ BM25 → RRF → MySQL 回查发布状态;
2. 打印每条命中的 chunk_id / document_id / 标题 / 来源 / 分数 / 正文摘要;
3. 一条都没命中时**退出码 1**,并明确说明"未检索到",绝不打印伪造结果。
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

BACKEND_ROOT = Path(__file__).resolve().parents[1]
if str(BACKEND_ROOT) not in sys.path:
    sys.path.insert(0, str(BACKEND_ROOT))

from app.core.config import get_settings  # noqa: E402
from app.db.session import SessionLocal  # noqa: E402
from app.services.rag import evidence_service, lexical_index, local_retriever  # noqa: E402
from app.services.rag.contracts import RetrievalRequest  # noqa: E402
from app.services.rag.embedding_provider import get_embedding_provider  # noqa: E402
from app.services.rag.vector_store import get_vector_store  # noqa: E402


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="TravelMate RAG 检索冒烟测试")
    parser.add_argument("--query", required=True, help="要检索的问题")
    parser.add_argument("--top-k", type=int, default=5, help="返回条数(1~10)")
    parser.add_argument("--json", action="store_true", help="以 JSON 输出,便于脚本消费")
    args = parser.parse_args(argv)

    query = (args.query or "").strip()
    if len(query) < 2:
        print("查询至少 2 个字符", file=sys.stderr)
        return 2

    top_k = max(1, min(int(args.top_k), 10))
    settings = get_settings()

    if not bool(getattr(settings, "rag_enabled", False)):
        print(
            "RAG_ENABLED=false:检索链路未启用。请先设置 RAG_ENABLED=true 再跑冒烟测试。",
            file=sys.stderr,
        )
        return 2

    embedding = None
    vectors = None
    index_version = None
    try:
        embedding = get_embedding_provider(settings)
        vectors = get_vector_store(settings)
        vectors.ensure_collection(int(getattr(embedding, "dim", 1024) or 1024))
        index_version = str(getattr(embedding, "version", "") or "") or None
    except Exception as exc:  # noqa: BLE001 - 向量库不可用时仍可走 BM25
        if not args.json:
            print(f"[warn] 向量库不可用,将只用 BM25:{type(exc).__name__}: {exc}")

    db = SessionLocal()
    try:
        result = local_retriever.retrieve_local(
            db,
            RetrievalRequest(question=query, locale=str(getattr(settings, "default_locale", "zh-CN"))),
            embedding=embedding,
            vectors=vectors,
            index_version=index_version,
            dense_top_k=int(getattr(settings, "rag_dense_top_k", 20) or 20),
            bm25_top_k=int(getattr(settings, "rag_bm25_top_k", 20) or 20),
            final_top_k=top_k,
            max_chars=int(getattr(settings, "rag_max_evidence_chars", 6000) or 6000),
        )

        payload = {
            "query": query,
            "status": result.status,
            "dense_ok": result.dense_ok,
            "sparse_ok": result.sparse_ok,
            "warnings": list(result.warnings),
            "provider": str(getattr(settings, "rag_embedding_provider", "")),
            "index_version": index_version,
            "total_returned": len(result.hits),
            "hits": [
                {
                    "ordinal": index,
                    "chunk_id": hit.chunk_id,
                    "document_id": hit.document_id,
                    "title": hit.title,
                    "source_url": hit.source_url,
                    "source_name": hit.source_name,
                    "category": hit.category,
                    "city_adcodes": list(hit.city_adcodes),
                    "score": round(float(hit.score), 6),
                    "content": hit.content[:400],
                }
                for index, hit in enumerate(result.hits, start=1)
            ],
        }
    finally:
        db.close()
        lexical_index.invalidate_index()
        try:
            if vectors is not None:
                vectors.close()
        except Exception:  # noqa: BLE001
            pass

    if args.json:
        print(json.dumps(payload, ensure_ascii=False, indent=2))
    else:
        print(f"查询:{query}")
        print(
            f"状态={result.status} provider={payload['provider']} "
            f"dense={'ok' if result.dense_ok else 'fail'} sparse={'ok' if result.sparse_ok else 'fail'}"
        )
        if not result.hits:
            print(
                "\n未检索到任何已发布知识片段。\n"
                "可能原因:知识库为空 / 资料尚未审核通过(approved=false)/ RAG_ENABLED=false / 索引未建立。\n"
                "本脚本不会输出伪造结果。"
            )
            return 1

        print(f"\n命中 {len(result.hits)} 条(均来自已发布文档):\n")
        for index, hit in enumerate(result.hits, start=1):
            print(f"[{index}] doc_id={hit.document_id} chunk_id={hit.chunk_id} score={hit.score:.6f}")
            print(f"    标题:{hit.title}")
            if hit.source_url:
                print(f"    来源:{hit.source_url}")
            if hit.city_adcodes:
                print(f"    城市:{', '.join(hit.city_adcodes)}")
            print(f"    正文:{hit.content[:180].replace(chr(10), ' ')}…")
            print()

    # 命中必须是真实发布文档:再核一遍(防止将来有人绕过回查)
    if result.hits:
        try:
            db = SessionLocal()
            try:
                verified = evidence_service.to_evidence_items(result.hits)
                valid, dropped = evidence_service.validate_evidence(verified)
            finally:
                db.close()
            if dropped:
                print(f"[warn] 有来源未通过证据校验:{dropped}", file=sys.stderr)
            if not valid:
                print("证据校验未通过,冒烟测试失败", file=sys.stderr)
                return 1
        except Exception as exc:  # noqa: BLE001
            print(f"[warn] 证据校验异常:{type(exc).__name__}: {exc}", file=sys.stderr)

    return 0 if result.hits else 1


if __name__ == "__main__":
    raise SystemExit(main())
