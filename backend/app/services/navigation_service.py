"""导航与路线规划的唯一业务核心(任务书《高德地图导航与路线规划》§4.2)。

设计约束(逐条对应任务书):
1. **所有高德 HTTP 都走原项目 `amap_client`**,不新建第二份客户端;Web 服务 Key 只留在后端。
2. 前端地点候选、Agent 地点解析、路线请求、响应归一化、URI 生成全部集中在这里,
   景点入口与 AI Agent 共享同一套逻辑。
3. 任何缺失指标返回 `None`,**绝不用 distance/速度 估算耗时,绝不把两点直线当路线**。
4. 公交必须两端真实 `citycode`;`adcode` 不能代替 `citycode`。
5. 地点不唯一时返回候选让用户确认(`PLACE_AMBIGUOUS`),不静默取第一条。
"""

from __future__ import annotations

import logging
from typing import Any, Iterable, Mapping, Optional
from urllib.parse import urlencode

from app.core.config import get_settings
from app.schemas.navigation import (
    Coordinate,
    Place,
    ReverseGeocodeResult,
    RouteOption,
    RouteRequest,
    RouteResponse,
    RouteStep,
)
from app.services import amap_client

logger = logging.getLogger(__name__)

#: 高德 V5 路线规划路径
WALKING_PATH = "/v5/direction/walking"
DRIVING_PATH = "/v5/direction/driving"
TRANSIT_PATH = "/v5/direction/transit/integrated"
#: 逆地理编码(V3 仍然可用,而 V5 没有同类接口)
REGEO_PATH = "/v3/geocode/regeo"

#: 官方 URI 导航服务
AMAP_URI_BASE = "https://uri.amap.com/navigation"

#: 方式 → 高德 URI 的 mode 参数值
_URI_MODE = {"walking": "walk", "driving": "car", "transit": "bus"}

#: 折线最多保留的顶点数(防止一次返回几万个点把前端画崩)
MAX_POLYLINE_POINTS = 2000
#: 单次请求最多返回几条备选路线
MAX_ROUTE_OPTIONS = 3

# ---- 受控错误码 ----------------------------------------------------------- #
ERROR_NAVIGATION_DISABLED = "NAVIGATION_DISABLED"
ERROR_PLACE_REQUIRED = "PLACE_REQUIRED"
ERROR_PLACE_NOT_FOUND = "PLACE_NOT_FOUND"
ERROR_PLACE_AMBIGUOUS = "PLACE_AMBIGUOUS"
ERROR_CITY_REQUIRED = "CITY_REQUIRED"
ERROR_AMAP_UNAVAILABLE = "AMAP_UNAVAILABLE"
ERROR_ROUTE_UNAVAILABLE = "ROUTE_UNAVAILABLE"

MESSAGES = {
    ERROR_NAVIGATION_DISABLED: "导航功能当前未启用",
    ERROR_PLACE_REQUIRED: "请提供起点和终点",
    ERROR_PLACE_NOT_FOUND: "没有找到该地点,请换一个更具体的名称",
    ERROR_PLACE_AMBIGUOUS: "地点不够明确,请从候选中选择一个",
    ERROR_CITY_REQUIRED: "请说明城市,或先在会话里绑定一个城市",
    ERROR_AMAP_UNAVAILABLE: "高德服务暂时不可用,无法查询路线",
    ERROR_ROUTE_UNAVAILABLE: "没有查到可用路线,请调整起终点或出行方式",
}


def navigation_enabled() -> bool:
    """开关:`AMAP_NAVIGATION_ENABLED`,默认开启(有 Key 才有意义)。"""
    settings = get_settings()
    flag = getattr(settings, "amap_navigation_enabled", True)
    return bool(flag) and bool(getattr(settings, "amap_api_key", ""))


# --------------------------------------------------------------------------- #
# 基础类型转换:高德缺字段时会给空数组/空字符串,统一收敛成 None
# --------------------------------------------------------------------------- #
def _first_string(value: Any) -> Optional[str]:
    """高德把"没有"表示成 `[]` / `""` / 缺失,这里统一成 None。"""
    if isinstance(value, str):
        cleaned = value.strip()
        return cleaned or None
    if isinstance(value, (list, tuple)):
        for item in value:
            found = _first_string(item)
            if found:
                return found
        return None
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return str(value)
    return None


