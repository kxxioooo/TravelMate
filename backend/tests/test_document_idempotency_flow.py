"""文档幂等键流程测试(任务书 §2.6)。

核心语义:同一条用户消息(相同 request_message_id)重复 Tool Calling 复用同一 job;
不同消息即使文字相同也必须产生不同键。缺 message_id 时受控失败,不写 job。
"""

from __future__ import annotations

import pytest

from app.services import agent_tools
from app.services.documents.contracts import DocumentError


def _context(**overrides):
    base = {
        "user_id": 1,
        "conversation_id": 100,
        "request_message_id": 42,
        "db": object(),
    }
    base.update(overrides)
    return base


def test_key_stable_for_same_message():
    key1 = agent_tools._document_idempotency_key(_context(), "docx", "成都三日游")
    key2 = agent_tools._document_idempotency_key(_context(), "docx", "成都三日游")
    assert key1 == key2


def test_key_changes_with_message_id():
    key1 = agent_tools._document_idempotency_key(_context(request_message_id=42), "docx", "成都三日游")
    key2 = agent_tools._document_idempotency_key(_context(request_message_id=43), "docx", "成都三日游")
    assert key1 != key2


def test_key_changes_with_format():
    key_docx = agent_tools._document_idempotency_key(_context(), "docx", "成都三日游")
    key_pptx = agent_tools._document_idempotency_key(_context(), "pptx", "成都三日游")
    assert key_docx != key_pptx


def test_key_raises_without_message_id():
    with pytest.raises(DocumentError):
        agent_tools._document_idempotency_key(_context(request_message_id=None), "docx", "成都三日游")


def test_tool_returns_controlled_failure_without_message_id():
    """缺 message_id 时工具返回 ok=False,而不是抛异常中断工具循环。"""
    import asyncio

    async def run():
        result = await agent_tools._create_document_tool(
            _context(request_message_id=None), "docx", "成都三日游"
        )
        return result

    result = asyncio.run(run())
    assert result.get("ok") is False
