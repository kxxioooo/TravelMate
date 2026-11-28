"""查询分析(任务书《RAG》§7.1)。

原则:
- 用户**明确提到的城市**必须交给现有 ``city_catalog_service`` 解析成 adcode,
  绝不因为"城市不在会话标签里"就拒绝(与城市软上下文一致);
- 没明确城市时:零个 = 不做城市限制;一个 = 软优先;多个 = 并列软优先,
  **不自动挑一个做强过滤**;
- ``needs_freshness`` 等标记先用**确定性规则**实现,不依赖 LLM;
- 输出的搜索词只用于我们自己的检索,不拼 SQL / Milvus 表达式。
"""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass, field
from typing import Any, Optional, Sequence

from app.services import city_catalog_service

#: 时效性诉求:需要实时工具或联网,而不是只靠静态知识
_FRESHNESS_MARKERS = (
    "今天", "今日", "现在", "当前", "实时", "最新", "最近", "这周", "本周",
    "票价", "门票价格", "多少钱", "营业时间", "开放时间", "是否开放",
    "政策", "通知", "公告", "变化", "调整",
    "today", "now", "current", "latest", "recent", "price", "ticket",
    "open", "hours", "policy", "notice", "update",
)

#: 个性化诉求
_PERSONAL_MARKERS = (
    "我", "我的", "我喜欢", "我偏好", "根据我", "适合我",
    "my", "for me", "i like", "i prefer", "based on my",
)

#: 知识型诉求(值得检索本地知识库)
_KNOWLEDGE_MARKERS = (
    "历史", "文化", "背景", "介绍", "攻略", "怎么玩", "为什么", "由来",
    "意义", "特色", "典故", "传说", "是什么", "有哪些",
    "history", "culture", "background", "introduce", "guide", "why",
    "meaning", "feature", "legend", "what is", "tell me about",
)

#: 行程规划型
_ITINERARY_MARKERS = (
    "行程", "规划", "安排", "路线", "几天", "三日", "一日", "怎么安排",
    "itinerary", "plan", "route", "days", "schedule",
)

#: 纯闲聊/概念解释:不必检索
_SMALLTALK_MARKERS = (
    "你好", "谢谢", "在吗", "hello", "hi", "thanks", "thank you",
)