def _as_int(value: Any) -> Optional[int]:
    """米/秒。**缺失返回 None,不返回 0**,避免把"不知道"显示成"0 米"。"""
    text = _first_string(value)
    if text is None:
        return None
    try:
        number = float(text)
    except (TypeError, ValueError):
        return None
    if number < 0:
        return None
    return int(round(number))


def _as_float(value: Any) -> Optional[float]:
    """费用等需要小数且**必须有依据**的字段。"""
    text = _first_string(value)
    if text is None:
        return None
    try:
        number = float(text)
    except (TypeError, ValueError):
        return None
    return None if number < 0 else round(number, 2)


def _as_dict(value: Any) -> dict[str, Any]:
    return dict(value) if isinstance(value, Mapping) else {}


def _as_list(value: Any) -> list[Any]:
    if isinstance(value, (list, tuple)):
        return list(value)
    return []


def parse_coord(text: Any) -> Optional[Coordinate]:
    """`lng,lat` → Coordinate。顺序颠倒或越界一律拒绝。"""
    raw = _first_string(text)
    if raw is None:
        return None
    parts = [piece.strip() for piece in raw.replace(";", ",").split(",")]
    if len(parts) != 2:
        return None
    try:
        return Coordinate(lng=float(parts[0]), lat=float(parts[1]))
    except (TypeError, ValueError):
        return None


def parse_polyline(value: Any, max_points: int = MAX_POLYLINE_POINTS) -> list[Coordinate]:
    """高德 `x,y;x,y;...` 折线 → 坐标数组;超过上限等距抽稀。

    高德各接口的折线格式不统一:有的给 `"x,y;x,y"` 字符串,有的给 `location` 列表,
    有的给 `{"location": ...}` 对象,这里统一兼容。
    """
    if isinstance(value, str):
        # 纯字符串:按高德的分号分隔
        raw_segments: list[Any] = [piece for piece in value.split(";") if piece.strip()]
    else:
        raw_segments = _as_list(value)

    coords: list[Coordinate] = []
    for segment in raw_segments:
        if isinstance(segment, Mapping):
            point = parse_coord(segment.get("location"))
        else:
            point = parse_coord(segment)
        if point is not None:
            coords.append(point)
    if len(coords) <= max_points:
        return coords

    # 等距抽稀:保留首尾,避免前端画几万个点
    step = len(coords) / float(max_points)
    sampled = [coords[int(index * step)] for index in range(max_points)]
    sampled[-1] = coords[-1]
    return sampled


def _coord_str(point: Coordinate) -> str:
    """严格 `经度,纬度` 六位小数,避免顺序错误。"""
    return point.to_amap_string()


# --------------------------------------------------------------------------- #
# POI → Place
# --------------------------------------------------------------------------- #
def place_from_poi(poi: Any) -> Optional[Place]:
    """高德 POI → Place。缺名称或坐标就丢弃(不猜)。"""
    if not isinstance(poi, Mapping):
        return None

    name = _first_string(poi.get("name"))
    location = parse_coord(poi.get("location"))
    if not name or location is None:
        return None

    return Place(
        name=name,
        location=location,
        poi_id=_first_string(poi.get("id")),
        citycode=_first_string(poi.get("citycode")),
        adcode=_first_string(poi.get("adcode")),
        address=_first_string(poi.get("address")),
        city=_first_string(poi.get("cityname")),
    )


def places_from_pois(pois: Iterable[Any], limit: int = 5) -> list[Place]:
    """按 id 去重,最多 limit 个。"""
    seen: set[str] = set()
    places: list[Place] = []
    for poi in pois:
        place = place_from_poi(poi)
        if place is None:
            continue
        key = place.poi_id or f"{place.name}|{place.location.to_amap_string()}"
        if key in seen:
            continue
        seen.add(key)
        places.append(place)
        if len(places) >= limit:
            break
    return places


async def search_places(query: str, city: str, limit: int = 5) -> list[Place]:
    """关键词 + 城市 → 真实候选。**不擅自返回第一条**。"""
    payload = await amap_client.search_pois(
        city_name=city, keyword=query, page_size=max(1, min(int(limit), 10))
    )
    return places_from_pois(_as_list(payload.get("pois")), limit=limit)


