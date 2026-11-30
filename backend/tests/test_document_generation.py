"""文档生成的离线端到端测试(任务书 v0.3.5 §4.8 / §7)。

覆盖 D01–D14 的可离线部分:**mock DeepSeek 只返回一份行程 JSON,渲染器、存储、
数据库、状态机都是真实的**。真文件必须能被 `python-docx` / `python-pptx` 重新打开。
"""

from __future__ import annotations

import asyncio
import json
import zipfile
from pathlib import Path

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import StaticPool

from app.core.config import get_settings
from app.db.base import Base
from app.models.conversation import Conversation
from app.models.user import User
from app.services.documents import (
    generation_service,
    repository,
    storage,
)
from app.services.documents.contracts import (
    ERROR_DISABLED,
    ERROR_MISSING_FIELDS,
    ERROR_NOT_FOUND,
    ERROR_QUOTA_EXCEEDED,
    GenerationRequest,
)


def _run(coro):
    return asyncio.run(coro)


def _draft_payload(title: str = "成都三日游", days: int = 3) -> dict:
    return {
        "title": title,
        "language": "zh-CN",
        "cities": [{"name": "成都", "city_name": "成都"}],
        "travel_days": days,
        "days": [
            {
                "day_index": index,
                "theme": f"第{index}天主题",
                "activities": [
                    {
                        "period": "morning",
                        "title": f"第{index}天上午景点",
                        "description": "离线测试用的活动描述。",
                        "transport_note": "地铁 1 号线",
                    }
                ],
            }
            for index in range(1, days + 1)
        ],
        "food_tips": ["火锅建议微辣起步"],
        "practical_tips": ["早晚温差大,带薄外套"],
        "sources": [{"source_type": "user_message", "source_id": "m1", "title": "用户自述"}],
        "unknowns": ["具体出发日期"],
    }


