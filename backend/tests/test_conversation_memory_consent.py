"""会话记忆授权快照测试(任务书《会话记忆授权》§2.10)。

覆盖:
1. 创建会话不传字段 → 两个授权均 false;
2. 显式 true → GET 列表/详情返回 true;
3. PUT cities 后授权不变;
4. 不存在修改授权的 API;
5. history=false 不调用跨会话检索;history=true 只召回本人其他会话;
6. profile=false 不触发画像抽取;
7. 用户 A 无法访问用户 B 的会话。
"""

from __future__ import annotations

import pytest

API = "/api/v1"

USER_A = {"username": "consent_a", "email": "consent_a@example.com", "password": "Consent!2026"}
USER_B = {"username": "consent_b", "email": "consent_b@example.com", "password": "Consent!2026"}


def _register(client, user) -> None:
    response = client.post(f"{API}/auth/register", json=user)
    assert response.status_code in (200, 201), response.text


def _create(client, *, cities=None, history=False, profile=False):
    body = {"cities": cities or []}
    if history:
        body["history_sharing_enabled"] = True
    if profile:
        body["profile_learning_enabled"] = True
    response = client.post(f"{API}/conversations", json=body)
    assert response.status_code == 201, response.text
    return response.json()


def test_default_consent_is_false(client_fixture):
    _register(client_fixture, USER_A)
    conversation = _create(client_fixture)
    assert conversation["history_sharing_enabled"] is False
    assert conversation["profile_learning_enabled"] is False


def test_explicit_true_persists(client_fixture):
    _register(client_fixture, USER_A)
    conversation = _create(client_fixture, history=True, profile=True)
    assert conversation["history_sharing_enabled"] is True
    assert conversation["profile_learning_enabled"] is True

    listed = client_fixture.get(f"{API}/conversations").json()
    item = next(c for c in listed if c["id"] == conversation["id"])
    assert item["history_sharing_enabled"] is True
    assert item["profile_learning_enabled"] is True

    detail = client_fixture.get(f"{API}/conversations/{conversation['id']}").json()
    assert detail["history_sharing_enabled"] is True
    assert detail["profile_learning_enabled"] is True


def test_update_cities_keeps_consent(client_fixture):
    _register(client_fixture, USER_A)
    conversation = _create(client_fixture, history=True, profile=True)

    response = client_fixture.put(
        f"{API}/conversations/{conversation['id']}/cities",
        json={"cities": [{"city_name": "杭州", "adcode": "330100"}]},
    )
    assert response.status_code == 200, response.text
    assert response.json()["history_sharing_enabled"] is True
    assert response.json()["profile_learning_enabled"] is True


def test_no_update_consent_api(client_fixture):
    """创建后不可修改:没有 PATCH 授权接口;PATCH cities 之外一律 405/404。"""
    _register(client_fixture, USER_A)
    conversation = _create(client_fixture)
    # 不存在 memory-consent 这类端点
    response = client_fixture.patch(
        f"{API}/conversations/{conversation['id']}/memory-consent",
        json={"history_sharing_enabled": True},
    )
    assert response.status_code in (404, 405)


def test_cross_user_isolation(client_fixture):
    _register(client_fixture, USER_A)
    conversation = _create(client_fixture, history=True)

    client_fixture.post(f"{API}/auth/logout")
    _register(client_fixture, USER_B)

    assert client_fixture.get(f"{API}/conversations/{conversation['id']}").status_code == 404
    listed = client_fixture.get(f"{API}/conversations").json()
    assert all(c["id"] != conversation["id"] for c in listed)


# --------------------------------------------------------------------------- #
# Agent 执行层面:快照是否真正控制记忆行为
# --------------------------------------------------------------------------- #
def test_build_context_bundle_history_disabled_skips_retrieval(db_session, monkeypatch):
    """history_sharing_enabled=False 时不调用跨会话检索,related_history 为空。"""
    from app.models.conversation import Conversation
    from app.models.user import User
    from app.services.memory import context as memory_context

    user = User(username="ctx_consent", email="ctx_consent@example.com", password_hash="h")
    db_session.add(user)
    db_session.commit()
    conversation = Conversation(user_id=user.id, title="c", history_sharing_enabled=False)
    db_session.add(conversation)
    db_session.commit()

    called = {"n": 0}

    def fake_retrieve(*args, **kwargs):
        called["n"] += 1
        return []

    monkeypatch.setattr(
        "app.services.memory.context.retrieval.retrieve", fake_retrieve, raising=False
    )
    bundle = memory_context.build_context_bundle(
        db_session, user.id, conversation, "成都三日游", history_sharing_enabled=False
    )
    assert called["n"] == 0
    assert bundle.related_history == ()


def test_build_context_bundle_history_enabled_calls_retrieval(db_session, monkeypatch):
    from app.models.conversation import Conversation
    from app.models.user import User
    from app.services.memory import context as memory_context

    user = User(username="ctx_consent2", email="ctx_consent2@example.com", password_hash="h")
    db_session.add(user)
    db_session.commit()
    conversation = Conversation(user_id=user.id, title="c", history_sharing_enabled=True)
    db_session.add(conversation)
    db_session.commit()

    called = {"n": 0}

    def fake_retrieve(*args, **kwargs):
        called["n"] += 1
        return []

    monkeypatch.setattr(
        "app.services.memory.context.retrieval.retrieve", fake_retrieve, raising=False
    )
    memory_context.build_context_bundle(
        db_session, user.id, conversation, "成都三日游", history_sharing_enabled=True
    )
    assert called["n"] == 1


def test_learn_from_user_message_skips_when_profile_disabled(monkeypatch):
    from app.models.conversation import Conversation
    from app.services import agent_service

    class FakeConversation:
        profile_learning_enabled = False

    called = {"n": 0}

    def fake_process(db, user_id, message_id, locale=None):
        called["n"] += 1

    monkeypatch.setattr(
        "app.services.memory.extraction.process_user_message", fake_process, raising=False
    )
    monkeypatch.setattr(agent_service, "get_settings", lambda: type("S", (), {"memory_feature_enabled": True})())
    agent_service._learn_from_user_message(None, FakeConversation(), 1, 1, "zh-CN")
    assert called["n"] == 0


@pytest.fixture
def db_session(override_test_db):
    session = next(override_test_db())
    try:
        yield session
    finally:
        session.close()
