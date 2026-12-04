"""Agent 的四个核心工具(§29 / §30 + 任务书 §3.3)。

铁律:
1. 工具只做"校验参数 + 复用 service + 返回结构化真实数据",绝不重写天气/景点/餐厅逻辑;
2. **城市是软上下文**(任务书 §0.1 / §3.3):会话标签只用于理解用户可能关注的目的地,
   **不是**查询白名单。用户明确问到的任何受支持中国城市都能查;
   未明确城市且只有一个标签时才用标签作默认;多个可能城市要求澄清;
3. `user_id` 只能来自服务端 context,工具 JSON Schema 里没有 user_id,
   模型就算硬传也会被参数白名单丢掉(§43.1 / §43.2);
4. `execute_tool` 是白名单 dispatcher,禁止 eval(§30.6 / §43.3)。

统一返回信封(便于 Agent 循环与 Activity 判断):
    {"ok": True,  "data": {...}, "error": None}
    {"ok": False, "data": None,  "error": "受控错误说明",
     "error_code": "CITY_REQUIRED" | "CITY_AMBIGUOUS" | "CITY_UNKNOWN" | ...,
     "candidates": [...]}

v0.3.1(契约 §8):工具的**名称与参数名不变**;英文 locale 下补 bilingual 字段,
英文搜索关键词先解析成中文再查高德。
"""

import logging
from collections.abc import Mapping, Sequence
from typing import Any, Optional

from sqlalchemy.exc import SQLAlchemyError

from app.core.config import get_settings
from app.core.errors import AppError
from app.core.locale import DEFAULT_LOCALE, LOCALE_EN_US
from app.services import (
    attraction_service,
    city_catalog_service,
    entity_localization_service,
    food_service,
    preference_service,
    query_translation_service,
    weather_service,
)
from app.services import navigation_service
from app.services.documents import generation_service
from app.services.documents.contracts import DocumentError, GenerationRequest, build_safe_tool_result
from app.services.amap_client import AmapError
from app.services.deepseek_client import DeepSeekError

logger = logging.getLogger(__name__)

TOOL_GET_USER_PREFERENCES = "get_user_preferences"
TOOL_GET_WEATHER = "get_weather"
TOOL_SEARCH_ATTRACTIONS = "search_attractions"
TOOL_SEARCH_FOOD = "search_food"
#: 任务书《RAG》§10.2:检索本地知识库 / 授权网页
TOOL_SEARCH_TRAVEL_KNOWLEDGE = "search_travel_knowledge"
#: 任务书《高德地图导航与路线规划》§5.1:真实路线规划
TOOL_PLAN_NAVIGATION = "plan_navigation"
#: 任务书 v0.3.5 §4.5:Word / PPT 文档生成
TOOL_CREATE_TRAVEL_DOCX = "create_travel_docx"
TOOL_CREATE_TRAVEL_PPTX = "create_travel_pptx"
DOCUMENT_TOOL_NAMES: tuple[str, ...] = (TOOL_CREATE_TRAVEL_DOCX, TOOL_CREATE_TRAVEL_PPTX)

#: 注册给模型的工具(原四个 + RAG 检索)
AGENT_TOOL_NAMES = (
    TOOL_GET_USER_PREFERENCES,
    TOOL_GET_WEATHER,
    TOOL_SEARCH_ATTRACTIONS,
    TOOL_SEARCH_FOOD,
    TOOL_SEARCH_TRAVEL_KNOWLEDGE,
    TOOL_PLAN_NAVIGATION,
    TOOL_CREATE_TRAVEL_DOCX,
    TOOL_CREATE_TRAVEL_PPTX,
)

#: 给 Agent 不需要一次返回几十条 POI(§29.3 / §29.4)
ATTRACTION_PAGE_SIZE = 10
FOOD_PAGE_SIZE = 10

#: 城市解析的稳定错误码(任务书 §3.3)
ERROR_CITY_REQUIRED = "CITY_REQUIRED"
ERROR_CITY_AMBIGUOUS = "CITY_AMBIGUOUS"
ERROR_CITY_UNKNOWN = "CITY_UNKNOWN"

#: 导航工具的稳定错误码(任务书《高德地图导航与路线规划》§5.1)
ERROR_NAVIGATION_DISABLED = navigation_service.ERROR_NAVIGATION_DISABLED
ERROR_PLACE_REQUIRED = navigation_service.ERROR_PLACE_REQUIRED
ERROR_PLACE_NOT_FOUND = navigation_service.ERROR_PLACE_NOT_FOUND
ERROR_PLACE_AMBIGUOUS = navigation_service.ERROR_PLACE_AMBIGUOUS
ERROR_NAVIGATION_CITY_REQUIRED = navigation_service.ERROR_CITY_REQUIRED
ERROR_NAVIGATION_UNAVAILABLE = navigation_service.ERROR_AMAP_UNAVAILABLE

#: RAG 检索工具的稳定错误码(任务书《RAG》§10.2)
ERROR_KNOWLEDGE_QUERY_INVALID = "KNOWLEDGE_QUERY_INVALID"
ERROR_KNOWLEDGE_DISABLED = "KNOWLEDGE_DISABLED"
ERROR_KNOWLEDGE_UNAVAILABLE = "KNOWLEDGE_UNAVAILABLE"
ERROR_KNOWLEDGE_LIMIT = "KNOWLEDGE_SEARCH_LIMIT"

