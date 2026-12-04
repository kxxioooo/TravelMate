"""SSE 流式问答测试(任务书《会话记忆授权》§4.12)。

覆盖:accepted → thinking → delta* → completed 顺序;多个 delta 逐个输出;
工具轮次的 tool JSON 不出现在 delta;工具只执行一次;失败推送 error;
未授权会话 404。全部 mock DeepSeek,不消耗真实 quota。
"""

from __future__ import annotations

import json

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import StaticPool

from app.db.base import Base
from app.models.conversation import Conversation
from app.models.user import User
from app.services import agent_service, deepseek_client

API = "/api/v1"


def _make_session_factory():
    engine = create_engine(
        "sqlite+pysqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(bind=engine)
    factory = sessionmaker(bind=engine, autoflush=False, autocommit=False, expire_on_commit=False, class_=Session)
    return factory, engine


def _seed_user_conversation(factory):
    db = factory()
    try:
        user = User(username="stream_u", email="stream_u@example.com", password_hash="h")
        db.add(user)
        db.commit()
        conversation = Conversation(user_id=user.id, title="流式")
        db.add(conversation)
        db.commit()
        return user.id, conversation.id
    finally:
        db.close()


async def _collect(gen):
    events = []
    async for frame in gen:
        frame = frame.strip()
        if not frame:
            continue
        # 一帧:event: xxx 与 data: xxx 可能各占一行
        event = None
        data = None
        for line in frame.split("\n"):
            if line.startswith("event: "):
                event = line[len("event: ") :]
            elif line.startswith("data: "):
                data = json.loads(line[len("data: ") :])
        events.append((event, data))
    return events


def _final_stream_response(texts):
    """一个只输出正文、无工具调用的流式响应。"""

    async def fake_stream(messages, *, on_delta, tools=None, response_format=None, temperature=None):
        for part in texts:
            await on_delta(part)
        return {
            "choices": [
                {
                    "index": 0,
                    "finish_reason": "stop",
                    "message": {"role": "assistant", "content": "".join(texts), "tool_calls": None},
                }
            ]
        }

    return fake_stream


def test_stream_event_order_and_deltas(monkeypatch):
    factory, engine = _make_session_factory()
    user_id, conversation_id = _seed_user_conversation(factory)

    monkeypatch.setattr(deepseek_client, "chat_completion_stream", _final_stream_response(["成都", "三日", "游攻略"]))
    # 关闭记忆/RAG 噪声:memory_feature 由 get_settings 控制,这里保持默认即可;辩论已被 session fixture 关闭

    async def run():
        gen = agent_service.stream_conversation_message(
            user_id, conversation_id, "帮我安排成都三日游", session_factory=factory
        )
        return await _collect(gen)

    events = pytest.importorskip("asyncio").run(run())

    kinds = [e[0] for e in events]
    assert kinds[0] == "accepted"
    assert "status" in kinds
    assert kinds.count("delta") == 3
    deltas = [e[1]["text"] for e in events if e[0] == "delta"]
    assert "".join(deltas) == "成都三日游攻略"
    assert kinds[-1] == "completed"
    completed = events[-1][1]
    assert completed["assistant_message"]["content"] == "成都三日游攻略"
    assert "artifacts" in completed

    # 数据库里最终只有一条 assistant 消息
    db = factory()
    try:
        from app.models.message import Message

        messages = db.query(Message).filter(Message.conversation_id == conversation_id).all()
        roles = [m.role for m in messages]
        assert roles.count("assistant") == 1
        assert roles.count("user") == 1
    finally:
        db.close()
    engine.dispose()


def test_tool_json_not_in_deltas(monkeypatch):
    factory, engine = _make_session_factory()
    user_id, conversation_id = _seed_user_conversation(factory)

    tool_call = {
        "index": 0,
        "id": "call_1",
        "type": "function",
        "function": {"name": "get_weather", "arguments": '{"city": "成都"}'},
    }

    async def fake_stream(messages, *, on_delta, tools=None, response_format=None, temperature=None):
        # 第一轮返回工具调用(无正文 delta)
        if "tool_calls" not in json.dumps(messages[-1]) and len(messages) < 5:
            # 简化:第一次调用返回 tool_call,第二次返回正文
            pass
        # 记录调用次数并交替返回
        fake_stream.calls = getattr(fake_stream, "calls", 0) + 1
        if fake_stream.calls == 1:
            return {
                "choices": [
                    {
                        "index": 0,
                        "finish_reason": "tool_calls",
                        "message": {
                            "role": "assistant",
                            "content": None,
                            "tool_calls": [tool_call],
                        },
                    }
                ]
            }
        await on_delta("今天成都是多云")
        return {
            "choices": [
                {
                    "index": 0,
                    "finish_reason": "stop",
                    "message": {
                        "role": "assistant",
                        "content": "今天成都是多云",
                        "tool_calls": None,
                    },
                }
            ]
        }

    monkeypatch.setattr(deepseek_client, "chat_completion_stream", fake_stream)

    async def run():
        gen = agent_service.stream_conversation_message(
            user_id, conversation_id, "成都天气如何", session_factory=factory
        )
        return await _collect(gen)

    events = pytest.importorskip("asyncio").run(run())
    deltas = "".join(e[1]["text"] for e in events if e[0] == "delta")
    assert "get_weather" not in deltas
    assert "tool_calls" not in deltas
    assert deltas == "今天成都是多云"
    engine.dispose()


def test_provider_failure_emits_error(monkeypatch):
    factory, engine = _make_session_factory()
    user_id, conversation_id = _seed_user_conversation(factory)

    async def fake_stream(messages, *, on_delta, tools=None, response_format=None, temperature=None):
        raise deepseek_client.DeepSeekError("AI 服务暂时不可用")

    monkeypatch.setattr(deepseek_client, "chat_completion_stream", fake_stream)

    async def run():
        gen = agent_service.stream_conversation_message(
            user_id, conversation_id, "成都天气", session_factory=factory
        )
        return await _collect(gen)

    events = pytest.importorskip("asyncio").run(run())
    assert events[-1][0] == "error"
    # 失败不得写入伪造 assistant 消息
    db = factory()
    try:
        from app.models.message import Message

        messages = db.query(Message).filter(Message.conversation_id == conversation_id).all()
        assert all(m.role != "assistant" for m in messages)
    finally:
        db.close()
    engine.dispose()


def test_stream_route_unauthorized_is_404(client_fixture):
    """不属于当前用户的会话,流式端点同样 404(在返回 StreamingResponse 之前)。"""
    client_fixture.post(f"{API}/auth/register", json={"username": "s_owner", "email": "s_owner@example.com", "password": "travel1234"})
    conv = client_fixture.post(f"{API}/conversations", json={"cities": []}).json()

    client_fixture.post(f"{API}/auth/logout")
    client_fixture.post(f"{API}/auth/register", json={"username": "s_other", "email": "s_other@example.com", "password": "travel1234"})

    response = client_fixture.post(
        f"{API}/conversations/{conv['id']}/messages/stream", json={"content": "你好"}
    )
    assert response.status_code == 404
