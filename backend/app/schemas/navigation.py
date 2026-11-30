"""导航模块的 Pydantic v2 契约(任务书《高德地图导航与路线规划》§4.1)。

红线:
- 坐标一律 **GCJ-02 的「经度,纬度」** 顺序,不是纬度经度,也不是浏览器原始 WGS84;
- 默认只接受中国境内范围(其它国家/地区以后通过国际地图服务单独扩展);
- 缺失的指标一律 `None`,**不允许**用 0 或"distance/速度"估算冒充高德的真实距离/耗时;
- 全部 `extra="forbid"`:模型或前端多传的字段不能混进可信对象。
"""

from __future__ import annotations

import math
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

#: 中国境内大致范围(GCJ-02),用于挡住顺序写反/明显越界的坐标
CHINA_LNG_MIN, CHINA_LNG_MAX = 73.0, 136.0
CHINA_LAT_MIN, CHINA_LAT_MAX = 3.0, 54.0

TravelMode = Literal["walking", "driving", "transit"]


class Coordinate(BaseModel):
    """GCJ-02 坐标(经度在前)。"""

    model_config = ConfigDict(extra="forbid")

    lng: float
    lat: float

    @field_validator("lng", "lat")
    @classmethod
    def _finite(cls, value: float) -> float:
        if not math.isfinite(float(value)):
            raise ValueError("坐标必须是有限数值")
        return float(value)

    @model_validator(mode="after")
    def _in_china(self) -> "Coordinate":
        if not (CHINA_LNG_MIN <= self.lng <= CHINA_LNG_MAX):
            raise ValueError(
                f"经度 {self.lng} 超出中国范围 [{CHINA_LNG_MIN}, {CHINA_LNG_MAX}];"
                "请确认是「经度,纬度」而不是颠倒的顺序"
            )
        if not (CHINA_LAT_MIN <= self.lat <= CHINA_LAT_MAX):
            raise ValueError(
                f"纬度 {self.lat} 超出中国范围 [{CHINA_LAT_MIN}, {CHINA_LAT_MAX}];"
                "请确认是「经度,纬度」而不是颠倒的顺序"
            )
        return self

    def to_amap_string(self) -> str:
        """高德要求的 `经度,纬度`,六位小数。"""
        return f"{self.lng:.6f},{self.lat:.6f}"


class Place(BaseModel):
    """一个已确认(或作为候选)的地点。"""

    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=1, max_length=160)
    location: Coordinate
    poi_id: str | None = Field(default=None, max_length=64)
    #: 高德**城市区号**(如杭州 0571),公交路线必填;它不等于 adcode
    citycode: str | None = Field(default=None, max_length=16)
    #: 行政区划代码(如杭州 330100)
    adcode: str | None = Field(default=None, max_length=20)
    address: str | None = Field(default=None, max_length=300)
    city: str | None = Field(default=None, max_length=120)


class PlaceSearchRequest(BaseModel):
    """POI 检索输入(路由里用 Query 参数,这里给内部与测试复用)。"""

    model_config = ConfigDict(extra="forbid")

    query: str = Field(min_length=1, max_length=120)
    city: str = Field(min_length=1, max_length=120)
    limit: int = Field(default=5, ge=1, le=10)


class RouteRequest(BaseModel):
    """一次路线规划请求。"""

    model_config = ConfigDict(extra="forbid")

    origin: Place
    destination: Place
    mode: TravelMode = "walking"

    @model_validator(mode="after")
    def _transit_needs_citycode(self) -> "RouteRequest":
        """公交必须有两端真实 citycode:没有就拒绝,绝不传假值。"""
        if self.mode == "transit":
            missing = [
                side
                for side, place in (("起点", self.origin), ("终点", self.destination))
                if not (place.citycode or "").strip()
            ]
            if missing:
                raise ValueError(
                    f"{'、'.join(missing)}缺少 citycode,无法做公交路线规划"
                    "(adcode 不能代替 citycode)"
                )
        return self


class RouteStep(BaseModel):
    """归一化后的一个真实路线步骤。"""

    model_config = ConfigDict(extra="forbid")

    instruction: str = Field(default="", max_length=600)
    distance_m: int | None = Field(default=None, ge=0)
    duration_s: int | None = Field(default=None, ge=0)
    polyline: list[Coordinate] = Field(default_factory=list, max_length=2000)
    #: 公交段才有的线路名,如「地铁1号线」
    transit_line: str | None = Field(default=None, max_length=120)


class RouteOption(BaseModel):
    """一条备选路线。缺失指标为 None,前端显示「—」。"""

    model_config = ConfigDict(extra="forbid")

    distance_m: int | None = Field(default=None, ge=0)
    duration_s: int | None = Field(default=None, ge=0)
    cost_yuan: float | None = Field(default=None, ge=0)
    steps: list[RouteStep] = Field(default_factory=list, max_length=200)
    polyline: list[Coordinate] = Field(default_factory=list, max_length=5000)
    tag: str | None = Field(default=None, max_length=80)


class RouteResponse(BaseModel):
    """前端地图与文字信息共用的一份响应。"""

    model_config = ConfigDict(extra="forbid")

    origin: Place
    destination: Place
    mode: TravelMode
    options: list[RouteOption] = Field(default_factory=list, max_length=5)
    #: 官方高德 URI(仅用于跳转,不保证唤端行为)
    amap_uri: str | None = None
    #: 数据来源标识,便于前端/日志区分真实与降级
    source: str = "amap"
    #: 给用户看的说明(例如「该方案无换乘信息」)
    note: str | None = Field(default=None, max_length=300)


class PlaceCandidateList(BaseModel):
    """候选地点列表(地点不唯一时给用户选,不擅自选第一个)。"""

    model_config = ConfigDict(extra="forbid")

    query: str
    city: str
    candidates: list[Place] = Field(default_factory=list, max_length=10)


class ReverseGeocodeResult(BaseModel):
    """浏览器定位(GCJ-02)反查到的地点信息。"""

    model_config = ConfigDict(extra="forbid")

    location: Coordinate
    name: str = ""
    address: str | None = None
    citycode: str | None = None
    adcode: str | None = None
    city: str | None = None


def schema_examples() -> dict[str, Any]:
    """给接口文档用的示例(明确标注是格式演示,不是核实过的坐标)。"""
    return {
        "mode": "walking",
        "origin": {"name": "示例起点", "location": {"lng": 120.149, "lat": 30.245}},
        "destination": {"name": "示例终点", "location": {"lng": 120.211, "lat": 30.293}},
    }