UNKNOWN_TOOL_MESSAGE = "未知工具:{name}"
TOOL_FAILED_MESSAGE = "工具 {name} 执行失败"
INVALID_ARGUMENTS_MESSAGE = "工具参数不是合法的 JSON 对象"
PREFERENCES_FAILED_MESSAGE = "偏好读取失败"
WEATHER_FAILED_MESSAGE = "天气查询失败"
ATTRACTION_FAILED_MESSAGE = "景点查询失败"
FOOD_FAILED_MESSAGE = "美食查询失败"
KEYWORD_UNRECOGNIZED_MESSAGE = "无法可靠识别该搜索词,请换一个中文或英文关键词"

#: 知识检索的受控说明
KNOWLEDGE_QUERY_INVALID_MESSAGE = "检索词长度不合法(需要 2~500 字)"
KNOWLEDGE_DISABLED_MESSAGE = "知识库检索未启用"
KNOWLEDGE_UNAVAILABLE_MESSAGE = "知识库暂时不可用,未能检索到可验证资料"
KNOWLEDGE_LIMIT_MESSAGE = "本轮已经检索过知识库,请基于已有材料回答"
KNOWLEDGE_EMPTY_MESSAGE = "知识库里没有找到与这个问题相关的资料"

#: 城市没解析出来时的说明(不再有"未选择该城市"的拒绝语义)
CITY_REQUIRED_MESSAGE = "还无法确定要查哪个城市,请告诉用户补充城市名"
CITY_AMBIGUOUS_MESSAGE = "这个城市名对应多个城市,需要用户确认是哪一个"
CITY_UNKNOWN_MESSAGE = "当前目录里没有这个城市,请让用户确认城市名"

#: 每个工具允许模型提供的参数名;多余参数(例如伪造的 user_id)一律丢弃
_TOOL_PARAMETERS: dict[str, tuple[str, ...]] = {
    TOOL_GET_USER_PREFERENCES: (),
    TOOL_GET_WEATHER: ("city_name",),
    TOOL_SEARCH_ATTRACTIONS: ("city_name", "keyword"),
    TOOL_SEARCH_FOOD: ("city_name", "keyword"),
    TOOL_SEARCH_TRAVEL_KNOWLEDGE: ("query", "city_name", "need_latest"),
    TOOL_PLAN_NAVIGATION: (
        "origin",
        "destination",
        "city_name",
        "mode",
        "origin_city",
        "destination_city",
    ),
    # 模型只允许给"文档任务描述"和模板 ID;user_id / 会话 / 路径一律服务端注入
    TOOL_CREATE_TRAVEL_DOCX: ("request_description", "template_id"),
    TOOL_CREATE_TRAVEL_PPTX: ("request_description", "template_id"),
}

#: 知识检索的参数约束(任务书 §10.2)
KNOWLEDGE_QUERY_MIN_CHARS = 2
KNOWLEDGE_QUERY_MAX_CHARS = 500


def _ok(data: Mapping[str, Any]) -> dict[str, Any]:
    return {"ok": True, "data": dict(data), "error": None}


def _fail(
    message: str,
    *,
    error_code: Optional[str] = None,
    candidates: Optional[Sequence[Mapping[str, Any]]] = None,
) -> dict[str, Any]:
    payload: dict[str, Any] = {"ok": False, "data": None, "error": message}
    if error_code:
        payload["error_code"] = error_code
    if candidates:
        payload["candidates"] = [dict(item) for item in candidates]
    return payload


def _clean_str(value: Any) -> Optional[str]:
    if isinstance(value, str):
        cleaned = value.strip()
        return cleaned or None
    return None


def _selected_cities(context: Mapping[str, Any]) -> list[Mapping[str, Any]]:
    cities = context.get("cities") if isinstance(context, Mapping) else None
    return [city for city in cities or [] if isinstance(city, Mapping)]


def _context_locale(context: Mapping[str, Any]) -> str:
    """本次请求的 locale(缺省 zh-CN):只影响展示字段,不影响任何事实字段。"""
    if isinstance(context, Mapping) and isinstance(context.get("locale"), str):
        return context.get("locale") or DEFAULT_LOCALE
    return DEFAULT_LOCALE


def _resolve_city_for_tool(
    context: Mapping[str, Any], city_name: Any
) -> tuple[Optional[city_catalog_service.CityRecord], Optional[dict[str, Any]]]:
    """把工具收到的 city_name 解析成目录里的规范城市(任务书 §3.2 / §3.3)。

    显式城市从**全目录**解析;没给城市时,只有会话只有一个标签才用它作默认。
    返回 ``(city, failure)``,二者恰有一个非空。
    """
    resolution = city_catalog_service.resolve_city(city_name, _selected_cities(context))

    if resolution.resolved:
        return resolution.city, None

    candidates = [c.to_payload() for c in resolution.candidates]

    if resolution.status == "ambiguous":
        return None, _fail(
            CITY_AMBIGUOUS_MESSAGE, error_code=ERROR_CITY_AMBIGUOUS, candidates=candidates
        )
    if resolution.status == "unknown":
        return None, _fail(
            CITY_UNKNOWN_MESSAGE, error_code=ERROR_CITY_UNKNOWN, candidates=candidates
        )
    return None, _fail(CITY_REQUIRED_MESSAGE, error_code=ERROR_CITY_REQUIRED, candidates=candidates)


