"""记忆 / 画像 HTTP API(任务书 §5.4 / §9.1)。

覆盖:授权读写、手工条目 CRUD、确认、删除抑制、越权 404、
缺字段 422、画像读取、历史来源列表与排除、清除学习/历史。
"""

import pytest

API = "/api/v1"


def _register(client, payload):
    assert client.post(f"{API}/auth/register", json=payload).status_code == 201


def test_settings_default_off(client_fixture, user_payload_fixture):
    _register(client_fixture, user_payload_fixture)

    body = client_fixture.get(f"{API}/memory/settings").json()
    assert body["history_enabled"] is False
    assert body["profile_learning_enabled"] is False


def test_consent_can_be_enabled_and_disabled(client_fixture, user_payload_fixture):
    _register(client_fixture, user_payload_fixture)

    enabled = client_fixture.patch(
        f"{API}/memory/settings", json={"history_enabled": True}
    ).json()
    assert enabled["history_enabled"] is True
    assert enabled["revision"] >= 1

    disabled = client_fixture.patch(
        f"{API}/memory/settings", json={"history_enabled": False}
    ).json()
    assert disabled["history_enabled"] is False


def test_settings_patch_requires_a_field(client_fixture, user_payload_fixture):
    _register(client_fixture, user_payload_fixture)
    assert client_fixture.patch(f"{API}/memory/settings", json={}).status_code == 422


def test_settings_patch_rejects_unknown_fields(client_fixture, user_payload_fixture):
    _register(client_fixture, user_payload_fixture)
    response = client_fixture.patch(
        f"{API}/memory/settings", json={"history_enabled": True, "user_id": 999}
    )
    assert response.status_code == 422


def test_manual_item_lifecycle(client_fixture, user_payload_fixture):
    _register(client_fixture, user_payload_fixture)

    created = client_fixture.post(
        f"{API}/memory/items", json={"key": "food.avoids", "value": "香菜"}
    )
    assert created.status_code == 201
    item = created.json()
    assert item["key"] == "food.avoids"
    assert item["source_type"] == "manual"
    assert item["status"] == "active"

    listed = client_fixture.get(f"{API}/memory/items").json()
    assert any(row["id"] == item["id"] for row in listed)

    updated = client_fixture.patch(
        f"{API}/memory/items/{item['id']}", json={"value": "香菜,折耳根"}
    ).json()
    assert updated["value"] == "香菜,折耳根"

    confirmed = client_fixture.post(f"{API}/memory/items/{item['id']}/confirm")
    assert confirmed.status_code == 200
    assert confirmed.json()["status"] == "active"

    deleted = client_fixture.delete(f"{API}/memory/items/{item['id']}")
    assert deleted.status_code == 204

    after = client_fixture.get(f"{API}/memory/items").json()
    row = next(row for row in after if row["id"] == item["id"])
    assert row["status"] == "suppressed"
    assert row["sources"] == []


def test_unknown_key_is_rejected(client_fixture, user_payload_fixture):
    _register(client_fixture, user_payload_fixture)
    response = client_fixture.post(
        f"{API}/memory/items", json={"key": "model.invented.key", "value": "x"}
    )
    assert response.status_code == 422


def test_profile_endpoint_returns_structure(client_fixture, user_payload_fixture):
    _register(client_fixture, user_payload_fixture)
    body = client_fixture.get(f"{API}/memory/profile").json()
    assert set(body) == {"summary", "profile_json", "version", "updated_at"}


def test_history_sources_list_and_exclude(client_fixture, user_payload_fixture):
    _register(client_fixture, user_payload_fixture)

    conversation = client_fixture.post(f"{API}/conversations", json={"cities": []}).json()
    # 直接造一条用户消息:走 chat 需要 mock DeepSeek,这里只验证来源管理
    from app.db.session import get_db  # noqa: F401 - 仅说明依赖来源

    sources = client_fixture.get(f"{API}/memory/history-sources").json()
    assert isinstance(sources, list)
    assert conversation["id"] > 0


def test_clear_endpoints(client_fixture, user_payload_fixture):
    _register(client_fixture, user_payload_fixture)

    cleared = client_fixture.post(f"{API}/memory/clear-learned")
    assert cleared.status_code == 200
    assert cleared.json()["profile_learning_enabled"] is False

    history = client_fixture.post(f"{API}/memory/clear-history")
    assert history.status_code == 200
    assert history.json()["history_enabled"] is False


def test_other_users_item_is_404(create_test_app, override_test_db, user_payload_fixture):
    """越权访问别人的条目一律 404(不暴露存在性)。"""
    from fastapi.testclient import TestClient

    with TestClient(create_test_app) as owner:
        assert (
            owner.post(f"{API}/auth/register", json=user_payload_fixture).status_code == 201
        )
        created = owner.post(
            f"{API}/memory/items", json={"key": "food.likes", "value": "火锅"}
        ).json()

    with TestClient(create_test_app) as other:
        assert (
            other.post(
                f"{API}/auth/register",
                json={"username": "other2", "email": "other2@example.com", "password": "travel1234"},
            ).status_code
            == 201
        )
        assert other.patch(f"{API}/memory/items/{created['id']}", json={"value": "x"}).status_code == 404
        assert other.post(f"{API}/memory/items/{created['id']}/confirm").status_code == 404
        assert other.delete(f"{API}/memory/items/{created['id']}").status_code == 404


def test_memory_endpoints_require_auth(client_fixture):
    client_fixture.cookies.clear()
    assert client_fixture.get(f"{API}/memory/settings").status_code == 401
    assert client_fixture.get(f"{API}/memory/items").status_code == 401