async def get_place_by_id(poi_id: str) -> Place:
    """按真实 POI ID 取地点;拿不到关键字段就报 404,不造假地点。"""
    cleaned = _first_string(poi_id)
    if cleaned is None:
        raise PlaceLookupError(ERROR_PLACE_NOT_FOUND, MESSAGES[ERROR_PLACE_NOT_FOUND])
    try:
        poi = await amap_client.get_poi_detail(cleaned)
    except amap_client.AmapNotFoundError as exc:
        raise PlaceLookupError(ERROR_PLACE_NOT_FOUND, MESSAGES[ERROR_PLACE_NOT_FOUND]) from exc

    place = place_from_poi(poi)
    if place is None:
        raise PlaceLookupError(ERROR_PLACE_NOT_FOUND, MESSAGES[ERROR_PLACE_NOT_FOUND])
    return place


async def reverse_geocode(point: Coordinate) -> ReverseGeocodeResult:
    """浏览器定位的 GCJ-02 坐标 → 地点信息(公交规划需要真实 citycode)。"""
    payload = await amap_client.request_amap(
        REGEO_PATH, {"location": _coord_str(point), "extensions": "base", "radius": 200}
    )
    regeocode = _as_dict(payload.get("regeocode"))
    address_component = _as_dict(regeocode.get("addressComponent"))
    formatted = _first_string(regeocode.get("formatted_address"))

    return ReverseGeocodeResult(
        location=point,
        name=(formatted or "")[:160],
        address=formatted,
        citycode=_first_string(address_component.get("citycode")),
        adcode=_first_string(address_component.get("adcode")),
        city=_first_string(address_component.get("city")),
    )


# --------------------------------------------------------------------------- #
# 官方 URI(不是自造 URL)
# --------------------------------------------------------------------------- #
def build_amap_uri(origin: Place, destination: Place, mode: str) -> str:
    """高德官方 URI 导航链接,供前端 `<a target="_blank">` 打开。"""
    params = {
        "from": f"{_coord_str(origin.location)},{origin.name}",
        "to": f"{_coord_str(destination.location)},{destination.name}",
        "mode": _URI_MODE.get(str(mode), "walk"),
        "policy": "1",
        "src": "travelmate",
        "coordinate": "gaode",
        "callnative": "0",
    }
    return f"{AMAP_URI_BASE}?{urlencode(params)}"


def build_internal_map_path(origin: Place, destination: Place, mode: str) -> str:
    """站内地图页的相对 URL(不含 Key、不含用户信息)。"""
    params = {
        "mode": str(mode),
        "origin_name": origin.name,
        "origin_lng": f"{origin.location.lng:.6f}",
        "origin_lat": f"{origin.location.lat:.6f}",
        "destination_name": destination.name,
        "destination_lng": f"{destination.location.lng:.6f}",
        "destination_lat": f"{destination.location.lat:.6f}",
    }
    if origin.poi_id:
        params["origin_poi"] = origin.poi_id
    if destination.poi_id:
        params["destination_poi"] = destination.poi_id
    return f"/navigation?{urlencode(params)}"


# --------------------------------------------------------------------------- #
# 高德 V5 → 归一化 RouteResponse
# --------------------------------------------------------------------------- #
def _base_steps(path: Mapping[str, Any]) -> list[RouteStep]:
    """driving / walking 的 steps:指令、分段距离、耗时、折线。"""
    steps: list[RouteStep] = []
    for raw in _as_list(path.get("steps")):
        step = _as_dict(raw)
        cost = _as_dict(step.get("cost"))
        # V5 里分段耗时放在 cost.duration,距离字段是 step_distance
        steps.append(
            RouteStep(
                instruction=_first_string(step.get("instruction")) or "",
                distance_m=_as_int(step.get("step_distance")),
                duration_s=_as_int(cost.get("duration")),
                polyline=parse_polyline(step.get("polyline")),
            )
        )
    return steps


def _ride_step(raw_ride: Any) -> RouteStep:
    """一段公共交通(bus / railway / taxi)→ RouteStep。"""
    ride = _as_dict(raw_ride)
    line = _as_dict(ride.get("busline")) or ride
    name = _first_string(line.get("name")) or _first_string(ride.get("name"))
    cost = _as_dict(ride.get("cost")) or _as_dict(line.get("cost"))
    departure = _first_string(_as_dict(line.get("departure_stop")).get("name"))
    arrival = _first_string(_as_dict(line.get("arrival_stop")).get("name"))
    via = _as_int(line.get("via_num"))

    instruction_bits = [piece for piece in (name, departure, arrival) if piece]
    instruction = " → ".join(instruction_bits) or "公共交通"
    if via is not None:
        instruction = f"{instruction}({via} 站)"

    distance = _as_int(ride.get("distance"))
    if distance is None:
        distance = _as_int(line.get("distance"))

    return RouteStep(
        instruction=instruction,
        distance_m=distance,
        duration_s=_as_int(cost.get("duration")),
        polyline=parse_polyline(ride.get("polyline") or line.get("polyline")),
        transit_line=name,
    )


