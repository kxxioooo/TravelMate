"""导航与路线规划的 HTTP 接口(任务书《高德地图导航与路线规划》§4.3)。

全部要求登录(复用原项目 HttpOnly Cookie JWT),**第一版不持久化任何路线或位置历史**。

状态码约定(与任务书一致):
- 422:格式 / 坐标 / 公交 citycode 等输入问题(含 Pydantic 校验失败);
- 404:POI 不存在;
- 409:地点有多个候选,需要用户确认;
- 502:高德超时 / 失败 / 无可用路线。
这些都用原有的 `app.core.errors.AppError` 表达,不复制一套异常中间件。
"""

from __future__ import annotations

import logging

from fastapi import APIRouter, Depends, Query

from app.api.deps import get_current_user
from app.core.errors import AppError
from app.models.user import User
from app.schemas.navigation import (
    Coordinate,
    Place,
    PlaceCandidateList,
    ReverseGeocodeResult,
    RouteRequest,
    RouteResponse,
)
from app.services import amap_client, navigation_service

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/navigation", tags=["navigation"])

#: 高德客户端抛错时对外统一文案(不泄露 Key / 原始 URL)
AMAP_UNAVAILABLE_DETAIL = "高德服务暂时不可用,无法查询路线"


def _raise_controlled(exc: navigation_service.PlaceLookupError) -> None:
    """把服务层的受控错误翻成 AppError(状态码按任务书约定)。

    502 = 高德失败 / 无可用路线;404 = POI 不存在;409 = 地点歧义。
    """
    status_code = 502 if exc.code == navigation_service.ERROR_ROUTE_UNAVAILABLE else exc.status_code
    raise AppError(exc.code, detail=exc.message, status_code=status_code)


def _guard_amap_error(exc: Exception) -> None:
    logger.warning("navigation amap failure: %s", type(exc).__name__)
    raise AppError(
        navigation_service.ERROR_AMAP_UNAVAILABLE,
        detail=AMAP_UNAVAILABLE_DETAIL,
        status_code=502,
    )


@router.get("/places", response_model=PlaceCandidateList)
async def search_navigation_places(
    query: str = Query(min_length=1, max_length=120),
    city: str = Query(min_length=1, max_length=120),
    limit: int = Query(default=5, ge=1, le=10),
    _: User = Depends(get_current_user),
) -> PlaceCandidateList:
    """关键词 + 城市 → 真实 POI 候选(返回候选,不替用户选)。"""
    if not navigation_service.navigation_enabled():
        raise AppError(
            navigation_service.ERROR_NAVIGATION_DISABLED,
            detail=navigation_service.MESSAGES[navigation_service.ERROR_NAVIGATION_DISABLED],
            status_code=503,
        )
    try:
        candidates = await navigation_service.search_places(query, city, limit=limit)
    except amap_client.AmapConfigError as exc:
        _guard_amap_error(exc)
        raise  # pragma: no cover - _guard_amap_error 一定抛错
    except amap_client.AmapError as exc:
        _guard_amap_error(exc)
        raise  # pragma: no cover

    if not candidates:
        raise AppError(
            navigation_service.ERROR_PLACE_NOT_FOUND,
            detail=navigation_service.MESSAGES[navigation_service.ERROR_PLACE_NOT_FOUND],
            status_code=404,
        )
    return PlaceCandidateList(query=query, city=city, candidates=candidates)


@router.get("/places/{poi_id}", response_model=Place)
async def get_navigation_place(
    poi_id: str,
    _: User = Depends(get_current_user),
) -> Place:
    """按真实 POI ID 取位置(景点"导航"按钮走这里,不用模型编造终点)。"""
    if not navigation_service.navigation_enabled():
        raise AppError(
            navigation_service.ERROR_NAVIGATION_DISABLED,
            detail=navigation_service.MESSAGES[navigation_service.ERROR_NAVIGATION_DISABLED],
            status_code=503,
        )
    try:
        return await navigation_service.get_place_by_id(poi_id)
    except navigation_service.PlaceLookupError as exc:
        _raise_controlled(exc)
        raise  # pragma: no cover
    except amap_client.AmapError as exc:
        _guard_amap_error(exc)
        raise  # pragma: no cover


@router.get("/reverse", response_model=ReverseGeocodeResult)
async def reverse_navigation_point(
    lng: float = Query(ge=73, le=136),
    lat: float = Query(ge=3, le=54),
    _: User = Depends(get_current_user),
) -> ReverseGeocodeResult:
    """浏览器定位(GCJ-02)→ 名称 / citycode / adcode(公交规划需要 citycode)。"""
    if not navigation_service.navigation_enabled():
        raise AppError(
            navigation_service.ERROR_NAVIGATION_DISABLED,
            detail=navigation_service.MESSAGES[navigation_service.ERROR_NAVIGATION_DISABLED],
            status_code=503,
        )
    try:
        point = Coordinate(lng=float(lng), lat=float(lat))
    except ValueError as exc:
        raise AppError(
            "VALIDATION_ERROR", detail=f"坐标不合法:{exc}", status_code=422
        ) from exc

    try:
        return await navigation_service.reverse_geocode(point)
    except amap_client.AmapError as exc:
        _guard_amap_error(exc)
        raise  # pragma: no cover


@router.post("/route", response_model=RouteResponse)
async def create_navigation_route(
    payload: RouteRequest,
    _: User = Depends(get_current_user),
) -> RouteResponse:
    """已确认的起终点 → 真实高德路线(距离/耗时/步骤/折线)。"""
    if not navigation_service.navigation_enabled():
        raise AppError(
            navigation_service.ERROR_NAVIGATION_DISABLED,
            detail=navigation_service.MESSAGES[navigation_service.ERROR_NAVIGATION_DISABLED],
            status_code=503,
        )
    try:
        return await navigation_service.plan_route(payload)
    except navigation_service.PlaceLookupError as exc:
        _raise_controlled(exc)
        raise  # pragma: no cover
    except amap_client.AmapConfigError as exc:
        _guard_amap_error(exc)
        raise  # pragma: no cover
    except amap_client.AmapError as exc:
        _guard_amap_error(exc)
        raise  # pragma: no cover