def _city_payload(city: city_catalog_service.CityRecord) -> dict[str, Any]:
    """给模型的城市信息:中文原名 + adcode + 审核过的英文名(如果有)。"""
    payload: dict[str, Any] = {
        "city_name": city.city_name,
        "adcode": city.adcode,
    }
    if city.province:
        payload["province"] = city.province
    city_name_en = city.city_name_en or entity_localization_service.lookup_city_translation(
        city.city_name
    )
    if city_name_en:
        payload["city_name_en"] = city_name_en
    if city.province_en:
        payload["province_en"] = city.province_en
    return payload


async def _resolve_tool_keyword(
    context: Mapping[str, Any], keyword: str, locale: str
) -> Optional[str]:
    """工具里的关键词同样要落到中文检索词;解析不出来返回 None(受控失败)。"""
    try:
        return await query_translation_service.resolve_search_keyword(
            context.get("db"), keyword, locale
        )
    except AppError:
        return None


async def _localize_attraction_items(
    context: Mapping[str, Any], items: Sequence[Any]
) -> Sequence[Any]:
    """英文 locale 下给模型补 name_en / name_en_source;失败就退回中文(绝不 500)。"""
    locale = _context_locale(context)
    if locale != LOCALE_EN_US or not items:
        return items
    try:
        return await entity_localization_service.localize_attraction_summaries(
            context.get("db"), list(items), locale
        )
    except Exception:  # noqa: BLE001 - 双语化失败不能影响工具结果
        return items


async def _localize_restaurant_items(
    context: Mapping[str, Any], items: Sequence[Any]
) -> Sequence[Any]:
    locale = _context_locale(context)
    if locale != LOCALE_EN_US or not items:
        return items
    try:
        return await entity_localization_service.localize_restaurant_summaries(
            context.get("db"), list(items), locale
        )
    except Exception:  # noqa: BLE001
        return items


async def _localize_featured_food_items(
    context: Mapping[str, Any], items: Sequence[Any]
) -> Sequence[Any]:
    locale = _context_locale(context)
    if locale != LOCALE_EN_US or not items:
        return items
    try:
        return await entity_localization_service.localize_featured_foods(
            context.get("db"), list(items), locale
        )
    except Exception:  # noqa: BLE001
        return items


def build_tool_definitions() -> list[dict[str, Any]]:
    """返回 DeepSeek Tool Calling 需要的 JSON Schema,只注册四个工具(§30.1)。

    城市工具的描述强调"任意受支持城市 + 标签只是默认值 + 多候选需澄清";
    ``city_name`` 改为**可选**(会话只有一个标签时可省略)。
    所有 schema 里都没有 user_id —— 用户身份属于服务端上下文。
    """
    city_param = {
        "type": "string",
        "description": (
            "用户问题里提到的中国城市名(中文或英文均可,如 成都 / Chengdu / 610100)。"
            "用户没明确说城市时可以省略,系统会用会话唯一的城市标签作默认。"
        ),
    }
    city_description = (
        "查询用户提及的任意受支持中国城市;未明确城市时可使用唯一会话城市标签;"
        "多个可能城市需要先澄清。"
    )

    return [
        {
            "type": "function",
            "function": {
                "name": TOOL_GET_USER_PREFERENCES,
                "description": (
                    "读取当前登录用户的旅行偏好(景点偏好、美食偏好、预算、旅行节奏)。"
                    "用户身份由服务端自动识别,本工具不需要任何参数。"
                ),
                "parameters": {"type": "object", "properties": {}},
            },
        },
        {
            "type": "function",
            "function": {
                "name": TOOL_GET_WEATHER,
                "description": f"查询指定城市的实时天气与穿衣建议。{city_description}",
                "parameters": {
                    "type": "object",
                    "properties": {"city_name": city_param},
                    "required": [],
                },
            },
        },
        {
            "type": "function",
            "function": {
                "name": TOOL_SEARCH_ATTRACTIONS,
                "description": (
                    f"查询指定城市的景点事实数据(名称、评分、标签、封面图)。{city_description}"
                    "keyword 为空时返回该城市热门景点,非空时按关键词搜索景点。"
                ),
                "parameters": {
                    "type": "object",
                    "properties": {
                        "city_name": city_param,
                        "keyword": {
                            "type": "string",
                            "description": "可选关键词,如 自然风景 / 博物馆;不需要就省略",
                        },
                    },
                    "required": [],
                },
            },
        },
        {
            "type": "function",
            "function": {
                "name": TOOL_SEARCH_FOOD,
                "description": (
                    f"查询指定城市的美食与餐厅事实数据。{city_description}"
                    "keyword 为空时返回该城市代表性美食,非空时按美食关键词搜索餐厅(如 火锅)。"
                ),
                "parameters": {
                    "type": "object",
                    "properties": {
                        "city_name": city_param,
                        "keyword": {
                            "type": "string",
                            "description": "可选美食关键词,如 火锅 / 小吃;不需要就省略",
                        },
                    },
                    "required": [],
                },
            },
        },
        {
            "type": "function",
            "function": {
                "name": TOOL_SEARCH_TRAVEL_KNOWLEDGE,
                "description": (
                    "检索本地已审核的旅行知识(历史文化、攻略、地方习俗、FAQ)及授权网页资料。"
                    "适用于解释背景与玩法,**不**用于获取实时价格、天气、评分、电话 —— "
                    "那些必须用对应工具。城市只是软上下文,不限制查询其它城市。"
                ),
                "parameters": {
                    "type": "object",
                    "properties": {
                        "query": {
                            "type": "string",
                            "description": "要检索的问题或关键词,2~500 字",
                            "minLength": KNOWLEDGE_QUERY_MIN_CHARS,
                            "maxLength": KNOWLEDGE_QUERY_MAX_CHARS,
                        },
                        "city_name": {
                            "type": "string",
                            "description": "可选的明确城市名(中文或英文),省略则按问题内容判断",
                        },
                        "need_latest": {
                            "type": "boolean",
                            "description": "是否优先查询最新公开资料(政策/公告类问题用)",
                        },
                    },
                    "required": ["query"],
                    "additionalProperties": False,
                },
            },
        },
        {
            "type": "function",
            "function": {
                "name": TOOL_PLAN_NAVIGATION,
                "description": (
                    "根据用户确认的起终点和交通方式规划**真实**高德路线。"
                    "返回真实距离、耗时、步骤和站内地图链接。"
                    "地点不明确时让用户选择,绝不编造路程、时长或地图地址。"
                    "用户没说出行方式时默认 walking。"
                ),
                "parameters": {
                    "type": "object",
                    "properties": {
                        "origin": {
                            "type": "string",
                            "description": "起点地点名称,如 杭州东站",
                        },
                        "destination": {
                            "type": "string",
                            "description": "终点地点名称,如 西湖",
                        },
                        "city_name": {
                            "type": "string",
                            "description": "可选:两端同城时的城市名;省略则用会话绑定的唯一城市",
                        },
                        "origin_city": {
                            "type": "string",
                            "description": "可选:跨城时起点城市",
                        },
                        "destination_city": {
                            "type": "string",
                            "description": "可选:跨城时终点城市",
                        },
                        "mode": {
                            "type": "string",
                            "enum": ["walking", "driving", "transit"],
                            "description": "出行方式:步行 / 驾车 / 公交",
                        },
                    },
                    "required": ["origin", "destination"],
                    "additionalProperties": False,
                },
            },
        },
        *(
            [
                build_document_tool_definition("docx"),
                build_document_tool_definition("pptx"),
            ]
            if document_tools_enabled()
            else []
        ),
    ]

