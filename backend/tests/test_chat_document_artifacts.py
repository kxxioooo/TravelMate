"""聊天 → Word/PPTX 附件端到端测试(任务书 §5.1)。

外部 DeepSeek 全 mock,但 `word_renderer.render_word()` / `verify_docx()` /
私有存储 / generated_documents 表 / 附件绑定都是**真实**的。真文件必须可被
`python-docx` 重新打开。
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import StaticPool

from app.core.config import get_settings
from app.db.base import Base
from app.models.conversation import Conversation
from app.models.conversation_city import ConversationCity
from app.models.user import User
from app.services import agent_service, deepseek_client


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


def _tool_call(call_id: str, name: str, arguments: dict) -> dict:
    return {
        "index": 0,
        "id": call_id,
        "type": "function",
        "function": {"name": name, "arguments": json.dumps(arguments, ensure_ascii=False)},
    }


def _tool_call_response(*tool_calls):
    return {
        "choices": [
            {
                "finish_reason": "tool_calls",
                "message": {"role": "assistant", "content": None, "tool_calls": list(tool_calls)},
            }
        ]
    }


def _text_response(text: str):
    return {"choices": [{"finish_reason": "stop", "message": {"role": "assistant", "content": text}}]}


@pytest.fixture()
def chat_doc_env(tmp_path, monkeypatch):
    engine = create_engine(
        "sqlite+pysqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(bind=engine)
    factory = sessionmaker(bind=engine, autoflush=False, autocommit=False, expire_on_commit=False, class_=Session)
    db = factory()

    user = User(username="chat_doc", email="chat_doc@example.com", password_hash="x")
    db.add(user)
    db.commit()
    db.refresh(user)

    conversation = Conversation(user_id=user.id, title="成都三日游")
    db.add(conversation)
    db.commit()
    db.refresh(conversation)
    db.add(ConversationCity(conversation_id=conversation.id, city_name="成都", adcode="510100"))
    db.commit()

    monkeypatch.setenv("DOCUMENT_EXPORT_ENABLED", "true")
    monkeypatch.setenv("DOC_STORAGE_ROOT", str(tmp_path / "private_docs"))
    monkeypatch.setenv("DOC_MAX_PER_USER_PER_DAY", "20")
    get_settings.cache_clear()

    async def fake_generate_json(system_prompt: str, user_prompt: str, temperature: float = 0.0):
        return _draft_payload()

    monkeypatch.setattr(
        "app.services.deepseek_client.generate_json", fake_generate_json, raising=False
    )

    yield {"db": db, "user": user, "conversation": conversation, "tmp": tmp_path}
    db.close()
    get_settings.cache_clear()


def test_chat_tool_generates_real_docx_and_artifact(chat_doc_env, monkeypatch):
    db = chat_doc_env["db"]
    user = chat_doc_env["user"]
    conversation = chat_doc_env["conversation"]

    responses = iter(
        [
            _tool_call_response(
                _tool_call("call_1", "create_travel_docx", {"request_description": "成都三日游"})
            ),
            _text_response("已生成 Word 文档,附件卡片在下方。"),
        ]
    )

    async def fake_chat_completion(messages, tools=None, response_format=None, temperature=None):
        return next(responses)

    monkeypatch.setattr(deepseek_client, "chat_completion", fake_chat_completion)

    result = asyncio.run(
        agent_service.handle_user_message(db, user, conversation, "把成都三日游生成 Word 文档")
    )

    # 附件必须非空且 status=ready,assistant_message_id 已绑定
    artifacts = result.get("artifacts") or []
    assert artifacts, "chat response should contain artifacts"
    artifact = artifacts[0]
    assert artifact["status"] == "ready"
    assert artifact["assistant_message_id"] == result["assistant_message"].id

    # DB 里 generated_documents 真实 ready,归属正确
    from app.services.documents import repository

    document = repository.get_owned_document(db, user.id, artifact["id"])
    assert document is not None
    assert str(document.status) == "ready"
    assert int(document.conversation_id) == int(conversation.id)

    # 真实文件:磁盘上有可被 python-docx 打开的 OOXML 文件
    from app.services.documents import storage

    path = storage.get_storage_path(get_settings().doc_storage_root, document.storage_key)
    assert path.exists() and path.stat().st_size > 0
    import docx

    doc = docx.Document(str(path))
    assert len(doc.paragraphs) > 0


def test_no_document_tool_no_fake_artifact(chat_doc_env, monkeypatch):
    db = chat_doc_env["db"]
    user = chat_doc_env["user"]
    conversation = chat_doc_env["conversation"]

    async def fake_chat_completion(messages, tools=None, response_format=None, temperature=None):
        return _text_response("成都三日游的建议:第一天去武侯祠……")

    monkeypatch.setattr(deepseek_client, "chat_completion", fake_chat_completion)

    result = asyncio.run(
        agent_service.handle_user_message(db, user, conversation, "给我成都三日游建议")
    )
    assert (result.get("artifacts") or []) == []