@pytest.fixture()
def doc_env(tmp_path, monkeypatch):
    """独立 SQLite + 独立存储目录 + 打开文档功能 + mock DeepSeek。"""
    engine = create_engine(
        "sqlite+pysqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(bind=engine)
    TestSession = sessionmaker(bind=engine, autoflush=False, autocommit=False)
    db = TestSession()

    user = User(username="doc_tester", email="doc_tester@example.com", password_hash="x")
    db.add(user)
    db.commit()
    db.refresh(user)

    conversation = Conversation(user_id=user.id, title="成都三日游")
    db.add(conversation)
    db.commit()
    db.refresh(conversation)

    monkeypatch.setenv("DOCUMENT_EXPORT_ENABLED", "true")
    monkeypatch.setenv("DOC_STORAGE_ROOT", str(tmp_path / "private_docs"))
    monkeypatch.setenv("DOC_MAX_PER_USER_PER_DAY", "20")
    get_settings.cache_clear()
    settings = get_settings()

    async def fake_generate_json(system_prompt: str, user_prompt: str, temperature: float = 0.0):
        return _draft_payload()

    monkeypatch.setattr(
        "app.services.deepseek_client.generate_json", fake_generate_json, raising=False
    )

    yield {
        "db": db,
        "user": user,
        "conversation": conversation,
        "settings": settings,
        "session_factory": TestSession,
    }
    db.close()
    get_settings.cache_clear()


def _request(env, doc_format: str = "docx", **kwargs) -> GenerationRequest:
    return GenerationRequest(
        user_id=env["user"].id,
        conversation_id=env["conversation"].id,
        request_text="把刚才的成都三日游生成文档",
        doc_format=doc_format,  # type: ignore[arg-type]
        locale="zh-CN",
        idempotency_key=kwargs.pop("idempotency_key", f"key-{doc_format}"),
        **kwargs,
    )


# --------------------------------------------------------------------------- #
# D03 / D04:真文件
# --------------------------------------------------------------------------- #
def test_generate_docx_real_file(doc_env):
    outcome = _run(generation_service.generate_document_async(doc_env["db"], _request(doc_env, "docx")))
    assert outcome.status == "ready", outcome.error_code
    artifact = outcome.artifact
    assert artifact is not None
    assert artifact.format == "docx"
    assert artifact.size_bytes > 5000
    assert artifact.download_url.startswith("/api/v1/documents/")

    document = repository.get_owned_document(doc_env["db"], doc_env["user"].id, artifact.id)
    assert document is not None
    stored_path = storage.get_storage_path(doc_env["settings"].doc_storage_root, document.storage_key)
    assert stored_path.exists()

    # 真能打开,且含三天内容
    import docx

    opened = docx.Document(str(stored_path))
    text = "\n".join(p.text for p in opened.paragraphs)
    assert "成都三日游" in text
    for index in (1, 2, 3):
        assert f"第 {index} 天" in text

    # 是合法 OOXML
    with zipfile.ZipFile(stored_path) as archive:
        assert "[Content_Types].xml" in archive.namelist()
        assert "word/document.xml" in archive.namelist()

    # 数据库只存相对 key,不含盘符/绝对路径
    assert ":" not in document.storage_key
    assert not document.storage_key.startswith("/")


def test_generate_pptx_real_file(doc_env):
    outcome = _run(generation_service.generate_document_async(doc_env["db"], _request(doc_env, "pptx")))
    assert outcome.status == "ready", outcome.error_code
    artifact = outcome.artifact
    assert artifact is not None and artifact.format == "pptx"

    document = repository.get_owned_document(doc_env["db"], doc_env["user"].id, artifact.id)
    stored_path = storage.get_storage_path(doc_env["settings"].doc_storage_root, document.storage_key)

    from pptx import Presentation

    presentation = Presentation(str(stored_path))
    assert len(presentation.slides) >= 5
    texts = []
    for slide in presentation.slides:
        for shape in slide.shapes:
            if shape.has_text_frame:
                texts.append(shape.text_frame.text)
    joined = "\n".join(texts)
    assert "成都三日游" in joined
    assert all(f"第 {index} 天" in joined for index in (1, 2, 3))


# --------------------------------------------------------------------------- #
# D11:幂等与配额
# --------------------------------------------------------------------------- #
def test_idempotent_key_reuses_document(doc_env):
    first = _run(generation_service.generate_document_async(doc_env["db"], _request(doc_env, "docx")))
    second = _run(generation_service.generate_document_async(doc_env["db"], _request(doc_env, "docx")))
    assert first.status == "ready" and second.status == "ready"
    assert first.artifact.id == second.artifact.id


def test_daily_quota_blocks(doc_env, monkeypatch):
    monkeypatch.setenv("DOC_MAX_PER_USER_PER_DAY", "1")
    get_settings.cache_clear()
    ok = _run(generation_service.generate_document_async(doc_env["db"], _request(doc_env, "docx")))
    assert ok.status == "ready"
    blocked = _run(
        generation_service.generate_document_async(
            doc_env["db"], _request(doc_env, "pptx", idempotency_key="another-key")
        )
    )
    assert blocked.status == "failed"
    assert blocked.error_code == ERROR_QUOTA_EXCEEDED


def test_disabled_returns_controlled_error(doc_env, monkeypatch):
    monkeypatch.setenv("DOCUMENT_EXPORT_ENABLED", "false")
    get_settings.cache_clear()
    outcome = _run(generation_service.generate_document_async(doc_env["db"], _request(doc_env, "docx")))
    assert outcome.status == "failed"
    assert outcome.error_code == ERROR_DISABLED


# --------------------------------------------------------------------------- #
# D05:缺字段要澄清,不生成
# --------------------------------------------------------------------------- #
def test_missing_city_or_days_needs_clarification(doc_env):
    import dataclasses

    request = dataclasses.replace(_request(doc_env, "docx"), request_text="生成一个文档")
    outcome = _run(generation_service.generate_document_async(doc_env["db"], request))
    assert outcome.status == "needs_clarification"
    assert outcome.error_code == ERROR_MISSING_FIELDS
    assert outcome.missing_fields
    # 不应产生任何 ready 文档
    assert repository.list_owned_documents(doc_env["db"], doc_env["user"].id) == []


def test_validation_rejects_inconsistent_days(doc_env, monkeypatch):
    async def bad_generate_json(system_prompt: str, user_prompt: str, temperature: float = 0.0):
        payload = _draft_payload(days=3)
        payload["days"] = payload["days"][:2]  # 天数不一致
        return payload

    monkeypatch.setattr(
        "app.services.deepseek_client.generate_json", bad_generate_json, raising=False
    )
    outcome = _run(generation_service.generate_document_async(doc_env["db"], _request(doc_env, "docx")))
    assert outcome.status == "failed"
    assert outcome.error_code


# --------------------------------------------------------------------------- #
# D07 / D08:权限与存储
# --------------------------------------------------------------------------- #

def test_list_and_expiry(doc_env):
    outcome = _run(generation_service.generate_document_async(doc_env["db"], _request(doc_env, "docx")))
    assert outcome.status == "ready"
    listed = repository.list_owned_documents(doc_env["db"], doc_env["user"].id)
    assert len(listed) == 1
    # 别人的列表是空的(owner 过滤)
    assert repository.list_owned_documents(doc_env["db"], doc_env["user"].id + 999) == []


def test_delete_removes_file(doc_env):
    outcome = _run(generation_service.generate_document_async(doc_env["db"], _request(doc_env, "docx")))
    document = repository.get_owned_document(doc_env["db"], doc_env["user"].id, outcome.artifact.id)
    path = storage.get_storage_path(doc_env["settings"].doc_storage_root, document.storage_key)
    assert path.exists()

    assert repository.delete_owned_document(doc_env["db"], doc_env["user"].id, outcome.artifact.id)
    doc_env["db"].commit()
    storage.delete_storage_object(doc_env["settings"].doc_storage_root, document.storage_key)
    assert not path.exists()
    assert repository.get_owned_document(doc_env["db"], doc_env["user"].id, outcome.artifact.id) is None

def test_sync_generate_rejects_running_event_loop():
    """F09:同步入口在已运行事件循环内必须拒绝,而不是新建 loop 绕过。"""
    import asyncio

    from app.services.documents import generation_service

    async def inside_loop():
        with pytest.raises(RuntimeError, match="generate_document_async"):
            generation_service.generate_document(None, None)

    asyncio.run(inside_loop())
