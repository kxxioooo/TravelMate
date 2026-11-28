"""RAG 测试共用工具。

为什么单独一个模块而不是塞进 conftest:
- 只有 RAG 测试需要 milvus/hash embedding,普通测试不该被迫加载它;
- 这里显式重置三类进程内缓存(embedding / 向量库 / BM25),避免用例互相污染。
"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

from sqlalchemy.orm import Session

from app.services.rag import embedding_provider, lexical_index, vector_store
from app.services.rag.indexing_service import ingest_manifest

BACKEND_ROOT = Path(__file__).resolve().parents[1]
SEED_DIR = BACKEND_ROOT / "app" / "data" / "seed_knowledge"
TEST_CHUNK_SIZE = 500
TEST_CHUNK_OVERLAP = 80


def make_settings(tmp_path: Path, *, collection: str = "travelmate_knowledge_pytest") -> SimpleNamespace:
    """测试用设置:hash embedding(离线、确定性)+ 临时 Milvus 文件。"""
    return SimpleNamespace(
        rag_enabled=True,
        rag_local_enabled=True,
        rag_web_enabled=False,
        rag_memory_enabled=True,
        rag_embedding_provider="hash",
        rag_embedding_model="BAAI/bge-m3",
        rag_embedding_batch_size=4,
        rag_embedding_dim=64,
        rag_milvus_uri=(tmp_path / "milvus.db").as_posix(),
        rag_collection=collection,
        rag_chunk_size=TEST_CHUNK_SIZE,
        rag_chunk_overlap=TEST_CHUNK_OVERLAP,
        rag_dense_top_k=10,
        rag_bm25_top_k=10,
        rag_final_top_k=6,
        rag_max_evidence_chars=6000,
        rag_max_tool_searches_per_turn=1,
        rag_retrieval_timeout_seconds=12.0,
        web_search_provider="none",
        tavily_api_key="",
        web_search_max_results=5,
        web_search_timeout_seconds=8.0,
        web_page_max_bytes=1_048_576,
        web_cache_ttl_seconds=3600,
    )


def reset_rag_caches() -> None:
    """清空 embedding provider / 向量库 / BM25 三类缓存。"""
    embedding_provider.reset_embedding_cache()
    vector_store.reset_vector_store_cache()
    lexical_index.invalidate_index()


def seed_documents(session: Session, settings: SimpleNamespace) -> list:
    """把种子资料入库(两份 md),返回 IngestionResult 列表。"""
    provider = embedding_provider.get_embedding_provider(settings)
    store = vector_store.get_vector_store(settings)
    try:
        return ingest_manifest(
            session,
            SEED_DIR / "manifest.json",
            embedding=provider,
            vectors=store,
            chunk_size=TEST_CHUNK_SIZE,
            chunk_overlap=TEST_CHUNK_OVERLAP,
        )
    finally:
        store.close()


def get_provider_and_store(settings: SimpleNamespace):
    provider = embedding_provider.get_embedding_provider(settings)
    store = vector_store.get_vector_store(settings)
    return provider, store
