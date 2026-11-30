"""用户级助手开关的接口与执行点测试(任务书 v0.3.5 §6.9)。

覆盖:
- 默认值:新用户 web=false / debate=true;
- PATCH 只改白名单字段,请求体带 `user_id` 会被拒(422);
- 服务端能力不足时 `web_available=false`,`web_effective` 必须为 false;
- 管理员关掉总开关时用户无法越权开启;
- 有效快照与"用户关闭"原因码。
"""

from __future__ import annotations

import pytest

from app.core.config import get_settings
from app.services import assistant_settings_service as svc

API = "/api/v1"
USER = {
    "username": "settings_tester",
    "email": "settings_tester@example.com",
    "password": "Settings!2026",
}


def _register(client) -> None:
    response = client.post(f"{API}/auth/register", json=USER)
    assert response.status_code in (200, 201), response.text


# --------------------------------------------------------------------------- #
# 接口
# --------------------------------------------------------------------------- #
def test_defaults_are_web_off_debate_on(client_fixture):
    _register(client_fixture)
    response = client_fixture.get(f"{API}/assistant/settings")
    assert response.status_code == 200
    body = response.json()
    assert body["web_search_enabled"] is False
    assert body["multi_agent_debate_enabled"] is True
    assert body["revision"] == 0
    # 服务端能力与用户选择分开给
    assert "web_available" in body and "debate_available" in body
    assert "web_effective" in body and "debate_effective" in body


def test_patch_web_search_persists(client_fixture):
    _register(client_fixture)
    response = client_fixture.patch(f"{API}/assistant/settings", json={"web_search_enabled": True})
    assert response.status_code == 200
    body = response.json()
    assert body["web_search_enabled"] is True
    assert body["revision"] >= 1

    again = client_fixture.get(f"{API}/assistant/settings").json()
    assert again["web_search_enabled"] is True


def test_patch_debate_off(client_fixture):
    _register(client_fixture)
    response = client_fixture.patch(
        f"{API}/assistant/settings", json={"multi_agent_debate_enabled": False}
    )
    assert response.status_code == 200
    assert response.json()["multi_agent_debate_enabled"] is False
    assert response.json()["debate_effective"] is False


def test_patch_rejects_user_id(client_fixture):
    """绝不接受前端传 user_id。"""
    _register(client_fixture)
    response = client_fixture.patch(
        f"{API}/assistant/settings", json={"web_search_enabled": True, "user_id": 999}
    )
    assert response.status_code == 422


def test_patch_requires_at_least_one_field(client_fixture):
    _register(client_fixture)
    response = client_fixture.patch(f"{API}/assistant/settings", json={})
    assert response.status_code == 422


def test_settings_require_auth(client_fixture):
    assert client_fixture.get(f"{API}/assistant/settings").status_code == 401
    assert (
        client_fixture.patch(f"{API}/assistant/settings", json={"web_search_enabled": True}).status_code
        == 401
    )


def test_other_user_does_not_share_state(client_fixture):
    """两个用户各自独立:不允许读到别人的开关。"""
    _register(client_fixture)
    client_fixture.patch(f"{API}/assistant/settings", json={"web_search_enabled": True})

    client_fixture.post(f"{API}/auth/logout")
    other = {
        "username": "settings_other",
        "email": "settings_other@example.com",
        "password": "Settings!2026",
    }
    assert client_fixture.post(f"{API}/auth/register", json=other).status_code in (200, 201)
    body = client_fixture.get(f"{API}/assistant/settings").json()
    assert body["web_search_enabled"] is False


# --------------------------------------------------------------------------- #
# 服务层:能力合成
# --------------------------------------------------------------------------- #
def test_capabilities_without_tavily(monkeypatch):
    monkeypatch.setenv("RAG_ENABLED", "true")
    monkeypatch.setenv("RAG_WEB_ENABLED", "true")
    monkeypatch.setenv("TAVILY_API_KEY", "")
    get_settings.cache_clear()
    capabilities = svc.get_provider_capabilities()
    assert capabilities["web_available"] is False
    assert capabilities["web_reason"] == svc.REASON_PROVIDER_UNCONFIGURED