def _transit_steps(transit: Mapping[str, Any]) -> list[RouteStep]:
    """公交方案:把 walking / bus / railway / taxi 段拆成统一步骤。

    高德 V5 的真实结构是 ``segment.bus.buslines[]``(数组)与 ``segment.railway``
    (单个对象),不是 ``segment.bus[]`` —— 这里按真实结构解析,保留线路名与几何。
    """
    steps: list[RouteStep] = []
    for raw_segment in _as_list(transit.get("segments")):
        segment = _as_dict(raw_segment)

        walking = _as_dict(segment.get("walking"))
        if walking:
            walking_cost = _as_dict(walking.get("cost"))
            steps.append(
                RouteStep(
                    instruction=_first_string(walking.get("instruction")) or "步行",
                    distance_m=_as_int(walking.get("distance")),
                    duration_s=_as_int(walking_cost.get("duration")),
                    polyline=parse_polyline(walking.get("polyline")),
                )
            )

        for raw_line in _as_list(_as_dict(segment.get("bus")).get("buslines")):
            steps.append(_ride_step(raw_line))

        railway = _as_dict(segment.get("railway"))
        if railway:
            steps.append(_ride_step(railway))

        taxi = _as_dict(segment.get("taxi"))
        if taxi:
            steps.append(_ride_step(taxi))

    return steps


def _option_from_path(path: Mapping[str, Any], *, mode: str) -> RouteOption:
    cost = _as_dict(path.get("cost"))
    if mode == "transit":
        steps = _transit_steps(path)
        polyline = []  # 公交折线分散在各段里,顶层不重复拼,避免误导为完整路径
        tag = _first_string(path.get("tag"))
    else:
        steps = _base_steps(path)
        polyline = parse_polyline(path.get("polyline"))
        # driving 的 steps 里才有完整折线;顶层没有时用分段拼接
        if not polyline:
            for step in steps:
                polyline.extend(step.polyline)
        tag = _first_string(_as_dict(path.get("strategy")).get("label")) or _first_string(path.get("tag"))

    return RouteOption(
        distance_m=_as_int(path.get("distance")),
        duration_s=_as_int(cost.get("duration")),
        cost_yuan=_as_float(cost.get("tolls")) if mode == "driving" else None,
        steps=steps,
        polyline=polyline[:MAX_POLYLINE_POINTS],
        tag=tag,
    )


def normalize_route_payload(payload: Mapping[str, Any], request: RouteRequest) -> RouteResponse:
    """高德 JSON → RouteResponse。空结果按受控失败处理,不返回假路线。"""
    route = _as_dict(payload.get("route"))

    if request.mode == "transit":
        raw_paths = _as_list(route.get("transits"))
        if not raw_paths:
            # 高德在"同城太近/无公交方案"时会返回 route.transits 为空
            raise PlaceLookupError(
                ERROR_ROUTE_UNAVAILABLE,
                MESSAGES[ERROR_ROUTE_UNAVAILABLE],
                # 无可用路线属于"上游查不出结果",按任务书进度表统一 502
                status_code=502,
            )
        options = [_option_from_path(_as_dict(path), mode="transit") for path in raw_paths]
    else:
        raw_paths = _as_list(route.get("paths"))
        if not raw_paths:
            raise PlaceLookupError(
                ERROR_ROUTE_UNAVAILABLE,
                MESSAGES[ERROR_ROUTE_UNAVAILABLE],
                # 无可用路线属于"上游查不出结果",按任务书进度表统一 502
                status_code=502,
            )
        options = [_option_from_path(_as_dict(path), mode=str(request.mode)) for path in raw_paths]

    options = [option for option in options if option.steps or option.distance_m is not None]
    if not options:
        raise PlaceLookupError(
        ERROR_ROUTE_UNAVAILABLE, MESSAGES[ERROR_ROUTE_UNAVAILABLE], status_code=502
    )

    options = options[:MAX_ROUTE_OPTIONS]

    note = None
    if all(option.duration_s is None for option in options):
        note = "高德未返回预计耗时,已按未提供显示"
    if request.mode == "transit" and all(not option.polyline for option in options):
        tail = "公交方案的折线在各换乘段内,地图上按段绘制"
        note = f"{note};{tail}" if note else tail

    return RouteResponse(
        origin=request.origin,
        destination=request.destination,
        mode=request.mode,
        options=options,
        amap_uri=build_amap_uri(request.origin, request.destination, str(request.mode)),
        source="amap",
        note=note,
    )