#: 文档工具的稳定错误码
ERROR_DOCUMENT_DISABLED = "DOCUMENT_DISABLED"
ERROR_DOCUMENT_FAILED = "DOCUMENT_FAILED"

DOCUMENT_DISABLED_MESSAGE = "文档导出功能当前未启用"
DOCUMENT_FAILED_MESSAGE = "文档生成失败,请稍后再试"


def document_tools_enabled(settings: Any = None) -> bool:
    """文档工具只在 `DOCUMENT_EXPORT_ENABLED=true` 时注册/可执行。"""
    settings = settings or get_settings()
    return bool(getattr(settings, "document_export_enabled", False))


def enabled_tool_names(settings: Any = None) -> tuple[str, ...]:
    """当前允许注册给模型的工具名(文档工具按开关过滤)。"""
    names = [name for name in AGENT_TOOL_NAMES if name not in DOCUMENT_TOOL_NAMES]
    if document_tools_enabled(settings):
        names.extend(DOCUMENT_TOOL_NAMES)
    return tuple(names)


def build_document_tool_definition(doc_format: str) -> dict[str, Any]:
    """文档工具的 JSON Schema:只接收任务描述与模板 ID。"""
    fmt = "docx" if doc_format == "docx" else "pptx"
    name = TOOL_CREATE_TRAVEL_DOCX if fmt == "docx" else TOOL_CREATE_TRAVEL_PPTX
    label = "Word(.docx)" if fmt == "docx" else "PowerPoint(.pptx)"
    return {
        "type": "function",
        "function": {
            "name": name,
            "description": (
                f"根据本次会话已确认的行程,生成可下载的 {label} 旅游攻略文档。"
                "只在用户明确要文件时调用;城市与天数由服务端从上下文解析,"
                "你不要编造日期、票价或开放时间,也不要在回答里输出任何文件路径或链接。"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "request_description": {
                        "type": "string",
                        "description": "用户对文档的要求原文(例如:把刚才的成都三日游生成 Word)",
                        "minLength": 2,
                        "maxLength": 500,
                    },
                    "template_id": {
                        "type": "string",
                        "description": "可选模板 ID,省略则用默认模板",
                    },
                },
                "required": ["request_description"],
                "additionalProperties": False,
            },
        },
    }


