"""导航模块离线测试(任务书《高德地图导航与路线规划》§8)。

全程 **Mock 高德**,不需要 Key、不发真实网络请求。重点验证:
- 坐标顺序/范围校验:经度纬度颠倒必须被拒;
- 缺失指标一律 None(不能变成 0),不估算耗时;
- 公交缺 citycode 必须拒绝,不能传假值;
- 地点不唯一时返回候选,不静默取第一条;
- 空路线结果受控失败,不返回假路线;
- 站内地图路径只由服务端生成,Agent 只追加这一种。
"""

from __future__ import annotations

import asyncio

import pytest
from pydantic import ValidationError

from app.core.config import get_settings
from app.schemas.navigation import Coordinate, Place, RouteRequest
from app.services import agent_tools, navigation_service


def _run(coro):
    return asyncio.run(coro)


@pytest.fixture(autouse=True)
def _reset_navigation_switch(monkeypatch):
    """导航开关依赖 settings,测试里显式打开(与本地 .env 无关)。"""
    get_settings.cache_clear()
    monkeypatch.setenv("AMAP_API_KEY", "test-key")
    monkeypatch.setenv("AMAP_NAVIGATION_ENABLED", "true")
    get_settings.cache_clear()
    yield
    monkeypatch.delenv("AMAP_NAVIGATION_ENABLED", raising=False)
    get_settings.cache_clear()


def _place(name: str, lng: float, lat: float, **extra) -> Place:
    return Place(name=name, location=Coordinate(lng=lng, lat=lat), **extra)


def _walking_payload() -> dict:
    return {
        "status": "1",
        "route": {
            "origin": "120.149000,30.245000",
            "destination": "120.211000,30.293000",
            "paths": [
                {
                    "distance": "3200",
                    "cost": {"duration": "2400"},
                    "steps": [
                        {
                            "instruction": "向北步行 200 米",
                            "step_distance": "200",
                            "cost": {"duration": "150"},
                            "polyline": "120.149000,30.245000;120.149200,30.245200",
                        },
                        {
                            "instruction": "继续直行",
                            "step_distance": "3000",
                            "cost": {"duration": "2250"},
                            "polyline": "120.149200,30.245200;120.211000,30.293000",
                        },
                    ],
                }
            ],
        },
    }


def _transit_payload() -> dict:
    return {
        "status": "1",
        "route": {
            "transits": [
                {
                    "distance": "5400",
                    "cost": {"duration": "2700"},
                    "segments": [
                        {
                            "walking": {
                                "instruction": "步行至地铁站",
                                "distance": "400",
                                "cost": {"duration": "300"},
                                "polyline": "120.149000,30.245000;120.150000,30.246000",
                            }
                        },
                        {
                            "bus": {
                                "buslines": [
                                    {
                                        "name": "地铁1号线",
                                        "via_num": "3",
                                        "departure_stop": {"name": "定安路"},
                                        "cost": {"duration": "900"},
                                        "polyline": "120.150000,30.246000;120.200000,30.290000",
                                    }
                                ]
                            }
                        },
                    ],
                }
            ]
        },
    }


# --------------------------------------------------------------------------- #
# 坐标与基础转换
# --------------------------------------------------------------------------- #
def test_parse_coord_accepts_lng_lat_order():
    point = navigation_service.parse_coord("120.149,30.245")
    assert point is not None
    assert point.lng == pytest.approx(120.149)
    assert point.lat == pytest.approx(30.245)
    assert point.to_amap_string() == "120.149000,30.245000"


def test_parse_coord_rejects_swapped_order():
    """纬度在前(30.245,120.149)其实纬度越界,必须被拒而不是静默接受。"""
    assert navigation_service.parse_coord("30.245,120.149") is None


def test_parse_coord_rejects_garbage():
    for value in ("", "abc", "120.1", "120.1,30.2,40.3", [], None):
        assert navigation_service.parse_coord(value) is None


def test_coordinate_schema_rejects_out_of_china():
    with pytest.raises(ValidationError):
        Coordinate(lng=-120.0, lat=30.0)


