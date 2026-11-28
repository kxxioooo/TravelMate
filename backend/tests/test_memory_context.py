"""ContextBundle 装配与预算裁剪(任务书 §6.1 / §9.1)。

覆盖:未授权时不注入历史与画像;序列化是结构化 JSON;
预算裁剪优先砍低相关证据、城市标签最后动、当前问题永不被裁掉。
"""

from datetime import datetime, timezone

import pytest

from app.models.conversation import Conversation
from app.models.conversation_city import ConversationCity
from app.models.user import User
from app.services.memory import context as context_service
from app.services.memory import repository


@pytest.fixture
def db_session(override_test_db):
    session = next(override_test_db())
    try:
        yield session
    finally:
        session.close()


@pytest.fixture
def seeded(db_session):
    user = User(username="ctx", email="ctx@example.com", password_hash="h")
    db_session.add(user)
    db_session.commit()

    conv = Conversation(user_id=user.id, title="会话")
    db_session.add(conv)
    db_session.commit()
    db_session.add(ConversationCity(conversation_id=conv.id, city_name="成都", adcode="510100"))
    db_session.commit()

    return {"user": user, "conv": conv}


def test_bundle_has_all_expected_keys(db_session, seeded):
    bundle = context_service.build_context_bundle(
        db_session, seeded["user"].id, seeded["conv"], "帮我安排成都三日游"
    )
    payload = bundle.to_payload()
    assert set(payload) == {
        "conversation_city_tags",
        "related_history",
        "user_profile",
        "knowledge_evidence",
        "locale",
    }
    # 城市标签来自会话本身
    assert payload["conversation_city_tags"][0]["city_name"] == "成都"
    # 本轮 RAG 还没接入,知识证据必须是空数组(不是 None)
    assert payload["knowledge_evidence"] == []


def test_bundle_respects_consent(db_session, seeded):
    bundle = context_service.build_context_bundle(
        db_session, seeded["user"].id, seeded["conv"], "帮我安排成都三日游"
    )
    assert bundle.to_payload()["user_profile"] is None
    assert bundle.related_history == ()

    row = repository.get_settings_row(db_session, seeded["user"].id)
    row.profile_learning_enabled = True
    row.revision += 1
    db_session.commit()

    bundle2 = context_service.build_context_bundle(
        db_session, seeded["user"].id, seeded["conv"], "帮我安排成都三日游"
    )
    # 没有任何偏好/记忆时仍然可以是 None,但不能抛错
    assert bundle2.memory_revision >= 1


def test_serialize_is_valid_json(db_session, seeded):
    bundle = context_service.build_context_bundle(
        db_session, seeded["user"].id, seeded["conv"], "成都三日游"
    )
    text = context_service.serialize_context(bundle)
    import json

    parsed = json.loads(text)
    assert isinstance(parsed, dict)
    assert "conversation_city_tags" in parsed


def test_budget_trimming_prefers_dropping_evidence():
    bundle = context_service.ContextBundle(
        city_tags=({"city_name": "成都", "adcode": "510100"},),
        related_history=tuple(
            {"message_id": index, "excerpt": "x" * 300, "score": 0.5} for index in range(10)
        ),
        profile={"summary": "y" * 600, "attraction.interests": ["自然风景"]},
    )
    trimmed = context_service.fit_context_budget(bundle, "帮我安排成都三日游", limit=800)

    assert len(context_service.serialize_context(trimmed)) <= 900
    assert len(trimmed.related_history) < len(bundle.related_history)
    # 城市标签最后才动
    assert len(trimmed.city_tags) == 1


def test_zero_limit_drops_dynamic_parts_but_keeps_tags():
    bundle = context_service.ContextBundle(
        city_tags=({"city_name": "成都", "adcode": "510100"},),
        related_history=({"message_id": 1, "excerpt": "x", "score": 0.9},),
        profile={"summary": "hi"},
        knowledge=({"id": "k1"},),
    )
    trimmed = context_service.fit_context_budget(bundle, "问题", limit=0)
    assert trimmed.related_history == ()
    assert trimmed.profile is None
    assert trimmed.knowledge == ()
    assert trimmed.city_tags == bundle.city_tags
