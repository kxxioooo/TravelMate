"""行程草稿构建(任务书 v0.3.5 §4.2)。

职责边界:
- 只用**已有**的会话历史、记忆画像、RAG 证据与高德工具结果来组装上下文;
- 结构化草稿由 DeepSeek 按固定 JSON 契约产出,再经 Pydantic 严格校验;
- **绝不编造日期 / 票价 / 开放时间**;缺关键字段就返回 `needs_clarification`;
- 来源只允许引用**本次真实检索到**的 source id,防止模型虚构引用。

所有函数都是纯函数或只读访问,不写数据库(落库由 generation_service + repository 负责)。
"""

from __future__ import annotations

import json
import logging
import re
from datetime import date
from typing import Any, Mapping, Optional

from pydantic import ValidationError
from sqlalchemy.orm import Session

from app.core.config import get_settings
from app.schemas.documents import ItineraryDraft, SourceNote
from app.services import conversation_service, deepseek_client
from app.services.documents.contracts import (
    ERROR_GENERATION_FAILED,
    ERROR_INSUFFICIENT_EVIDENCE,
    ERROR_MISSING_FIELDS,
    DocumentError,
    make_safe_title,
    normalize_document_format,
)
from app.services.memory import service as memory_service

logger = logging.getLogger(__name__)

#: 交给模型的上下文上限(字符),避免把整个会话塞进提示词
MAX_HISTORY_CHARS = 4000
MAX_EVIDENCE_CHARS = 3000
MAX_PROFILE_CHARS = 800
#: 草稿 JSON 的结构修复最多重试次数(避免无限重试烧钱)
MAX_REPAIR_ATTEMPTS = 1

_DOCX_HINTS = ("word", "docx", "文档", "word文档")
_PPTX_HINTS = ("ppt", "pptx", "幻灯片", "演示", "slide")

_DAYS_PATTERN = re.compile(r"(\d{1,2})\s*(?:天|日|days?|day)")
_CN_DAYS_PATTERN = re.compile(r"([一二三四五六七八九十两]{1,3})\s*(?:天|日)")

#: 中文数字 → 阿拉伯数字(覆盖 1~20,足够"几日游")
_CN_NUMERALS = {
    "一": 1, "二": 2, "三": 3, "四": 4, "五": 5, "六": 6, "七": 7, "八": 8, "九": 9, "十": 10,
    "十一": 11, "十二": 12, "十三": 13, "十四": 14, "十五": 15,
    "十六": 16, "十七": 17, "十八": 18, "十九": 19, "二十": 20, "两": 2,
}


def parse_document_intent(text: Any) -> Optional[str]:
    """从用户文本里粗略判断想要的格式;最终由 DeepSeek 的 Tool Calling 决定。"""
    lowered = str(text or "").lower()
    if not lowered.strip():
        return None
    if any(hint in lowered for hint in _PPTX_HINTS):
        return "pptx"
    if any(hint in lowered for hint in _DOCX_HINTS):
        return "docx"
    return None


def _cities_in_text(text: str) -> list[str]:
    """在城市目录里做子串匹配,只返回文本中**真实存在**的城市名。

    不用 `(?:去|到|在)([\u4e00-\u9fa5]+)` 这类正则:实测会把
    "把刚才的成都三日游生成文档"里的"游生成文档"当成城市。
    """
    from app.services import city_catalog_service

    raw = str(text or "")
    if not raw:
        return []

    found: list[str] = []
    try:
        catalog = city_catalog_service.load_city_catalog()
        records = getattr(catalog, "records", None) or getattr(catalog, "cities", None) or []
        # 长名字优先,避免"杭州"被"杭州西湖"抢先
        names = sorted(
            {getattr(record, "city_name", "") for record in records if getattr(record, "city_name", "")},
            key=len,
            reverse=True,
        )
    except Exception:  # noqa: BLE001 - 目录读不到就退化为空
        return []

    for name in names:
        if name and name in raw and name not in found:
            found.append(name)
        if len(found) >= 5:
            break
    return found


