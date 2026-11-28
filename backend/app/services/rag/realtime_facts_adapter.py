"""实时事实适配(任务书《RAG》§9.2 / §9.3)。

核心原则:**按事实字段**而不是"全文一刀切"地决定谁权威。

- 天气/温度/评分/电话/营业时间/路线距离 → 现有高德工具;
- 历史/文化背景 → 审核过的知识库;
- 个性化预算/偏好 → 用户当前明确要求 > 已授权画像。

本模块**不重写**任何天气/POI API,只产出"应该调用哪个工具"的提示,
并负责把工具结果与静态证据合并时保留字段级优先级。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Optional, Sequence

#: 实时字段关键词 → 建议调用的工具
_REALTIME_FIELDS: dict[str, tuple[str, ...]] = {
    "weather": (
        "天气", "气温", "温度", "下雨", "下雪", "风力", "湿度",
        "weather", "temperature", "rain", "snow", "wind", "humidity",
    ),
    "poi": (
        "评分", "人均", "多少钱", "价格", "票价", "电话", "营业", "开门", "关门",
        "地址", "在哪", "距离", "怎么走", "路线",
        "rating", "price", "cost", "phone", "open", "hours", "address", "distance", "route",
    ),
}

#: 字段级权威:这些字段只能由实时工具提供,静态知识不得覆盖
_REALTIME_ONLY_FIELDS = frozenset(
    {
        "temperature",
        "weather",
        "rating",
        "cost",
        "price",
        "telephone",
        "opening_hours",
        "distance_km",
        "duration_minutes",
    }
)


@dataclass(frozen=True)
class RealtimeFacts:
    """一次问答里已核验的实时事实(按字段)。"""

    fields: dict[str, Any] = field(default_factory=dict)
    tools_used: tuple[str, ...] = ()
    #: 工具没提供的字段会进这里(明确 unknown,而不是留空让人猜)
    unknown_fields: tuple[str, ...] = ()

    def to_payload(self) -> dict[str, Any]:
        return {
            "fields": dict(self.fields),
            "tools_used": list(self.tools_used),
            "unknown_fields": list(self.unknown_fields),
        }


def is_realtime_fact_query(text_or_analysis: Any) -> bool:
    """判断问题是否需要实时事实(天气/价格/评分/电话/营业/路线)。"""
    text = getattr(text_or_analysis, "text", None)
    if text is None:
        text = str(text_or_analysis or "")
    lowered = str(text).casefold()
    if not lowered:
        return False
    return any(
        keyword.casefold() in lowered
        for keywords in _REALTIME_FIELDS.values()
        for keyword in keywords
    )


def get_factual_tool_hint(analysis: Any) -> list[dict[str, Any]]:
    """返回建议调用的现有工具(只给名字与参数候选,不执行)。"""
    text = str(getattr(analysis, "text", "") or "").casefold()
    cities = list(getattr(analysis, "explicit_city_names", ()) or [])
    city_names = cities or [
        str(code) for code in (getattr(analysis, "soft_adcodes", ()) or [])
    ]

    hints: list[dict[str, Any]] = []

    if any(keyword.casefold() in text for keyword in _REALTIME_FIELDS["weather"]):
        hints.append({"tool": "get_weather", "city_names": city_names})

    if any(keyword.casefold() in text for keyword in _REALTIME_FIELDS["poi"]):
        # 评分/价格类问题通常落在景点或餐厅上,两个都提示,由模型选择
        hints.append({"tool": "search_attractions", "city_names": city_names})
        hints.append({"tool": "search_food", "city_names": city_names})

    return hints


def merge_verified_tool_results(
    evidence_fields: dict[str, Any],
    tool_results: Sequence[dict[str, Any]],
    *,
    tools_used: Sequence[str] = (),
) -> RealtimeFacts:
    """把工具结果按**字段**合并进事实集。

    规则:
    - 实时字段(温度/评分/电话/营业时间…)只接受工具值,静态证据里的同名字段被丢弃;
    - 工具没给 = unknown,**不**用别的来源补;
    - 非实时字段(历史/文化)保留静态证据。
    """
    merged: dict[str, Any] = {
        key: value
        for key, value in (evidence_fields or {}).items()
        if key not in _REALTIME_ONLY_FIELDS
    }
    unknown: list[str] = []

    for result in tool_results or []:
        if not isinstance(result, dict):
            continue
        for key, value in result.items():
            if key not in _REALTIME_ONLY_FIELDS:
                continue
            if value is None or value == "":
                unknown.append(key)
                continue
            merged[key] = value

    return RealtimeFacts(
        fields=merged,
        tools_used=tuple(tools_used),
        unknown_fields=tuple(sorted(set(unknown))),
    )


def get_route_facts(*args: Any, **kwargs: Any) -> Optional[dict[str, Any]]:
    """路线事实:**本轮预留**,不返回任何路程/时间(不编造)。

    未来接入高德路线服务后在``services/navigation/route_service.py`` 实现,
    这里只保留接口位置。
    """
    return None


__all__ = [
    "RealtimeFacts",
    "get_factual_tool_hint",
    "get_route_facts",
    "is_realtime_fact_query",
    "merge_verified_tool_results",
]