def _document_idempotency_key(context: Mapping[str, Any], doc_format: str, description: str) -> str:
    """同一用户消息 + 格式 + 任务描述幂等;不同轮次绝不复用旧文件(任务书 §2.3)。

    ``request_message_id`` 由后端可信上下文注入(不允许模型 Tool 参数覆盖),
    缺省/非法时抛 ``DocumentError``,禁止退回旧的跨消息幂等规则。
    """
    import hashlib

    message_id = context.get("request_message_id")
    if type(message_id) is not int or message_id <= 0:
        raise DocumentError(ERROR_DOCUMENT_FAILED, "当前消息标识缺失,无法安全生成文档")

    seed = "|".join(
        [
            str(context.get("user_id") or ""),
            str(context.get("conversation_id") or ""),
            str(message_id),
            doc_format,
            (description or "").strip()[:200],
        ]
    )
    return hashlib.sha256(seed.encode("utf-8")).hexdigest()[:48]


async def _create_document_tool(
    context: Mapping[str, Any],
    doc_format: str,
    request_description: Optional[str],
    template_id: Optional[str] = None,
) -> dict[str, Any]:
    """两个文档工具的共同实现:校验 → 统一走 generation_service。"""
    if not document_tools_enabled():
        return _fail(DOCUMENT_DISABLED_MESSAGE, error_code=ERROR_DOCUMENT_DISABLED)

    description = _clean_str(request_description)
    if not description:
        return _fail("请说明要生成什么文档", error_code=navigation_service.ERROR_PLACE_REQUIRED)

    db = context.get("db")
    user_id = context.get("user_id")
    conversation_id = context.get("conversation_id")
    if db is None or user_id is None or conversation_id is None:
        return _fail(DOCUMENT_FAILED_MESSAGE, error_code=ERROR_DOCUMENT_FAILED)

    try:
        message_id = context.get("request_message_id")
        if type(message_id) is not int or message_id <= 0:
            return _fail("当前消息标识缺失,无法安全生成文档", error_code=ERROR_DOCUMENT_FAILED)

        key = _document_idempotency_key(context, doc_format, description)
        request = GenerationRequest(
            user_id=int(user_id),
            conversation_id=int(conversation_id),
            request_text=description,
            doc_format=doc_format,  # type: ignore[arg-type]
            locale=_context_locale(context),
            template_id=_clean_str(template_id),
            request_message_id=message_id,
            idempotency_key=key,
        )
        outcome = await generation_service.generate_document_async(db, request)
    except DocumentError as exc:
        return _fail(exc.message, error_code=exc.code)
    except Exception:  # noqa: BLE001 - 文档失败不能中断整轮工具循环
        logger.exception("document tool execution failed")
        return _fail(DOCUMENT_FAILED_MESSAGE, error_code=ERROR_DOCUMENT_FAILED)

    artifact = outcome.artifact
    if outcome.status == "ready" and artifact is not None:
        # build_safe_tool_result 返回的是**裸 data**,这里必须包成工具统一信封,
        # 否则 build_activity 会因为缺少 ok 而把成功记成失败。
        data = build_safe_tool_result(
            status="ready",
            document_id=artifact.id,
            job_id=artifact.job_id,
            filename=artifact.filename,
            doc_format=artifact.format,
            size_bytes=artifact.size_bytes,
            created_at=artifact.created_at,
            expires_at=artifact.expires_at,
        )
        # 记录到 context,供 agent_service 回传前端
        if isinstance(context, dict):
            context.setdefault("_document_artifacts", []).append(artifact.model_dump(mode="json"))
        return _ok(data)

    if outcome.missing_fields:
        data = build_safe_tool_result(
            status="needs_clarification",
            error_code=outcome.error_code,
            message=outcome.message,
            missing_fields=outcome.missing_fields,
        )
        payload = _fail(
            outcome.message or "需要先明确城市和天数",
            error_code=outcome.error_code or ERROR_DOCUMENT_FAILED,
        )
        payload["data"] = data
        return payload

    return _fail(
        outcome.message or DOCUMENT_FAILED_MESSAGE,
        error_code=outcome.error_code or ERROR_DOCUMENT_FAILED,
    )


async def create_travel_docx_tool(
    context: Mapping[str, Any],
    request_description: Optional[str] = None,
    template_id: Optional[str] = None,
) -> dict[str, Any]:
    """生成 Word 文档(v0.3.5 §4.5)。"""
    return await _create_document_tool(context, "docx", request_description, template_id)


async def create_travel_pptx_tool(
    context: Mapping[str, Any],
    request_description: Optional[str] = None,
    template_id: Optional[str] = None,
) -> dict[str, Any]:
    """生成 PPT 文档(v0.3.5 §4.5)。"""
    return await _create_document_tool(context, "pptx", request_description, template_id)


def extract_document_artifacts(tool_results: Any) -> list[dict[str, Any]]:
    """只取**真实成功且 DB-ready** 的 artifact;去重并最多 2 份。"""
    artifacts: list[dict[str, Any]] = []
    seen: set[str] = set()
    for item in tool_results or []:
        if not isinstance(item, Mapping):
            continue
        # 只认"真的成功"的信封
        if item.get("ok") is False:
            continue
        data = item.get("data")
        if not isinstance(data, Mapping):
            continue
        if data.get("status") != "ready":
            continue
        artifact = data.get("artifact")
        if not isinstance(artifact, Mapping):
            continue
        document_id = str(artifact.get("id") or "")
        if not document_id or document_id in seen:
            continue
        seen.add(document_id)
        artifacts.append(dict(artifact))
        if len(artifacts) >= 2:
            break
    return artifacts