# --------------------------------------------------------------------------- #
# 路线请求
# --------------------------------------------------------------------------- #
def _route_params(request: RouteRequest) -> tuple[str, dict[str, Any]]:
    """按方式构造 V5 参数。公交强制两端真实 citycode。"""
    origin = _coord_str(request.origin.location)
    destination = _coord_str(request.destination.location)

    if request.mode == "walking":
        return WALKING_PATH, {
            "origin": origin,
            "destination": destination,
            "show_fields": "cost,polyline",
        }
    if request.mode == "driving":
        params: dict[str, Any] = {
            "origin": origin,
            "destination": destination,
            "strategy": 32,
            "show_fields": "cost,polyline",
        }
        # 有真实 POI ID 时高德支持更精确的起终点
        if request.origin.poi_id:
            params["origin_id"] = request.origin.poi_id
        if request.destination.poi_id:
            params["destination_id"] = request.destination.poi_id
        return DRIVING_PATH, params

    city1 = (request.origin.citycode or "").strip()
    city2 = (request.destination.citycode or "").strip()
    if not city1 or not city2:
        # 正常不会走到这里(RouteRequest 已校验),双保险
        raise PlaceLookupError(ERROR_ROUTE_UNAVAILABLE, "公交规划缺少两端 citycode")
    return TRANSIT_PATH, {
        "origin": origin,
        "destination": destination,
        "city1": city1,
        "city2": city2,
        "strategy": 0,
        "show_fields": "cost,polyline",
    }


async def plan_route(request: RouteRequest) -> RouteResponse:
    """已确认起终点 → 真实高德路线。"""
    path, params = _route_params(request)
    payload = await amap_client.request_amap(path, params)
    return normalize_route_payload(payload, request)


# --------------------------------------------------------------------------- #
# 受控错误(供 API 层映射成 HTTP 状态码)
# --------------------------------------------------------------------------- #
class PlaceLookupError(Exception):
    """业务层可直接映射成 4xx/5xx 的受控错误。"""

    def __init__(self, code: str, message: str, status_code: int = 404, candidates: Optional[list[Place]] = None) -> None:
        self.code = code
        self.message = message
        self.status_code = status_code
        self.candidates = candidates or []
        super().__init__(message)


# --------------------------------------------------------------------------- #
# Agent 侧:两个地点文本 → 真实路线(ToolResult 形状)
# --------------------------------------------------------------------------- #
def _tool_ok(data: Mapping[str, Any]) -> dict[str, Any]:
    return {"ok": True, "data": dict(data), "error": None}


def _tool_fail(
    message: str, error_code: str, candidates: Optional[list[Place]] = None
) -> dict[str, Any]:
    payload: dict[str, Any] = {"ok": False, "data": None, "error": message, "error_code": error_code}
    if candidates:
        payload["candidates"] = [place.model_dump(mode="json") for place in candidates]
    return payload


def _pick_place(places: list[Place], query: str) -> tuple[Optional[Place], str]:
    """唯一候选 → 用它;有同名精确匹配 → 用那个;否则算歧义。"""
    if not places:
        return None, "not_found"
    if len(places) == 1:
        return places[0], "ok"

    lowered = query.strip().lower()
    exact = [place for place in places if place.name.strip().lower() == lowered]
    if len(exact) == 1:
        return exact[0], "ok"
    return None, "ambiguous"


