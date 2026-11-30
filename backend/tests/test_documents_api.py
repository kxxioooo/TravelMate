"""文档 API 的鉴权、下载与删除测试(任务书 v0.3.5 §4.6 / §4.8 D08)。

用独立的 SQLite + 独立私有存储目录,DeepSeek 被 mock 成返回固定行程;
文件是真的,下载走真实 FileResponse。
"""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.core.config import get_settings
from app.db.base import Base
from app.db.session import get_db
from app.models.user import User
from app.services.documents import generation_service
from app.services.documents.contracts import GenerationRequest

API = "/api/v1"

DRAFT = {
    "title": "杭州两日游",
    "language": "zh-CN",
    "cities": [{"name": "杭州", "city_name": "杭州"}],
    "travel_days": 2,
    "days": [
        {
            "day_index": index,
            "theme": f"第{index}天",
            "activities": [{"period": "morning", "title": f"第{index}天活动"}],
        }
        for index in (1, 2)
    ],
    "sources": [{"source_type": "user_message", "source_id": "m1", "title": "用户自述"}],
}


@pytest.fixture()
def docs_client(tmp_path, monkeypatch):
    engine = create_engine(
        "sqlite+pysqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(bind=engine)
    SessionLocal = sessionmaker(bind=engine, autoflush=False, autocommit=False)

    monkeypatch.setenv("DOCUMENT_EXPORT_ENABLED", "true")
    monkeypatch.setenv("DOC_STORAGE_ROOT", str(tmp_path / "private"))
    get_settings.cache_clear()

    async def fake_generate_json(system_prompt: str, user_prompt: str, temperature: float = 0.0):
        return dict(DRAFT)

    monkeypatch.setattr("app.services.deepseek_client.generate_json", fake_generate_json, raising=False)

    from app.main import create_app

    app = create_app(init_database=False)

    def _override_get_db():
        db = SessionLocal()
        try:
            yield db
        finally:
            db.close()

    app.dependency_overrides[get_db] = _override_get_db
    with TestClient(app) as client:
        yield {"client": client, "session_factory": SessionLocal}
    app.dependency_overrides.clear()
    get_settings.cache_clear()


def _register_and_login(client, username: str) -> None:
    payload = {
        "username": username,
        "email": f"{username}@example.com",
        "password": "Docs!2026",
    }
    response = client.post(f"{API}/auth/register", json=payload)
    assert response.status_code in (200, 201), response.text
    client.put(
        f"{API}/preferences/me",
        json={
            "attraction_preferences": ["nature"],
            "food_preferences": ["local"],
            "budget": "medium",
            "travel_pace": "moderate",
        },
    )


def _create_conversation(client) -> int:
    response = client.post(f"{API}/conversations", json={"title": "文档测试", "city_names": ["杭州"]})
    assert response.status_code in (200, 201), response.text
    body = response.json()
    return int(body.get("id") or body["conversation"]["id"])


def _generate_document(docs_client, user_id: int, conversation_id: int) -> str:
    db = docs_client["session_factory"]()
    try:
        request = GenerationRequest(
            user_id=user_id,
            conversation_id=conversation_id,
            request_text="把杭州两日游生成 Word",
            doc_format="docx",
            idempotency_key="api-test-key",
        )
        outcome = asyncio.run(generation_service.generate_document_async(db, request))
        assert outcome.status == "ready", outcome.error_code
        return outcome.artifact.id
    finally:
        db.close()


def _current_user_id(docs_client) -> int:
    db = docs_client["session_factory"]()
    try:
        user = db.query(User).order_by(User.id.desc()).first()
        return int(user.id)
    finally:
        db.close()


def test_requires_auth(docs_client):
    client = docs_client["client"]
    assert client.get(f"{API}/documents").status_code == 401
    assert client.get(f"{API}/documents/abc").status_code == 401
    assert client.delete(f"{API}/documents/abc").status_code == 401


def test_list_and_download_real_file(docs_client):
    client = docs_client["client"]
    _register_and_login(client, "docs_owner")
    conversation_id = _create_conversation(client)
    artifact_id = _generate_document(docs_client, _current_user_id(docs_client), conversation_id)

    listed = client.get(f"{API}/documents", params={"conversation_id": conversation_id})
    assert listed.status_code == 200
    items = listed.json()
    assert len(items) == 1
    assert items[0]["id"] == artifact_id
    assert items[0]["format"] == "docx"
    # 绝不泄漏物理路径
    assert "storage_key" not in items[0]
    assert "path" not in items[0]

    download = client.get(f"{API}/documents/{artifact_id}/download")
    assert download.status_code == 200
    assert download.headers["content-type"].startswith(
        "application/vnd.openxmlformats-officedocument.wordprocessingml"
    )
    assert "attachment" in download.headers["content-disposition"]
    assert "no-store" in download.headers["cache-control"]
    assert download.content[:2] == b"PK"  # ZIP(OOXML)魔数


def test_other_user_gets_404(docs_client):
    client = docs_client["client"]
    _register_and_login(client, "docs_owner2")
    conversation_id = _create_conversation(client)
    artifact_id = _generate_document(docs_client, _current_user_id(docs_client), conversation_id)

    client.post(f"{API}/auth/logout")
    _register_and_login(client, "docs_intruder")

    assert client.get(f"{API}/documents/{artifact_id}").status_code == 404
    assert client.get(f"{API}/documents/{artifact_id}/download").status_code == 404
    assert client.delete(f"{API}/documents/{artifact_id}").status_code == 404
    # 列表里也看不到别人的文档
    assert client.get(f"{API}/documents").json() == []


def test_delete_then_gone(docs_client):
    client = docs_client["client"]
    _register_and_login(client, "docs_deleter")
    conversation_id = _create_conversation(client)
    artifact_id = _generate_document(docs_client, _current_user_id(docs_client), conversation_id)

    assert client.delete(f"{API}/documents/{artifact_id}").status_code == 200
    assert client.get(f"{API}/documents/{artifact_id}").status_code == 404
    assert client.get(f"{API}/documents/{artifact_id}/download").status_code == 404


def test_job_endpoint_owner_only(docs_client):
    client = docs_client["client"]
    _register_and_login(client, "docs_jobs")
    conversation_id = _create_conversation(client)
    _generate_document(docs_client, _current_user_id(docs_client), conversation_id)

    db = docs_client["session_factory"]()
    try:
        from app.models.document_generation_job import DocumentGenerationJob

        job = db.query(DocumentGenerationJob).order_by(DocumentGenerationJob.created_at.desc()).first()
        job_id = job.id
    finally:
        db.close()

    ok = client.get(f"{API}/documents/jobs/{job_id}")
    assert ok.status_code == 200
    assert ok.json()["status"] == "succeeded"

    client.post(f"{API}/auth/logout")
    _register_and_login(client, "docs_jobs_other")
    assert client.get(f"{API}/documents/jobs/{job_id}").status_code == 404