#: 导航工具的城市缺失文案(与其它工具区分:这里只是"软上下文"没给城市)
NAVIGATION_CITY_REQUIRED_MESSAGE = "请说明城市,或先在会话里绑定一个城市再规划路线"


async def plan_navigation_tool(
    context: Mapping[str, Any],
    origin: Optional[str] = None,
    destination: Optional[str] = None,
    city_name: Optional[str] = None,
    mode: Optional[str] = None,
    origin_city: Optional[str] = None,
    destination_city: Optional[str] = None,
) -> dict[str, Any]:
    """规划真实高德路线(任务书《高德地图导航与路线规划》§5.1)。

    城市规则:**本轮明确给的城市优先**(不限制在本地城市目录内,高德自己能查);
    没给时才用会话绑定的唯一城市;多城市或没城市就要求用户确认,**绝不猜**。
    """
    if not navigation_service.navigation_enabled():
        return _fail(
            navigation_service.MESSAGES[navigation_service.ERROR_NAVIGATION_DISABLED],
            error_code=ERROR_NAVIGATION_DISABLED,
        )

    origin_text = _clean_str(origin)
    destination_text = _clean_str(destination)
    if not origin_text or not destination_text:
        return _fail(
            navigation_service.MESSAGES[navigation_service.ERROR_PLACE_REQUIRED],
            error_code=ERROR_PLACE_REQUIRED,
        )

    explicit_city = _clean_str(city_name)
    if explicit_city:
        city = explicit_city
    else:
        resolved, failure = _resolve_city_for_tool(context, None)
        if failure is not None or resolved is None:
            return _fail(
                NAVIGATION_CITY_REQUIRED_MESSAGE,
                error_code=ERROR_NAVIGATION_CITY_REQUIRED,
                candidates=(failure or {}).get("candidates"),
            )
        city = resolved.city_name

    cleaned_mode = (_clean_str(mode) or "walking").lower()
    if cleaned_mode not in ("walking", "driving", "transit"):
        cleaned_mode = "walking"

    return await navigation_service.plan_agent_route(
        origin_text,
        destination_text,
        city,
        cleaned_mode,
        origin_city=_clean_str(origin_city),
        destination_city=_clean_str(destination_city),
    )


async def get_user_preferences_tool(context: Mapping[str, Any]) -> dict[str, Any]:
    """读取用户偏好(§29.1):user_id 由服务端注入,模型无法决定。"""
    db = context.get("db")
    user_id = context.get("user_id")
    if db is None or user_id is None:
        return _fail(PREFERENCES_FAILED_MESSAGE)

    try:
        preference = preference_service.get_preferences_by_user_id(db, user_id)
    except SQLAlchemyError:
        return _fail(PREFERENCES_FAILED_MESSAGE)

    if preference is None:
        # 新用户没有偏好记录:如实返回空结构,不伪造任何偏好
        return _ok(
            {
                "attraction_preferences": [],
                "food_preferences": [],
                "budget": None,
                "travel_pace": None,
            }
        )
    return _ok(
        {
            "attraction_preferences": list(preference.attraction_preferences or []),
            "food_preferences": list(preference.food_preferences or []),
            "budget": preference.budget,
            "travel_pace": preference.travel_pace,
        }
    )


async def get_weather_tool(context: Mapping[str, Any], city_name: Optional[str] = None) -> dict[str, Any]:
    """查询任意受支持城市的实时天气,数据来自 v0.2 的 weather_service。"""
    city, failure = _resolve_city_for_tool(context, city_name)
    if city is None:
        return failure or _fail(CITY_REQUIRED_MESSAGE, error_code=ERROR_CITY_REQUIRED)

    try:
        weather = await weather_service.get_city_weather(city.adcode)
    except AmapError:
        return _fail(WEATHER_FAILED_MESSAGE)

    payload = _city_payload(city)
    payload.update(weather.model_dump(mode="json"))
    payload["city_name"] = city.city_name
    payload["adcode"] = city.adcode
    return _ok(payload)


async def search_attractions_tool(
    context: Mapping[str, Any], city_name: Optional[str] = None, keyword: Optional[str] = None
) -> dict[str, Any]:
    """查询指定城市的景点:keyword 为空走默认 Top 10,非空走搜索。"""
    city, failure = _resolve_city_for_tool(context, city_name)
    if city is None:
        return failure or _fail(CITY_REQUIRED_MESSAGE, error_code=ERROR_CITY_REQUIRED)

    locale = _context_locale(context)
    safe_keyword = _clean_str(keyword)
    resolved_keyword: Optional[str] = None
    if safe_keyword:
        # 英文关键词先转成中文再查高德(解析不出来就是受控失败,不丢关键字)
        resolved_keyword = await _resolve_tool_keyword(context, safe_keyword, locale)
        if not resolved_keyword:
            return _fail(KEYWORD_UNRECOGNIZED_MESSAGE)

    try:
        if resolved_keyword:
            paged = await attraction_service.search_attractions(
                city_name=city.city_name,
                adcode=city.adcode,
                keyword=resolved_keyword,
                page=1,
                page_size=ATTRACTION_PAGE_SIZE,
            )
        else:
            paged = await attraction_service.get_featured_attractions(
                city_name=city.city_name, adcode=city.adcode
            )
    except AmapError:
        return _fail(ATTRACTION_FAILED_MESSAGE)

    items = await _localize_attraction_items(context, paged.items)
    payload = _city_payload(city)
    payload.update(
        {
            "keyword": resolved_keyword,
            "items": [item.model_dump(mode="json") for item in items],
            "total": paged.total,
            "has_more": paged.has_more,
        }
    )
    return _ok(payload)