async def plan_agent_route(
    origin_query: str,
    destination_query: str,
    city: str,
    mode: str = "walking",
    origin_city: Optional[str] = None,
    destination_city: Optional[str] = None,
) -> dict[str, Any]:
    """Agent 的地点文本 → 真实路线;地点不明确就返回候选让用户确认。"""
    if not navigation_enabled():
        return _tool_fail(MESSAGES[ERROR_NAVIGATION_DISABLED], ERROR_NAVIGATION_DISABLED)

    origin_text = (origin_query or "").strip()
    destination_text = (destination_query or "").strip()
    if not origin_text or not destination_text:
        return _tool_fail(MESSAGES[ERROR_PLACE_REQUIRED], ERROR_PLACE_REQUIRED)

    cleaned_mode = (mode or "walking").strip()
    if cleaned_mode not in ("walking", "driving", "transit"):
        cleaned_mode = "walking"

    origin_city_name = (origin_city or city or "").strip()
    destination_city_name = (destination_city or city or "").strip()
    if not origin_city_name or not destination_city_name:
        return _tool_fail(MESSAGES[ERROR_CITY_REQUIRED], ERROR_CITY_REQUIRED)

    try:
        origin_places = await search_places(origin_text, origin_city_name, limit=5)
        destination_places = await search_places(destination_text, destination_city_name, limit=5)
    except amap_client.AmapConfigError:
        return _tool_fail(MESSAGES[ERROR_AMAP_UNAVAILABLE], ERROR_AMAP_UNAVAILABLE)
    except amap_client.AmapError:
        return _tool_fail(MESSAGES[ERROR_AMAP_UNAVAILABLE], ERROR_AMAP_UNAVAILABLE)

    origin, origin_state = _pick_place(origin_places, origin_text)
    if origin is None:
        if origin_state == "ambiguous":
            return _tool_fail(f"起点「{origin_text}」不明确,请选择具体地点", ERROR_PLACE_AMBIGUOUS, origin_places)
        return _tool_fail(f"没有找到起点「{origin_text}」", ERROR_PLACE_NOT_FOUND)

    destination, destination_state = _pick_place(destination_places, destination_text)
    if destination is None:
        if destination_state == "ambiguous":
            return _tool_fail(
                f"终点「{destination_text}」不明确,请选择具体地点",
                ERROR_PLACE_AMBIGUOUS,
                destination_places,
            )
        return _tool_fail(f"没有找到终点「{destination_text}」", ERROR_PLACE_NOT_FOUND)

    # 公交需要两端真实 citycode;没有就明确说明缺口,不传假值
    if cleaned_mode == "transit":
        origin = origin.model_copy(update={"citycode": origin.citycode}) if origin.citycode else origin
        missing = [
            label
            for label, place in (("起点", origin), ("终点", destination))
            if not (place.citycode or "").strip()
        ]
        if missing:
            return _tool_fail(
                f"{'、'.join(missing)}缺少城市区号(citycode),暂不能规划公交路线;"
                "可改用步行/驾车,或从地图页用定位作为起点",
                ERROR_ROUTE_UNAVAILABLE,
            )

    try:
        response = await plan_route(
            RouteRequest(origin=origin, destination=destination, mode=cleaned_mode)  # type: ignore[arg-type]
        )
    except PlaceLookupError as exc:
        return _tool_fail(exc.message, exc.code)
    except amap_client.AmapConfigError:
        return _tool_fail(MESSAGES[ERROR_AMAP_UNAVAILABLE], ERROR_AMAP_UNAVAILABLE)
    except amap_client.AmapError:
        return _tool_fail(MESSAGES[ERROR_AMAP_UNAVAILABLE], ERROR_AMAP_UNAVAILABLE)

    primary = response.options[0] if response.options else None
    map_path = build_internal_map_path(origin, destination, cleaned_mode)

    data: dict[str, Any] = {
        "mode": cleaned_mode,
        "origin": origin.model_dump(mode="json"),
        "destination": destination.model_dump(mode="json"),
        "distance_m": primary.distance_m if primary else None,
        "duration_s": primary.duration_s if primary else None,
        "steps": [step.model_dump(mode="json") for step in (primary.steps if primary else [])][:20],
        "amap_uri": response.amap_uri,
        "map_path": map_path,
        "note": response.note,
        "option_count": len(response.options),
    }
    return _tool_ok(data)


__all__ = [
    "ERROR_AMAP_UNAVAILABLE",
    "ERROR_CITY_REQUIRED",
    "ERROR_NAVIGATION_DISABLED",
    "ERROR_PLACE_AMBIGUOUS",
    "ERROR_PLACE_NOT_FOUND",
    "ERROR_PLACE_REQUIRED",
    "ERROR_ROUTE_UNAVAILABLE",
    "MESSAGES",
    "PlaceLookupError",
    "build_amap_uri",
    "build_internal_map_path",
    "get_place_by_id",
    "navigation_enabled",
    "normalize_route_payload",
    "parse_coord",
    "parse_polyline",
    "place_from_poi",
    "plan_agent_route",
    "plan_route",
    "places_from_pois",
    "reverse_geocode",
    "search_places",
]