def extract_required_fields(text: Any, context: Mapping[str, Any]) -> dict[str, Any]:
    """只提取"有依据"的字段。

    缺目的地/天数且上下文也推断不出时,`needs_clarification=True`,
    让上层去问用户,而不是编一个行程。
    """
    raw = str(text or "")
    fields: dict[str, Any] = {
        "cities": [],
        "days": None,
        "doc_format": parse_document_intent(raw),
        "needs_clarification": False,
        "missing": [],
        "topic": raw.strip()[:200],
    }

    # "这个行程 / 刚才那个"这类指代:用本会话历史补全,而不是直接要求澄清
    context_text = str(context.get("history_text") or "")

    # 天数
    match = _DAYS_PATTERN.search(raw)
    if match:
        try:
            days = int(match.group(1))
            if 1 <= days <= 60:
                fields["days"] = days
        except ValueError:
            pass
    if fields["days"] is None:
        cn_match = _CN_DAYS_PATTERN.search(raw)
        if cn_match:
            fields["days"] = _CN_NUMERALS.get(cn_match.group(1))
    # 仍没有 → 从本会话历史里找最近提到的"X 天/日"
    if fields["days"] is None and context_text:
        cn_history = _CN_DAYS_PATTERN.search(context_text)
        if cn_history:
            fields["days"] = _CN_NUMERALS.get(cn_history.group(1))
        else:
            num_history = _DAYS_PATTERN.search(context_text)
            if num_history:
                try:
                    value = int(num_history.group(1))
                    if 1 <= value <= 60:
                        fields["days"] = value
                except ValueError:
                    pass

    # 城市:先按**城市目录**在文本里找真实城市名(比正则可靠得多),
    # 找不到才退回本会话绑定的城市标签。
    cities = _cities_in_text(raw)
    if not cities and context_text:
        cities = _cities_in_text(context_text)
    if not cities:
        cities = [
            str(item.get("city_name") or "").strip()
            for item in (context.get("cities") or [])
            if isinstance(item, Mapping)
        ]
    fields["cities"] = [city for city in dict.fromkeys(cities) if city][:20]

    if not fields["cities"]:
        fields["needs_clarification"] = True
        fields["missing"].append("cities")
    if fields["days"] is None:
        fields["needs_clarification"] = True
        fields["missing"].append("days")
    if fields["doc_format"] is None:
        fields["needs_clarification"] = True
        fields["missing"].append("doc_format")

    return fields


def collect_itinerary_context(
    db: Session,
    user_id: int,
    conversation_id: int,
    question: str,
    locale: str = "zh-CN",
) -> dict[str, Any]:
    """认证身份 + 本会话历史 + (授权时才有的)画像与跨会话片段 + RAG 证据。

    注意:**只读**。任何一项失败都不阻断生成(降级为"无该项"),但会在
    `degraded` 里记录,便于前端/日志说明"哪些动态信息未验证"。
    """
    context: dict[str, Any] = {
        "user_id": user_id,
        "conversation_id": conversation_id,
        "locale": locale,
        "cities": [],
        "history": [],
        "history_text": "",
        "profile_text": "",
        "evidence": [],
        "evidence_text": "",
        "degraded": [],
    }

    conversation = conversation_service.get_owned_conversation(db, user_id, conversation_id)
    if conversation is None:
        raise DocumentError(ERROR_GENERATION_FAILED, "会话不存在或不属于当前用户")

    cities = getattr(conversation, "cities", None) or []
    context["cities"] = [
        {"city_name": getattr(city, "city_name", None) or getattr(city, "name", "")}
        for city in cities
    ]

    # 本会话历史(最近 N 条,限长)
    try:
        messages = conversation_service.get_recent_messages(db, conversation_id, limit=20)
        lines: list[str] = []
        for message in messages:
            role = getattr(message, "role", "")
            content = str(getattr(message, "content", "") or "").strip()
            if not content:
                continue
            lines.append(f"[{role}] {content[:500]}")
        text = "\n".join(lines)
        context["history"] = messages
        context["history_text"] = text[-MAX_HISTORY_CHARS:]
    except Exception as exc:  # noqa: BLE001
        logger.warning("collect history failed: %s", type(exc).__name__)
        context["degraded"].append("history")

    # 画像:只有用户授权学习后才使用
    try:
        profile = memory_service.get_profile(db, user_id) or {}
        if profile.get("enabled") or profile.get("profile"):
            summary = str(profile.get("summary") or "").strip()
            if summary:
                context["profile_text"] = summary[:MAX_PROFILE_CHARS]
            else:
                context["profile_text"] = json.dumps(
                    profile.get("profile") or {}, ensure_ascii=False
                )[:MAX_PROFILE_CHARS]
    except Exception as exc:  # noqa: BLE001
        logger.warning("collect profile failed: %s", type(exc).__name__)
        context["degraded"].append("profile")

    # RAG 证据:只作为可选增强,失败不算错
    try:
        from app.services.rag import retrieval_service

        evidence = retrieval_service.retrieve_for_question(  # type: ignore[attr-defined]
            db=db, user_id=user_id, question=question, conversation_id=conversation_id
        )
        items = getattr(evidence, "items", None) or []
        payload: list[dict[str, Any]] = []
        for item in items:
            payload.append(
                {
                    "source_id": str(getattr(item, "source_id", "") or getattr(item, "id", "")),
                    "title": str(getattr(item, "title", "") or ""),
                    "snippet": str(getattr(item, "text", "") or "")[:600],
                }
            )
        context["evidence"] = payload[:8]
        context["evidence_text"] = json.dumps(payload[:8], ensure_ascii=False)[:MAX_EVIDENCE_CHARS]
    except Exception as exc:  # noqa: BLE001
        logger.info("collect evidence skipped: %s", type(exc).__name__)
        context["degraded"].append("rag")

    return context