async def search_food_tool(
    context: Mapping[str, Any], city_name: Optional[str] = None, keyword: Optional[str] = None
) -> dict[str, Any]:
    """查询指定城市的美食 / 餐厅,数据来自 v0.2 的 food_service。"""
    city, failure = _resolve_city_for_tool(context, city_name)
    if city is None:
        return failure or _fail(CITY_REQUIRED_MESSAGE, error_code=ERROR_CITY_REQUIRED)

    locale = _context_locale(context)
    safe_keyword = _clean_str(keyword)
    resolved_keyword: Optional[str] = None
    if safe_keyword:
        resolved_keyword = await _resolve_tool_keyword(context, safe_keyword, locale)
        if not resolved_keyword:
            return _fail(KEYWORD_UNRECOGNIZED_MESSAGE)

    try:
        if resolved_keyword:
            paged = await food_service.search_food_restaurants(
                city_name=city.city_name,
                keyword=resolved_keyword,
                page=1,
                page_size=FOOD_PAGE_SIZE,
                adcode=city.adcode,
            )
            localized = await _localize_restaurant_items(context, paged.items)
            items = [item.model_dump(mode="json") for item in localized]
            total: Optional[int] = paged.total
            has_more: Optional[bool] = paged.has_more
            mode = "restaurants"
        else:
            featured = await food_service.get_featured_foods(
                city_name=city.city_name, adcode=city.adcode
            )
            localized_foods = await _localize_featured_food_items(context, featured.items)
            items = [item.model_dump(mode="json") for item in localized_foods]
            total = len(items)
            has_more = False
            mode = "featured"
    except (AmapError, DeepSeekError, SQLAlchemyError):
        return _fail(FOOD_FAILED_MESSAGE)

    payload = _city_payload(city)
    payload.update(
        {
            "keyword": resolved_keyword,
            "mode": mode,
            "items": items,
            "total": total,
            "has_more": has_more,
        }
    )
    return _ok(payload)


async def search_travel_knowledge_tool(
    context: Mapping[str, Any],
    query: Optional[str] = None,
    city_name: Optional[str] = None,
    need_latest: Any = False,
) -> dict[str, Any]:
    """检索本地知识库(任务书《RAG》§10.2)。

    - query 长度 2~500,超限给受控错误;
    - 每轮最多 ``RAG_MAX_TOOL_SEARCHES_PER_TURN`` 次,同参数直接复用结果;
    - RAG 关闭 / 依赖缺失 / 检索异常都返回受控错误,**绝不编造引用**;
    - 检索成功但没有命中时返回 `ok=True + evidence=[] + status=empty`
      (让上层显示"没找到可验证资料",而不是假装查到)。
    """
    from app.core.config import get_settings

    text = _clean_str(query)
    if not text or not (KNOWLEDGE_QUERY_MIN_CHARS <= len(text) <= KNOWLEDGE_QUERY_MAX_CHARS):
        return _fail(
            KNOWLEDGE_QUERY_INVALID_MESSAGE, error_code=ERROR_KNOWLEDGE_QUERY_INVALID
        )

    db = context.get("db")
    user_id = context.get("user_id")
    if db is None or user_id is None:
        return _fail(
            KNOWLEDGE_UNAVAILABLE_MESSAGE, error_code=ERROR_KNOWLEDGE_UNAVAILABLE
        )

    settings = get_settings()
    if not bool(getattr(settings, "rag_enabled", False)):
        return _fail(KNOWLEDGE_DISABLED_MESSAGE, error_code=ERROR_KNOWLEDGE_DISABLED)

    # --- 每轮次数上限 + 同参数复用(避免重复 embedding / 联网费用)---
    state = context.get("_rag_state")
    if not isinstance(state, dict):
        state = {"count": 0, "cache": {}}
        try:
            context["_rag_state"] = state  # type: ignore[index]
        except Exception:  # noqa: BLE001 - 只读 Mapping 时退化为不缓存
            pass

    cache: dict[Any, dict[str, Any]] = state.setdefault("cache", {})
    cache_key = (text, _clean_str(city_name) or "", bool(need_latest))
    if cache_key in cache:
        return cache[cache_key]

    limit = int(getattr(settings, "rag_max_tool_searches_per_turn", 1) or 1)
    if int(state.get("count", 0)) >= max(1, limit):
        return _fail(KNOWLEDGE_LIMIT_MESSAGE, error_code=ERROR_KNOWLEDGE_LIMIT)
    state["count"] = int(state.get("count", 0)) + 1

    # --- 懒加载 embedding / 向量库;没装 RAG 依赖时按"不可用"降级 ---
    embedding = None
    vectors = None
    index_version: Optional[str] = None

    # 用户级联网开关:只有"服务端允许 + 用户开启"才允许发外部检索请求
    snapshot = context.get("feature_snapshot") if isinstance(context, Mapping) else None
    web_allowed = (
        bool(getattr(snapshot, "web_effective", False)) if snapshot is not None else False
    )

    try:
        from app.services.rag.embedding_provider import get_embedding_provider
        from app.services.rag.vector_store import get_vector_store

        embedding = get_embedding_provider(settings)
        vectors = get_vector_store(settings)
        index_version = str(getattr(embedding, "version", "") or "") or None
        vectors.ensure_collection(int(getattr(embedding, "dim", 1024) or 1024))
    except Exception:  # noqa: BLE001 - 依赖缺失/模型不可用时退回纯 BM25
        embedding = None
        vectors = None

    try:
        from app.services.rag import retrieval_service

        outcome = await retrieval_service.retrieve_all(
            text,
            db,
            user_id=int(user_id),
            conversation_cities=_selected_cities(context),
            conversation_id=context.get("conversation_id"),
            locale=_context_locale(context),
            settings=settings,
            embedding=embedding,
            vectors=vectors,
            index_version=index_version,
            # 用户关闭联网时,即使模型传 need_latest=true 也不允许发外部请求
            allow_web=bool(need_latest) and web_allowed,
            max_chars=int(getattr(settings, "rag_max_evidence_chars", 6000) or 6000),
        )
    except Exception:  # noqa: BLE001 - 检索异常不能中断整轮工具循环
        return _fail(
            KNOWLEDGE_UNAVAILABLE_MESSAGE, error_code=ERROR_KNOWLEDGE_UNAVAILABLE
        )

    bundle = outcome.bundle
    evidence = [item.to_payload() for item in bundle.items]

    payload = {
        "evidence": evidence,
        "status": bundle.status,
        "searched": bundle.searched,
        "warnings": list(bundle.warnings),
        "has_realtime_facts": bundle.has_realtime_facts,
    }

    if outcome.analysis is not None:
        payload["analysis"] = {
            "intent": getattr(outcome.analysis, "intent", ""),
            "explicit_adcodes": list(getattr(outcome.analysis, "explicit_adcodes", ()) or ()),
        }

    if outcome.tool_hints:
        # 只是"建议调用哪个工具",不代执行
        payload["suggested_tools"] = [dict(hint) for hint in outcome.tool_hints]

    if bundle.status == STATUS_DISABLED:
        return _fail(KNOWLEDGE_DISABLED_MESSAGE, error_code=ERROR_KNOWLEDGE_DISABLED)

    result = _ok(payload)
    cache[cache_key] = result
    return result