def test_missing_numbers_become_none_not_zero():
    """高德把"没有"写成 `[]`/`""`;不能变成 0,否则会显示假的 0 米。"""
    assert navigation_service._as_int([]) is None
    assert navigation_service._as_int("") is None
    assert navigation_service._as_int("abc") is None
    assert navigation_service._as_int("0") == 0
    assert navigation_service._as_int(3200) == 3200
    assert navigation_service._as_float([]) is None
    assert navigation_service._as_float("12.345") == pytest.approx(12.35)


def test_parse_polyline_caps_points():
    text = ";".join(f"{120 + index * 0.001:.6f},30.200000" for index in range(5000))
    points = navigation_service.parse_polyline(text, max_points=100)
    assert len(points) == 100
    assert points[0].lng == pytest.approx(120.0)
    assert points[-1].lng == pytest.approx(120 + 4999 * 0.001, abs=1e-6)


def test_parse_polyline_skips_bad_segments():
    points = navigation_service.parse_polyline("120.1,30.2;bad;120.3,30.4")
    assert len(points) == 2


def test_place_from_poi_drops_incomplete():
    assert navigation_service.place_from_poi({"name": "西湖"}) is None
    assert navigation_service.place_from_poi({"location": "120.1,30.2"}) is None
    assert navigation_service.place_from_poi("nope") is None


def test_place_from_poi_keeps_citycode_and_adcode():
    place = navigation_service.place_from_poi(
        {
            "id": "B023B0",
            "name": "西湖",
            "location": "120.149,30.245",
            "citycode": "0571",
            "adcode": "330100",
            "address": "西湖区",
            "cityname": "杭州市",
        }
    )
    assert place is not None
    assert place.poi_id == "B023B0"
    assert place.citycode == "0571"
    assert place.adcode == "330100"


# --------------------------------------------------------------------------- #
# 路线归一化
# --------------------------------------------------------------------------- #
def test_normalize_walking_route():
    request = RouteRequest(
        origin=_place("杭州东站", 120.149, 30.245),
        destination=_place("西湖", 120.211, 30.293),
        mode="walking",
    )
    response = navigation_service.normalize_route_payload(_walking_payload(), request)

    assert response.mode == "walking"
    assert len(response.options) == 1
    option = response.options[0]
    assert option.distance_m == 3200
    assert option.duration_s == 2400
    assert len(option.steps) == 2
    assert option.steps[0].instruction == "向北步行 200 米"
    assert len(option.steps[0].polyline) == 2
    assert response.amap_uri is not None and "uri.amap.com/navigation" in response.amap_uri


def test_normalize_transit_route_keeps_line_names():
    request = RouteRequest(
        origin=_place("定安路", 120.149, 30.245, citycode="0571"),
        destination=_place("西湖", 120.211, 30.293, citycode="0571"),
        mode="transit",
    )
    response = navigation_service.normalize_route_payload(_transit_payload(), request)

    option = response.options[0]
    assert option.distance_m == 5400
    assert option.duration_s == 2700
    lines = [step.transit_line for step in option.steps if step.transit_line]
    assert lines == ["地铁1号线"]
    walking_steps = [step for step in option.steps if not step.transit_line]
    assert walking_steps and walking_steps[0].instruction == "步行至地铁站"
    # 公交顶层折线留空,避免被误认为完整路径
    assert option.polyline == []
    assert response.note is not None and "按段绘制" in response.note


def test_normalize_empty_result_fails_controlled():
    request = RouteRequest(
        origin=_place("A", 120.1, 30.2), destination=_place("B", 120.2, 30.3)
    )
    with pytest.raises(navigation_service.PlaceLookupError) as excinfo:
        navigation_service.normalize_route_payload({"status": "1", "route": {"paths": []}}, request)
    assert excinfo.value.code == navigation_service.ERROR_ROUTE_UNAVAILABLE


