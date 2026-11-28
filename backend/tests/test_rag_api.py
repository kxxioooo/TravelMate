"""RAG HTTP 接口测试(任务书《RAG》§11.1 / §14.1)。

覆盖:
- 未登录访问被拒;
- `/rag/status` 默认关闭时如实报告,且不泄露路径/Key;
- RAG 关闭时 `/rag/search` 返回 ``disabled`` 而不是报错或编造结果;
- 启用且已有索引时能检索到本地资料;
- `/rag/citations/{message_id}` 的归属校验:别人的/不存在的统一 404;
- 已保存的引用能按编号顺序读回;
- 管理路由**没有**被注册(当前用户模型没有管理员角色)。
"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from sqlalchemy import select

from app.models.conversation import Conversation
from app.models.message import Message
from app.models.rag_message_citation import RagMessageCitation
from app.services.rag import embedding_provider, lexical_index, vector_store
from app.services.rag.indexing_service import ingest_manifest

BACKEND_ROOT = Path(__file__).resolve().parents[1]
SEED_DIR = BACKEND_ROOT / "app" / "data" / "seed_knowledge"


def _register_and_login(client, payload) -> None:
    client.post("/api/v1/auth/register", json=payload)
    response = client.post(
        "/api/v1/auth/login",
        json={"email": payload["email"], "password": payload["password"]},
    )
    assert response.status_code == 200


def _rag_settings(tmp_path) -> SimpleNamespace:
    return SimpleNamespace(
        rag_enabled=True,
        rag_local_enabled=True,
        rag_web_enabled=False,
        rag_memory_enabled=False,
        rag_embedding_provider="hash",
        rag_embedding_model="BAAI/bge-m3",
        rag_embedding_batch_size=4,
        rag_embedding_dim=64,
        rag_milvus_uri=(tmp_path / "milvus.db").as_posix(),
        rag_collection="travelmate_knowledge_api_test",
        rag_dense_top_k=10,
        rag_bm25_top_k=10,
        rag_final_top_k=6,
        rag_max_evidence_chars=6000,
        rag_max_tool_searches_per_turn=1,
        web_search_provider="none",
        tavily_api_key="",
        web_search_max_results=5,
        web_search_timeout_seconds=8.0,
        web_page_max_bytes=1_048_576,
        web_cache_ttl_seconds=3600,
    )


@pytest.fixture
def rag_env(tmp_path):
    """把 RAG 相关的进程内缓存全部重置,避免用例之间互相污染。"""
    embedding_provider.reset_embedding_cache()
    vector_store.reset_vector_store_cache()
    lexical_index.invalidate_index()
    yield tmp_path
    embedding_provider.reset_embedding_cache()
    vector_store.reset_vector_store_cache()
    lexical_index.invalidate_index()


# --------------------------------------------------------------------------- #
# 鉴权与状态
# --------------------------------------------------------------------------- #
def test_rag_status_requires_login(client_fixture):
    response = client_fixture.get("/api/v1/rag/status")
    assert response.status_code == 401


def test_rag_status_reports_disabled_by_default(client_fixture, user_payload_fixture):
    """关闭时如实报告 enabled=false,且不泄露内部信息。

    显式 patch 设置:**不依赖开发机 .env 的当前值**(本地可能已 RAG_ENABLED=true)。
    """
    _register_and_login(client_fixture, user_payload_fixture)

    off = SimpleNamespace(
        rag_enabled=False,
        rag_local_enabled=False,
        rag_web_enabled=False,
        rag_embedding_provider="bge-m3",
        rag_embedding_model="BAAI/bge-m3",
    )
    with patch("app.api.routes.rag.get_settings", return_value=off):
        response = client_fixture.get("/api/v1/rag/status")

    assert response.status_code == 200

    body = response.json()
    assert body["enabled"] is False
    assert body["document_count"] == 0
    assert body["index_ready"] is False

    # 不允许泄露内部路径 / Key / 源码信息
    text = response.text
    for leaked in ("milvus", ".db", "sqlite", "api_key", "TAVILY"):
        assert leaked not in text


def test_rag_admin_routes_are_not_registered(client_fixture, user_payload_fixture):
    """当前用户模型没有管理员角色,管理路由必须根本不存在。"""
    _register_and_login(client_fixture, user_payload_fixture)

    assert client_fixture.get("/api/v1/rag/admin/documents").status_code == 404
    assert client_fixture.post("/api/v1/rag/admin/ingestions", json={}).status_code == 404


# --------------------------------------------------------------------------- #
# 检索
# --------------------------------------------------------------------------- #
def test_rag_search_returns_disabled_when_off(client_fixture, user_payload_fixture):
    """RAG 关闭时必须返回 disabled(不依赖开发机 .env 的当前值)。"""
    _register_and_login(client_fixture, user_payload_fixture)

    off = SimpleNamespace(rag_enabled=False, rag_local_enabled=False, rag_web_enabled=False)
    with patch("app.api.routes.rag.get_settings", return_value=off):
        response = client_fixture.post("/api/v1/rag/search", json={"query": "武侯祠的历史"})

    assert response.status_code == 200

    body = response.json()
    assert body["status"] == "disabled"
    assert body["results"] == []
    assert body["total_returned"] == 0


def test_rag_search_validates_query_length(client_fixture, user_payload_fixture):
    _register_and_login(client_fixture, user_payload_fixture)

    assert client_fixture.post("/api/v1/rag/search", json={"query": "武"}).status_code == 422
    assert (
        client_fixture.post("/api/v1/rag/search", json={"query": "查询", "top_k": 99}).status_code
        == 422
    )


def test_rag_search_finds_local_knowledge(
    client_fixture, user_payload_fixture, override_test_db, rag_env
):
    _register_and_login(client_fixture, user_payload_fixture)
    settings = _rag_settings(rag_env)

    # 用同一个测试 engine 建会话,把种子资料入库
    session = next(override_test_db())
    try:
        provider = embedding_provider.get_embedding_provider(settings)
        store = vector_store.get_vector_store(settings)
        results = ingest_manifest(
            session,
            SEED_DIR / "manifest.json",
            embedding=provider,
            vectors=store,
            chunk_size=500,
            chunk_overlap=80,
        )
        assert all(item.ok for item in results), [item.reason for item in results]
        store.close()
    finally:
        session.close()

    embedding_provider.reset_embedding_cache()
    vector_store.reset_vector_store_cache()
    lexical_index.invalidate_index()

    with patch("app.api.routes.rag.get_settings", return_value=settings):
        response = client_fixture.post(
            "/api/v1/rag/search", json={"query": "武侯祠的历史背景", "top_k": 5}
        )

    assert response.status_code == 200
    body = response.json()
    assert body["status"] in {"ok", "partial"}
    assert body["total_returned"] > 0
    titles = [item["title"] for item in body["results"]]
    assert any("武侯祠" in title for title in titles), titles

    # 返回的是公开来源,编号从 1 开始
    assert body["results"][0]["id"] == 1
    # 不返回私人画像原文
    assert "user_profile" not in response.text


# --------------------------------------------------------------------------- #
# 引用
# --------------------------------------------------------------------------- #
def test_rag_citations_404_for_unknown_message(client_fixture, user_payload_fixture):
    _register_and_login(client_fixture, user_payload_fixture)

    response = client_fixture.get("/api/v1/rag/citations/999999")
    assert response.status_code == 404


def test_rag_citations_404_for_other_users_message(
    client_fixture, user_payload_fixture, override_test_db
):
    _register_and_login(client_fixture, user_payload_fixture)

    session = next(override_test_db())
    try:
        conversation = Conversation(user_id=987654, title="别人的会话")
        session.add(conversation)
        session.flush()
        message = Message(
            conversation_id=conversation.id, role="assistant", content="别人看到的回答"
        )
        session.add(message)
        session.commit()
        foreign_message_id = message.id
    finally:
        session.close()

    # 存在但不属于本人 → 与不存在同样 404(不允许枚举)
    response = client_fixture.get(f"/api/v1/rag/citations/{foreign_message_id}")
    assert response.status_code == 404


def test_rag_citations_returns_saved_rows(
    client_fixture, user_payload_fixture, override_test_db
):
    _register_and_login(client_fixture, user_payload_fixture)

    session = next(override_test_db())
    try:
        # 找到当前登录用户
        from app.models.user import User

        user = session.scalar(select(User).where(User.email == user_payload_fixture["email"]))
        assert user is not None

        conversation = Conversation(user_id=user.id, title="引用测试")
        session.add(conversation)
        session.flush()

        message = Message(
            conversation_id=conversation.id, role="assistant", content="依据资料[1][2]"
        )
        session.add(message)
        session.flush()

        session.add_all(
            [
                RagMessageCitation(
                    message_id=message.id,
                    ordinal=2,
                    source_type="web",
                    source_id="https://example.com/xihu",
                    title="杭州西湖",
                    url="https://example.com/xihu",
                    snippet="西湖位于杭州",
                ),
                RagMessageCitation(
                    message_id=message.id,
                    ordinal=1,
                    source_type="local",
                    source_id="42",
                    title="成都武侯祠",
                    snippet="武侯祠位于成都",
                    page_number=3,
                ),
            ]
        )
        session.commit()
        message_id = message.id
    finally:
        session.close()

    response = client_fixture.get(f"/api/v1/rag/citations/{message_id}")
    assert response.status_code == 200

    body = response.json()
    assert body["message_id"] == message_id
    # 必须按编号升序返回
    assert [item["id"] for item in body["citations"]] == [1, 2]
    assert body["citations"][0]["source_type"] == "local"
    assert body["citations"][0]["page_number"] == 3
    assert body["citations"][1]["url"] == "https://example.com/xihu"