#: 与 retrieval_service 的状态常量保持一致(避免循环导入)
STATUS_DISABLED = "disabled"


async def execute_tool(
    name: Any, arguments: Optional[Mapping[str, Any]], context: Mapping[str, Any]
) -> dict[str, Any]:
    """白名单 dispatcher(§30.6):按 name 找到工具函数并执行,绝不 eval。

    - 未知 name -> 受控错误;
    - arguments 为 None(模型给了坏 JSON)-> 受控错误;
    - 只把白名单里的参数名透传给工具函数,模型伪造的 user_id 等一律丢弃;
    - 城市缺席不再在此处拦截:交给工具按"软上下文"规则解析(任务书 §3.3);
    - 任何工具异常都被兜住,这一轮的其它 tool_call 不受影响(§33)。
    """
    tool_name = _clean_str(name) or ""
    if tool_name not in _TOOL_PARAMETERS:
        return _fail(UNKNOWN_TOOL_MESSAGE.format(name=tool_name or "unknown"))

    if arguments is None:
        return _fail(INVALID_ARGUMENTS_MESSAGE)
    if not isinstance(arguments, Mapping):
        return _fail(INVALID_ARGUMENTS_MESSAGE)

    # 文档工具关闭时按"禁用"拒绝,而不是让模型看到"未知工具"
    if tool_name in DOCUMENT_TOOL_NAMES and not document_tools_enabled():
        return _fail(DOCUMENT_DISABLED_MESSAGE, error_code=ERROR_DOCUMENT_DISABLED)

    allowed = _TOOL_PARAMETERS[tool_name]
    kwargs = {key: arguments[key] for key in allowed if key in arguments}

    try:
        if tool_name == TOOL_GET_USER_PREFERENCES:
            return await get_user_preferences_tool(context)
        if tool_name == TOOL_GET_WEATHER:
            return await get_weather_tool(context, **kwargs)
        if tool_name == TOOL_SEARCH_ATTRACTIONS:
            return await search_attractions_tool(context, **kwargs)
        if tool_name == TOOL_SEARCH_FOOD:
            return await search_food_tool(context, **kwargs)
        if tool_name == TOOL_SEARCH_TRAVEL_KNOWLEDGE:
            return await search_travel_knowledge_tool(context, **kwargs)
        if tool_name == TOOL_PLAN_NAVIGATION:
            return await plan_navigation_tool(context, **kwargs)
        if tool_name == TOOL_CREATE_TRAVEL_DOCX:
            return await create_travel_docx_tool(context, **kwargs)
        if tool_name == TOOL_CREATE_TRAVEL_PPTX:
            return await create_travel_pptx_tool(context, **kwargs)
    except Exception:  # noqa: BLE001 - 单个工具失败绝不能中断整轮工具循环
        return _fail(TOOL_FAILED_MESSAGE.format(name=tool_name))

    return _fail(UNKNOWN_TOOL_MESSAGE.format(name=tool_name))