#: 去虚词用的简单停用词(只影响检索词,不改原句)
_FILLER = re.compile(
    r"(请问|帮我|能不能|可以|麻烦|我想知道|想了解|告诉|一下|怎么样|如何|什么|哪些|"
    r"please|could you|can you|tell me|about|the|a|an)\s*",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class QueryAnalysis:
    """一次查询的结构化分析结果。"""

    text: str
    locale: str = "zh-CN"
    #: 用户明确说到的城市(硬优先,但不是白名单)
    explicit_adcodes: tuple[str, ...] = ()
    explicit_city_names: tuple[str, ...] = ()
    #: 会话绑定的城市(只做软加权)
    soft_adcodes: tuple[str, ...] = ()
    intent: str = "general"
    needs_freshness: bool = False
    needs_personalization: bool = False
    needs_knowledge: bool = False
    is_smalltalk: bool = False
    #: 1~3 个检索词(原句 + 去虚词)
    candidate_queries: tuple[str, ...] = field(default_factory=tuple)

    def to_payload(self) -> dict[str, Any]:
        return {
            "text": self.text,
            "locale": self.locale,
            "explicit_adcodes": list(self.explicit_adcodes),
            "explicit_city_names": list(self.explicit_city_names),
            "soft_adcodes": list(self.soft_adcodes),
            "intent": self.intent,
            "needs_freshness": self.needs_freshness,
            "needs_personalization": self.needs_personalization,
            "needs_knowledge": self.needs_knowledge,
            "is_smalltalk": self.is_smalltalk,
            "candidate_queries": list(self.candidate_queries),
        }


def _norm(text: str) -> str:
    return unicodedata.normalize("NFKC", str(text or "")).strip()


def _contains_any(haystack: str, needles: Sequence[str]) -> bool:
    lowered = haystack.casefold()
    return any(needle.casefold() in lowered for needle in needles)


def detect_cities(text: str) -> tuple[list[str], list[str]]:
    """在文本里找城市名(中文/英文/拼音),返回 (adcodes, names)。

    只用目录做**包含匹配**:目录里 168 条,单次扫描成本可接受。
    同名的"台州/泰州"这类会都命中 —— 这是对的,后续由检索与用户澄清处理。
    """
    normalized = _norm(text)
    if not normalized:
        return [], []

    lowered = normalized.casefold()
    adcodes: list[str] = []
    names: list[str] = []

    try:
        catalog = city_catalog_service.load_city_catalog()
    except Exception:  # noqa: BLE001 - 目录不可用时不影响检索
        return [], []

    for record in catalog.records:
        candidates = [record.city_name, record.city_name_en, record.pinyin]
        matched = False
        for value in candidates:
            if not value:
                continue
            probe = value.casefold()
            # 英文/拼音要求词边界,避免 "xian" 命中 "xi'an" 之外的东西
            if probe.isascii():
                if re.search(rf"(?<![a-z]){re.escape(probe)}(?![a-z])", lowered):
                    matched = True
                    break
            elif probe in normalized:
                matched = True
                break
        if matched:
            if record.adcode not in adcodes:
                adcodes.append(record.adcode)
                names.append(record.city_name)

    return adcodes, names


def _conversation_adcodes(conversation_cities: Any) -> list[str]:
    codes: list[str] = []
    for city in conversation_cities or []:
        adcode = None
        if isinstance(city, dict):
            adcode = city.get("adcode")
        else:
            adcode = getattr(city, "adcode", None)
        if adcode and str(adcode) not in codes:
            codes.append(str(adcode))
    return codes


def analyze_query(
    text: str,
    conversation_cities: Any = None,
    locale: str = "zh-CN",
) -> QueryAnalysis:
    """规则版查询分析(确定性,无 LLM)。"""
    normalized = _norm(text)
    explicit_codes, explicit_names = detect_cities(normalized)
    bound_codes = _conversation_adcodes(conversation_cities)
    soft_codes = [code for code in bound_codes if code not in explicit_codes]

    needs_freshness = _contains_any(normalized, _FRESHNESS_MARKERS)
    needs_personalization = _contains_any(normalized, _PERSONAL_MARKERS)
    is_smalltalk = len(normalized) <= 12 and _contains_any(normalized, _SMALLTALK_MARKERS)

    is_itinerary = _contains_any(normalized, _ITINERARY_MARKERS)
    needs_knowledge = (
        not is_smalltalk
        and not needs_freshness
        and (_contains_any(normalized, _KNOWLEDGE_MARKERS) or is_itinerary or len(normalized) >= 6)
    )

    if is_smalltalk:
        intent = "smalltalk"
    elif is_itinerary:
        intent = "itinerary"
    elif needs_freshness:
        intent = "realtime"
    elif needs_knowledge:
        intent = "knowledge"
    else:
        intent = "general"

    queries: list[str] = []
    if normalized:
        queries.append(normalized)
        stripped = _FILLER.sub("", normalized).strip()
        stripped = re.sub(r"\s{2,}", " ", stripped)
        if stripped and stripped != normalized and len(stripped) >= 2:
            queries.append(stripped)

    return QueryAnalysis(
        text=normalized,
        locale=locale,
        explicit_adcodes=tuple(explicit_codes),
        explicit_city_names=tuple(explicit_names),
        soft_adcodes=tuple(soft_codes),
        intent=intent,
        needs_freshness=needs_freshness,
        needs_personalization=needs_personalization,
        needs_knowledge=needs_knowledge,
        is_smalltalk=is_smalltalk,
        candidate_queries=tuple(queries[:3]),
    )


def build_search_queries(
    analysis: QueryAnalysis, profile_summary: Optional[str] = None
) -> list[str]:
    """1~3 个检索词:原句 + 去虚词版;画像只做**极弱**补充,不改变主题。"""
    queries = list(analysis.candidate_queries)

    # 明确城市但原句很短时,补一次"城市 + 主题词",提高召回
    if analysis.explicit_city_names and len(analysis.text) <= 12:
        for name in analysis.explicit_city_names[:2]:
            extra = f"{name} {analysis.text}".strip()
            if extra and extra not in queries:
                queries.append(extra)

    # 画像只在"需要个性化"且没超出预算时补一个词,且不与主题冲突
    if profile_summary and analysis.needs_personalization and len(queries) < 3:
        snippet = profile_summary.strip()
        if snippet and snippet not in queries:
            queries.append(snippet[:40])

    return queries[:3]