def test_missing_duration_stays_none():
    """高德没给 cost.duration 时必须是 None(前端显示 —),不能估算。"""
    payload = {
        "status": "1",
        "route": {
            "paths": [
                {
                    "distance": "1200",
                    "steps": [{"instruction": "直行", "step_distance": "1200", "polyline": "120.1,30.2;120.2,30.3"}],
                }
            ]
        },
    }
    request = RouteRequest(
        origin=_place("A", 120.1, 30.2), destination=_place("B", 120.2, 30.3), mode="walking"
    )
    response = navigation_service.normalize_route_payload(payload, request)
    assert response.options[0].duration_s is None
    assert response.options[0].distance_m == 1200
    assert response.note and "未返回预计耗时" in response.note


# --------------------------------------------------------------------------- #
# 请求构造:三种方式
# --------------------------------------------------------------------------- #
def test_plan_route_walking_params(monkeypatch):
    captured: dict = {}

    async def fake_request(path, params):
        captured["path"] = path
        captured["params"] = params
        return _walking_payload()

    monkeypatch.setattr(navigation_service.amap_client, "request_amap", fake_request)
    request = RouteRequest(
        origin=_place("A", 120.149, 30.245), destination=_place("B", 120.211, 30.293), mode="walking"
    )
    _run(navigation_service.plan_route(request))

    assert captured["path"] == navigation_service.WALKING_PATH
    assert captured["params"]["origin"] == "120.149000,30.245000"
    assert captured["params"]["show_fields"] == "cost,polyline"


def test_plan_route_driving_uses_strategy_32(monkeypatch):
    captured: dict = {}

    async def fake_request(path, params):
        captured["path"] = path
        captured["params"] = params
        return _walking_payload()

    monkeypatch.setattr(navigation_service.amap_client, "request_amap", fake_request)
    request = RouteRequest(
        origin=_place("A", 120.149, 30.245), destination=_place("B", 120.211, 30.293), mode="driving"
    )
    _run(navigation_service.plan_route(request))
    assert captured["path"] == navigation_service.DRIVING_PATH
    assert captured["params"]["strategy"] == 32


def test_plan_route_transit_needs_both_citycodes():
    with pytest.raises(ValidationError):
        RouteRequest(
            origin=_place("A", 120.149, 30.245),
            destination=_place("B", 120.211, 30.293),
            mode="transit",
        )


def test_plan_route_transit_passes_citycodes(monkeypatch):
    captured: dict = {}

    async def fake_request(path, params):
        captured["path"] = path
        captured["params"] = params
        return _transit_payload()

    monkeypatch.setattr(navigation_service.amap_client, "request_amap", fake_request)
    request = RouteRequest(
        origin=_place("A", 120.149, 30.245, citycode="0571"),
        destination=_place("B", 120.211, 30.293, citycode="0571"),
        mode="transit",
    )
    _run(navigation_service.plan_route(request))
    assert captured["path"] == navigation_service.TRANSIT_PATH
    assert captured["params"]["city1"] == "0571"
    assert captured["params"]["city2"] == "0571"


# --------------------------------------------------------------------------- #
# URI 与站内路径
# --------------------------------------------------------------------------- #
def test_build_amap_uri_is_official_and_encoded():
    uri = navigation_service.build_amap_uri(
        _place("杭州东站", 120.149, 30.245), _place("西湖", 120.211, 30.293), "walking"
    )
    assert uri.startswith("https://uri.amap.com/navigation?")
    assert "mode=walk" in uri
    assert "120.149000%2C30.245000" in uri.replace("%2C", "%2C")


def test_build_internal_map_path_has_no_secret():
    path = navigation_service.build_internal_map_path(
        _place("杭州东站", 120.149, 30.245, poi_id="X1"),
        _place("西湖", 120.211, 30.293, poi_id="X2"),
        "walking",
    )
    assert path.startswith("/navigation?")
    assert "key" not in path.lower()
    assert "origin_lng=120.149000" in path
    assert "destination_poi=X2" in path