def test_capabilities_with_tavily(monkeypatch):
    monkeypatch.setenv("RAG_ENABLED", "true")
    monkeypatch.setenv("RAG_WEB_ENABLED", "true")
    monkeypatch.setenv("TAVILY_API_KEY", "tvly-test-key")
    get_settings.cache_clear()
    capabilities = svc.get_provider_capabilities()
    assert capabilities["web_available"] is True
    assert capabilities["web_reason"] is None
    # 绝不返回 Key 本身
    assert "tvly-test-key" not in str(capabilities)


def test_admin_disabled_blocks_debate(monkeypatch):
    monkeypatch.setenv("MULTI_AGENT_DEBATE_ENABLED", "false")
    get_settings.cache_clear()
    capabilities = svc.get_provider_capabilities()
    assert capabilities["debate_available"] is False
    assert capabilities["debate_reason"] == svc.REASON_DISABLED_BY_ADMIN


def test_effective_is_and_of_user_and_server(db_session_for_settings, monkeypatch):
    """用户开启但服务端能力不足 → effective 必须为 False,且给出原因。"""
    monkeypatch.setenv("RAG_ENABLED", "true")
    monkeypatch.setenv("RAG_WEB_ENABLED", "true")
    monkeypatch.setenv("TAVILY_API_KEY", "")
    get_settings.cache_clear()

    user_id = db_session_for_settings.user_id
    svc.update_user_settings(db_session_for_settings.db, user_id, {"web_search_enabled": True})
    snapshot = svc.resolve_effective_features(db_session_for_settings.db, user_id)
    assert snapshot.web_search_enabled is True
    assert snapshot.web_effective is False
    assert snapshot.web_reason == svc.REASON_PROVIDER_UNCONFIGURED


def test_user_off_reason(db_session_for_settings, monkeypatch):
    monkeypatch.setenv("RAG_ENABLED", "true")
    monkeypatch.setenv("RAG_WEB_ENABLED", "true")
    monkeypatch.setenv("TAVILY_API_KEY", "tvly-test-key")
    get_settings.cache_clear()

    user_id = db_session_for_settings.user_id
    svc.update_user_settings(db_session_for_settings.db, user_id, {"web_search_enabled": False})
    snapshot = svc.resolve_effective_features(db_session_for_settings.db, user_id)
    assert snapshot.web_effective is False
    assert snapshot.web_reason == svc.REASON_USER_OFF


def test_stale_revision_conflict(db_session_for_settings):
    user_id = db_session_for_settings.user_id
    row = svc.update_user_settings(db_session_for_settings.db, user_id, {"web_search_enabled": True})
    assert row.revision == 1
    with pytest.raises(Exception) as err:
        svc.update_user_settings(
            db_session_for_settings.db, user_id, {"web_search_enabled": False, "revision": 0}
        )
    assert "CONFLICT" in str(getattr(err.value, "code", "")) or "冲突" in str(err.value)


@pytest.fixture()
def db_session_for_settings():
    """独立的 SQLite 会话(直接建表),避免依赖 conftest 的依赖注入夹具。"""
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker
    from sqlalchemy.pool import StaticPool

    from app.db.base import Base
    from app.models.user import User

    engine = create_engine(
        "sqlite+pysqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(bind=engine)
    SessionLocal = sessionmaker(bind=engine, autoflush=False, autocommit=False)
    db = SessionLocal()
    user = User(username="settings_unit", email="settings_unit@example.com", password_hash="x")
    db.add(user)
    db.commit()
    db.refresh(user)
    yield type("Env", (), {"db": db, "user_id": user.id, "session_factory": SessionLocal})()
    db.close()