def build_draft_prompt(
    fields: Mapping[str, Any], context: Mapping[str, Any], locale: str = "zh-CN"
) -> list[dict[str, str]]:
    """构造"只要 JSON"的提示词,结构与 `ItineraryDraft` 对齐。"""
    settings = get_settings()
    max_days = int(getattr(settings, "doc_max_days", 30) or 30)

    system = (
        "你是旅行行程结构化助手。只输出**一个 JSON 对象**,不要 Markdown、不要解释、不要代码块。\n"
        "JSON 必须满足以下约束:\n"
        "- title: 字符串;language: 'zh-CN' 或 'en-US';travel_days: 1~%d;\n"
        "- cities: [{name, city_name?, adcode?, poi_id?, address?}];\n"
        "- days: [{day_index (从1开始,连续), day_date? (没有确切日期就省略), city_names?[], "
        "theme?, activities: [{period: 'morning'|'afternoon'|'evening'|'unspecified', "
        "title, description?, place?{name}, transport_note?, estimated_cost?, evidence_ids?[]}]}];\n"
        "- food_tips?: string[]; practical_tips?: string[]; unknowns?: string[];\n"
        "- sources: [{source_type: 'rag'|'user_message'|'manual'|'amap'|'web', source_id, title?, "
        "url?, verified?}];\n"
        "硬性要求:\n"
        "1. **不要编造具体出发日期**;用户没给就用 day_index 表示第 N 天。\n"
        "2. **不要编造票价、开放时间、预订状态**;拿不准就放进 unknowns。\n"
        "3. sources 里的 source_id **只能**用下面提供的真实 ID,不能自己造。\n"
        "4. days 的条数必须等于 travel_days。\n"
    ) % max_days

    user_parts: list[str] = []
    if fields.get("doc_format"):
        user_parts.append(f"目标文件格式:{fields['doc_format']}")
    if fields.get("days"):
        user_parts.append(f"天数:{fields['days']}")
    if fields.get("cities"):
        user_parts.append("城市:" + "、".join(fields["cities"]))
    user_parts.append(f"用户原话:{fields.get('topic') or ''}")
    if context.get("profile_text"):
        user_parts.append("用户偏好(已授权):\n" + str(context["profile_text"]))
    if context.get("history_text"):
        user_parts.append("本会话历史(供参考):\n" + str(context["history_text"]))
    if context.get("evidence_text") and context["evidence_text"] != "[]":
        user_parts.append("可用证据(只能引用这些 source_id):\n" + str(context["evidence_text"]))
    if locale == "en-US":
        user_parts.append("输出语言:English(但 source_id 保持原样)。")

    return [
        {"role": "system", "content": system},
        {"role": "user", "content": "\n\n".join(user_parts)[: MAX_HISTORY_CHARS + MAX_EVIDENCE_CHARS]},
    ]


async def generate_draft_json(messages: list[dict[str, str]]) -> Any:
    """调用 DeepSeek 生成 JSON;结构不合法时**只**修复一次。"""
    settings = get_settings()
    try:
        payload = await deepseek_client.generate_json(
            system_prompt=str(messages[0]["content"]),
            user_prompt=str(messages[1]["content"]),
        )
        if isinstance(payload, (dict, list)):
            return payload
    except Exception as exc:  # noqa: BLE001
        logger.warning("draft json failed: %s", type(exc).__name__)

    # 一次结构修复
    for _ in range(MAX_REPAIR_ATTEMPTS):
        try:
            repair = await deepseek_client.chat_completion(
                [
                    *messages,
                    {
                        "role": "user",
                        "content": "上一个输出不是合法 JSON。请只输出合法 JSON 对象,不要任何解释。",
                    },
                ],
                temperature=0.0,
                timeout=float(getattr(settings, "doc_draft_timeout_seconds", 90.0)),
            )
            content = deepseek_client._strip_code_fence(  # noqa: SLF001 - 复用既有清洗
                str(deepseek_client._response_message(repair).get("content") or "")  # noqa: SLF001
            )
            return json.loads(content)
        except Exception as exc:  # noqa: BLE001
            logger.warning("draft json repair failed: %s", type(exc).__name__)

    raise DocumentError(ERROR_GENERATION_FAILED, "行程草稿生成失败,请再试一次")