# --------------------------------------------------------------------------- #
# Agent 地点解析:不能猜
# --------------------------------------------------------------------------- #
def test_plan_agent_route_happy_path(monkeypatch):
    async def fake_search_pois(city_name, keyword=None, page=None, page_size=10):
        return {"pois": [{"id": "P1", "name": keyword, "location": "120.150,30.250", "citycode": "0571"}]}

    async def fake_request(path, params):
        return _walking_payload()

    monkeypatch.setattr(navigation_service.amap_client, "search_pois", fake_search_pois)
    monkeypatch.setattr(navigation_service.amap_client, "request_amap", fake_request)

    result = _run(
        navigation_service.plan_agent_route("杭州东站", "西湖", "杭州", "walking")
    )
    assert result["ok"] is True
    data = result["data"]
    assert data["distance_m"] == 3200
    assert data["duration_s"] == 2400
    assert data["map_path"].startswith("/navigation?")
    assert data["amap_uri"].startswith("https://uri.amap.com/")


def test_plan_agent_route_ambiguous_returns_candidates(monkeypatch):
    """两个同名候选 → 必须让用户选,不能静默取第一个。"""

    async def fake_search_pois(city_name, keyword=None, page=None, page_size=10):
        if keyword == "酒店":
            return {
                "pois": [
                    {"id": "H1", "name": "如家酒店(西湖店)", "location": "120.150,30.250", "citycode": "0571"},
                    {"id": "H2", "name": "汉庭酒店(武林店)", "location": "120.160,30.260", "citycode": "0571"},
                ]
            }
        return {"pois": [{"id": "P1", "name": keyword, "location": "120.200,30.300", "citycode": "0571"}]}

    monkeypatch.setattr(navigation_service.amap_client, "search_pois", fake_search_pois)

    result = _run(navigation_service.plan_agent_route("酒店", "西湖", "杭州", "walking"))
    assert result["ok"] is False
    assert result["error_code"] == navigation_service.ERROR_PLACE_AMBIGUOUS
    assert len(result["candidates"]) == 2


def test_plan_agent_route_not_found(monkeypatch):
    async def fake_search_pois(city_name, keyword=None, page=None, page_size=10):
        return {"pois": []}

    monkeypatch.setattr(navigation_service.amap_client, "search_pois", fake_search_pois)
    result = _run(navigation_service.plan_agent_route("不存在的地方", "西湖", "杭州"))
    assert result["ok"] is False
    assert result["error_code"] == navigation_service.ERROR_PLACE_NOT_FOUND


def test_plan_agent_route_requires_both_ends():
    result = _run(navigation_service.plan_agent_route("", "西湖", "杭州"))
    assert result["ok"] is False
    assert result["error_code"] == navigation_service.ERROR_PLACE_REQUIRED


def test_plan_agent_route_transit_without_citycode_explains(monkeypatch):
    async def fake_search_pois(city_name, keyword=None, page=None, page_size=10):
        # 没有 citycode 的 POI
        return {"pois": [{"id": "P1", "name": keyword, "location": "120.150,30.250"}]}

    monkeypatch.setattr(navigation_service.amap_client, "search_pois", fake_search_pois)
    result = _run(navigation_service.plan_agent_route("A", "B", "杭州", "transit"))
    assert result["ok"] is False
    assert result["error_code"] == navigation_service.ERROR_ROUTE_UNAVAILABLE
    assert "citycode" in result["error"]


def test_plan_agent_route_amap_failure_is_controlled(monkeypatch):
    async def fake_search_pois(*args, **kwargs):
        raise navigation_service.amap_client.AmapError("boom")

    monkeypatch.setattr(navigation_service.amap_client, "search_pois", fake_search_pois)
    result = _run(navigation_service.plan_agent_route("A", "B", "杭州"))
    assert result["ok"] is False
    assert result["error_code"] == navigation_service.ERROR_AMAP_UNAVAILABLE


# --------------------------------------------------------------------------- #
# Tool wiring
# --------------------------------------------------------------------------- #
def test_tool_is_registered():
    assert agent_tools.TOOL_PLAN_NAVIGATION in agent_tools.AGENT_TOOL_NAMES
    names = [
        item["function"]["name"]
        for item in agent_tools.build_tool_definitions()
    ]
    assert agent_tools.TOOL_PLAN_NAVIGATION in names


