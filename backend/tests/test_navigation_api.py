"""导航 API 的鉴权与错误映射测试(任务书 v0.3.5 §1 / §3.6)。

高德全部 mock,不发真实请求;重点验证:
- 未登录 401;
- 候选/路线成功时的响应形状;
- 坐标越界、公交缺 citycode → 422;
- 高德失败 → 502,且不返回假路线。
"""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from app.services import amap_client, navigation_service

API = "/api/v1"


@pytest.fixture()
def nav_client(override_test_db):
    """用 conftest 的测试库 + 真实 app(只替换 get_db)。"""
    from app.main import create_app
    from app.db.session import get_db

    app = create_app(init_database=False)
    app.dependency_overrides[get_db] = override_test_db
    with TestClient(app) as client:
        yield client
    app.dependency_overrides.clear()


def _login(client) -> None:
    payload = {
        "username": "nav_api_tester",
        "email": "nav_api_tester@example.com",
        "password": "NavApi!2026",
    }
    created = client.post(f"{API}/auth/register", json=payload)
    assert created.status_code in (200, 201), created.text


def _pois(keyword: str) -> dict:
    return {
        "pois": [
            {
                "id": "P1",
                "name": keyword,
                "location": "120.150000,30.250000",
                "citycode": "0571",
                "adcode": "330106",
            }
        ]
    }


def _walking_payload() -> dict:
    return {
        "route": {
            "paths": [
                {
                    "distance": "1200",
                    "cost": {"duration": "900"},
                    "steps": [
                        {
                            "instruction": "向东步行 1200 米",
                            "step_distance": "1200",
                            "cost": {"duration": "900"},
                            "polyline": "120.150000,30.250000;120.160000,30.260000",
                        }
                    ],
                }
            ]
        }
    }


def test_requires_auth(nav_client):
    assert nav_client.get(f"{API}/navigation/places", params={"query": "西湖", "city": "杭州"}).status_code == 401
    assert nav_client.get(f"{API}/navigation/places/P1").status_code == 401
    assert nav_client.get(f"{API}/navigation/reverse", params={"lng": 120.1, "lat": 30.2}).status_code == 401
    assert nav_client.post(f"{API}/navigation/route", json={}).status_code == 401


def test_places_returns_real_candidates(nav_client, monkeypatch):
    async def fake_search_pois(city_name, keyword=None, page=None, page_size=10):
        return _pois(keyword or "")

    monkeypatch.setattr(amap_client, "search_pois", fake_search_pois)
    _login(nav_client)

    response = nav_client.get(f"{API}/navigation/places", params={"query": "西湖", "city": "杭州"})
    assert response.status_code == 200
    body = response.json()
    assert body["query"] == "西湖"
    assert len(body["candidates"]) == 1
    assert body["candidates"][0]["name"] == "西湖"


def test_places_not_found(nav_client, monkeypatch):
    async def fake_search_pois(city_name, keyword=None, page=None, page_size=10):
        return {"pois": []}

    monkeypatch.setattr(amap_client, "search_pois", fake_search_pois)
    _login(nav_client)
    response = nav_client.get(f"{API}/navigation/places", params={"query": "不存在", "city": "杭州"})
    assert response.status_code == 404


def test_route_returns_real_distance(nav_client, monkeypatch):
    async def fake_request(path, params):
        return _walking_payload()

    monkeypatch.setattr(amap_client, "request_amap", fake_request)
    _login(nav_client)

    response = nav_client.post(
        f"{API}/navigation/route",
        json={
            "mode": "walking",
            "origin": {"name": "A", "location": {"lng": 120.15, "lat": 30.25}},
            "destination": {"name": "B", "location": {"lng": 120.16, "lat": 30.26}},
        },
    )
    assert response.status_code == 200
    body = response.json()
    assert body["options"][0]["distance_m"] == 1200
    assert body["options"][0]["duration_s"] == 900
    assert body["amap_uri"].startswith("https://uri.amap.com/navigation")


def test_route_rejects_swapped_coordinates(nav_client):
    _login(nav_client)
    response = nav_client.post(
        f"{API}/navigation/route",
        json={
            "mode": "walking",
            # 纬度在前 → 30.25 作为经度合法,但 120.15 作为纬度越界
            "origin": {"name": "A", "location": {"lng": 30.25, "lat": 120.15}},
            "destination": {"name": "B", "location": {"lng": 120.16, "lat": 30.26}},
        },
    )
    assert response.status_code == 422


def test_transit_without_citycode_is_422(nav_client):
    _login(nav_client)
    response = nav_client.post(
        f"{API}/navigation/route",
        json={
            "mode": "transit",
            "origin": {"name": "A", "location": {"lng": 120.15, "lat": 30.25}},
            "destination": {"name": "B", "location": {"lng": 120.16, "lat": 30.26}},
        },
    )
    assert response.status_code == 422


def test_amap_failure_is_502(nav_client, monkeypatch):
    async def boom(path, params):
        raise amap_client.AmapError("boom")

    monkeypatch.setattr(amap_client, "request_amap", boom)
    _login(nav_client)
    response = nav_client.post(
        f"{API}/navigation/route",
        json={
            "mode": "walking",
            "origin": {"name": "A", "location": {"lng": 120.15, "lat": 30.25}},
            "destination": {"name": "B", "location": {"lng": 120.16, "lat": 30.26}},
        },
    )
    assert response.status_code == 502
    assert response.json()["error_code"] == navigation_service.ERROR_AMAP_UNAVAILABLE


def test_empty_route_is_502_not_fake(nav_client, monkeypatch):
    async def empty(path, params):
        return {"route": {"paths": []}}

    monkeypatch.setattr(amap_client, "request_amap", empty)
    _login(nav_client)
    response = nav_client.post(
        f"{API}/navigation/route",
        json={
            "mode": "walking",
            "origin": {"name": "A", "location": {"lng": 120.15, "lat": 30.25}},
            "destination": {"name": "B", "location": {"lng": 120.16, "lat": 30.26}},
        },
    )
    assert response.status_code == 502
    # 绝不返回任何距离/耗时字段来伪装成功
    assert "options" not in response.json()