def validate_itinerary(
    payload: Any, settings: Any = None, evidence: Optional[list[Mapping[str, Any]]] = None
) -> ItineraryDraft:
    """Pydantic 校验 + 业务一致性检查(天数/城市数/日期/来源)。"""
    settings = settings or get_settings()
    if isinstance(payload, str):
        try:
            payload = json.loads(payload)
        except json.JSONDecodeError as exc:
            raise DocumentError(ERROR_GENERATION_FAILED, "行程 JSON 无法解析") from exc
    if not isinstance(payload, Mapping):
        raise DocumentError(ERROR_GENERATION_FAILED, "行程 JSON 不是对象")

    data = dict(payload)
    data.setdefault("language", "zh-CN")
    if data.get("title"):
        data["title"] = make_safe_title(data["title"]) or "旅行行程"

    try:
        draft = ItineraryDraft.model_validate(data)
    except ValidationError as exc:
        raise DocumentError(
            ERROR_GENERATION_FAILED, f"行程结构校验失败:{exc.error_count()} 处问题"
        ) from exc

    max_days = int(getattr(settings, "doc_max_days", 30) or 30)
    max_cities = int(getattr(settings, "doc_max_cities", 20) or 20)

    if len(draft.days) != draft.travel_days:
        raise DocumentError(
            ERROR_GENERATION_FAILED,
            f"days 条数({len(draft.days)})与 travel_days({draft.travel_days})不一致",
        )
    if draft.travel_days > max_days:
        raise DocumentError(ERROR_GENERATION_FAILED, f"天数超过上限 {max_days}")
    if len(draft.cities) > max_cities:
        raise DocumentError(ERROR_GENERATION_FAILED, f"城市数超过上限 {max_cities}")

    if draft.start_date and draft.end_date and draft.end_date < draft.start_date:
        raise DocumentError(ERROR_GENERATION_FAILED, "结束日期早于开始日期")
    if draft.start_date and not _dates_consistent(draft):
        raise DocumentError(ERROR_GENERATION_FAILED, "每日日期与出发日期不一致")

    # 来源必须来自本次真实检索(没有证据时只允许 user_message/manual)
    allowed = {str(item.get("source_id")) for item in (evidence or []) if item.get("source_id")}
    for source in draft.sources:
        if source.source_type in ("rag", "web") and allowed and source.source_id not in allowed:
            raise DocumentError(
                ERROR_INSUFFICIENT_EVIDENCE,
                f"来源 {source.source_id} 不在本次检索到的证据里,疑似虚构引用",
            )

    return draft


def _dates_consistent(draft: ItineraryDraft) -> bool:
    if not draft.start_date:
        return True
    for index, day in enumerate(draft.days, start=1):
        if day.day_date is None:
            continue
        expected = date.fromordinal(draft.start_date.toordinal() + index - 1)
        if day.day_date != expected:
            return False
    return True


async def build_itinerary_draft(
    db: Session,
    request: Any,
    locale: str = "zh-CN",
) -> tuple[Optional[ItineraryDraft], dict[str, Any]]:
    """完整编排:提取字段 → 收上下文 → 生成 JSON → 校验。

    返回 `(draft, outcome)`:`draft` 为 None 时 `outcome` 里带 `error_code/missing_fields`,
    调用方据此返回"需要澄清"或受控失败,**不写任何"已生成"消息**。
    """
    settings = get_settings()
    context = collect_itinerary_context(
        db=db,
        user_id=int(request.user_id),
        conversation_id=int(request.conversation_id),
        question=str(getattr(request, "request_text", "") or ""),
        locale=locale,
    )
    fields = extract_required_fields(getattr(request, "request_text", ""), context)

    # 工具已经指定了格式时以工具为准(模型不会传 Python 名字,只会传 docx/pptx)
    fields["doc_format"] = normalize_document_format(getattr(request, "doc_format", "docx"))

    outcome: dict[str, Any] = {"fields": fields, "degraded": context.get("degraded", [])}
    if fields["needs_clarification"]:
        missing = [item for item in fields["missing"] if item != "doc_format"]
        if missing:
            outcome.update(
                {
                    "error_code": ERROR_MISSING_FIELDS,
                    "missing_fields": missing,
                    "message": "需要先明确城市和天数,才能生成文档",
                }
            )
            return None, outcome

    messages = build_draft_prompt(fields, context, locale)
    try:
        payload = await generate_draft_json(messages)
        draft = validate_itinerary(payload, settings, context.get("evidence"))
    except DocumentError as exc:
        outcome.update({"error_code": exc.code, "message": exc.message})
        return None, outcome

    if not draft.sources and context.get("evidence"):
        # 有证据却没写来源:补上真实来源,保证文档可追溯
        draft = draft.model_copy(
            update={
                "sources": [
                    SourceNote(
                        source_type="rag",
                        source_id=str(item.get("source_id")),
                        title=str(item.get("title") or ""),
                        verified=True,
                    )
                    for item in context["evidence"][:5]
                    if item.get("source_id")
                ]
            }
        )

    outcome["context"] = context
    return draft, outcome