def test_tool_schema_enums_and_required():
    definition = next(
        item for item in agent_tools.build_tool_definitions()
        if item["function"]["name"] == agent_tools.TOOL_PLAN_NAVIGATION
    )
    params = definition["function"]["parameters"]
    assert params["required"] == ["origin", "destination"]
    assert params["properties"]["mode"]["enum"] == ["walking", "driving", "transit"]
    assert params["additionalProperties"] is False


def test_tool_disabled_returns_code(monkeypatch):
    monkeypatch.setenv("AMAP_NAVIGATION_ENABLED", "false")
    get_settings.cache_clear()
    result = _run(agent_tools.plan_navigation_tool({}, origin="A", destination="B", city_name="杭州"))
    assert result["ok"] is False
    assert result["error_code"] == navigation_service.ERROR_NAVIGATION_DISABLED


def test_tool_requires_places():
    result = _run(agent_tools.plan_navigation_tool({}, origin=None, destination="B"))
    assert result["ok"] is False
    assert result["error_code"] == navigation_service.ERROR_PLACE_REQUIRED


def test_tool_city_falls_back_to_session_binding(monkeypatch):
    """会话只绑一个城市时可作为默认城市。"""
    captured: dict = {}

    async def fake_plan_agent_route(origin, destination, city, mode, origin_city=None, destination_city=None):
        captured.update(origin=origin, destination=destination, city=city, mode=mode)
        return {"ok": True, "data": {"map_path": "/navigation?mode=walking"}, "error": None}

    monkeypatch.setattr(navigation_service, "plan_agent_route", fake_plan_agent_route)
    context = {
        "user_id": 1,
        "db": None,
        "cities": [{"city_name": "杭州", "adcode": "330100"}],
    }
    result = _run(agent_tools.plan_navigation_tool(context, origin="A", destination="B"))
    assert result["ok"] is True
    assert captured["city"] == "杭州"
    assert captured["mode"] == "walking"


def test_tool_requires_city_when_not_bound(monkeypatch):
    monkeypatch.setattr(
        navigation_service,
        "plan_agent_route",
        lambda *args, **kwargs: {"ok": True, "data": {}, "error": None},
    )
    result = _run(agent_tools.plan_navigation_tool({"user_id": 1, "cities": []}, origin="A", destination="B"))
    assert result["ok"] is False
    assert result["error_code"] == agent_tools.ERROR_NAVIGATION_CITY_REQUIRED


def test_execute_tool_drops_unknown_arguments(monkeypatch):
    """模型多传的字段(如 user_id / key)不能进入工具。"""
    captured: dict = {}

    async def fake_tool(context, **kwargs):
        captured.update(kwargs)
        return {"ok": True, "data": {}, "error": None}

    monkeypatch.setattr(agent_tools, "plan_navigation_tool", fake_tool)
    _run(
        agent_tools.execute_tool(
            agent_tools.TOOL_PLAN_NAVIGATION,
            {
                "origin": "A",
                "destination": "B",
                "mode": "walking",
                "user_id": 999,
                "key": "leak",
                "url": "http://evil",
            },
            {"user_id": 1, "db": None},
        )
    )
    assert set(captured) == {"origin", "destination", "mode"}


# --------------------------------------------------------------------------- #
# 最终回答里的地图链接
# --------------------------------------------------------------------------- #
def test_append_navigation_link_only_accepts_internal_path():
    from app.services.agent_service import _append_navigation_link

    text = "从杭州东站到西湖步行约 3.2 公里。"
    appended = _append_navigation_link(text, {"_navigation_paths": ["/navigation?mode=walking"]})
    assert appended.startswith(text)
    assert "[TravelMateMap](/navigation?mode=walking)" in appended

    # 非站内路径一律忽略
    assert _append_navigation_link(text, {"_navigation_paths": ["https://evil.example/x"]}) == text
    assert _append_navigation_link(text, {}) == text


def test_append_navigation_link_is_idempotent():
    from app.services.agent_service import _append_navigation_link

    once = _append_navigation_link("x", {"_navigation_paths": ["/navigation?mode=walking"]})
    twice = _append_navigation_link(once, {"_navigation_paths": ["/navigation?mode=walking"]})
    assert once == twice
