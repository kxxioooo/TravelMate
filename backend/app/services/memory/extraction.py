"""从用户消息里做**高精度规则抽取**(任务书 §5.2)。

刻意保守:
- 只认明确的长期表达("我一直喜欢…""我不吃…""I usually prefer…");
- 临时需求("这次预算 500""明天想吃火锅")不写画像;
- 疑问句、转述("他说…")、含敏感字段的消息一律跳过;
- 拿不准就返回空 —— 用户可以自己手填记忆;
- **推断结果默认 pending**,用户确认后才进入画像;
- 绝不读 assistant 输出当作用户事实。

第一版不调用任何 LLM:抽取是纯函数,便于离线测试与审计。
"""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Optional, Sequence

from app.core.locale import DEFAULT_LOCALE, LOCALE_EN_US

# --------------------------------------------------------------------------- #
# 受控语义键(任务书 §5.1:禁止模型自由生成无限 key)
# --------------------------------------------------------------------------- #
KEY_INTERESTS = "attraction.interests"
KEY_FOOD_LIKES = "food.likes"
KEY_FOOD_AVOIDS = "food.avoids"
KEY_BUDGET_DAILY = "budget.daily_cny"
KEY_PACE = "pace.style"
KEY_TRANSPORT = "transport.preference"
KEY_TRIP_HABIT = "trip.habit"

#: 允许写入的 key 白名单(service 层据此拒绝未知 key)
ALLOWED_KEYS: tuple[str, ...] = (
    KEY_INTERESTS,
    KEY_FOOD_LIKES,
    KEY_FOOD_AVOIDS,
    KEY_BUDGET_DAILY,
    KEY_PACE,
    KEY_TRANSPORT,
    KEY_TRIP_HABIT,
)

#: 多值类 key(值存成数组,便于单项增删)
LIST_KEYS = frozenset({KEY_INTERESTS, KEY_FOOD_LIKES, KEY_FOOD_AVOIDS})

MAX_VALUE_CHARS = 60
MAX_LIST_ITEMS = 12

#: 临时性限定词:出现即视为"这次的需求",不写入长期记忆
_TEMPORARY = (
    "这次", "这一次", "本次", "今天", "明天", "后天", "这周", "本周", "下周",
    "这个月", "当月", "临时", "暂时",
    "this time", "today", "tomorrow", "this week", "this month", "for now",
)

#: 敏感字段:绝不写入记忆
_SENSITIVE = (
    "身份证", "护照号", "银行卡", "手机号", "电话", "密码", "验证码", "住址",
    "id card", "passport number", "bank card", "phone number", "password", "cvv",
)

#: 疑问句标记:问句不是"稳定偏好陈述"
_QUESTION_MARKS = ("吗", "？", "?", "呢", "什么", "怎么", "如何", "哪些", "多少")
_QUESTION_WORDS_EN = ("what", "how", "where", "which", "when", "do i", "should i")

#: 转述标记:别人的偏好不能算用户的
_REPORTED = ("他说", "她说", "他们说", "朋友说", "同事说", "he said", "she said", "they said")

_FOOD_HINTS = (
    "吃", "辣", "美食", "菜", "火锅", "海鲜", "素", "荤", "甜", "面", "米饭",
    "food", "spicy", "seafood", "vegetarian", "meat", "sweet", "noodle",
)

_PACE_MAP = {
    "悠闲": "relaxed",
    "慢节奏": "relaxed",
    "慢慢": "relaxed",
    "轻松": "relaxed",
    "正常": "balanced",
    "适中": "balanced",
    "紧凑": "packed",
    "快节奏": "packed",
    "赶": "packed",
    "relaxed": "relaxed",
    "slow": "relaxed",
    "balanced": "balanced",
    "packed": "packed",
    "fast": "packed",
}


@dataclass(frozen=True)
class MemoryCandidate:
    """一条待写入(pending)的记忆候选。"""

    key: str
    value: Any
    evidence: str
    source_type: str = "inferred"
    confidence: float = 0.6
    locale: str = DEFAULT_LOCALE
    extra: dict[str, Any] = field(default_factory=dict)


# --------------------------------------------------------------------------- #
# 规则
# --------------------------------------------------------------------------- #
#: 中文:我一直/通常/一般 喜欢/偏爱 …
_ZH_LIKE = re.compile(
    r"我(?:一直|一向|通常|一般|平时|总是)?\s*(?:比较|更|很)?\s*(?:喜欢|偏爱|爱好|爱)\s*([^。;,!?？\n]{2,30})"
)
#: 中文:我不吃/不吃/不能吃 …
_ZH_AVOID = re.compile(r"我\s*(?:从来|一直|通常|一般)?\s*(?:不吃|不能吃|不喜欢吃|忌口)\s*([^。;,!?？\n]{1,24})")
#: 中文预算:每天/一天 + 数字 + 元
_ZH_BUDGET_A = re.compile(r"(?:每天|一天|每日)\s*(?:大概|大约|约)?\s*(\d{2,6})\s*(?:元|块|人民币|cny)")
_ZH_BUDGET_B = re.compile(r"预算\s*(?:每天|一天|每日)\s*(?:大概|大约|约)?\s*(\d{2,6})")
#: 中文节奏
_ZH_PACE = re.compile(r"我(?:通常|一般|比较|更)?\s*(?:喜欢|倾向|偏好)\s*(悠闲|慢节奏|慢慢|轻松|正常|适中|紧凑|快节奏|赶)")

#: 英文
_EN_LIKE = re.compile(r"i\s+(?:usually|always|generally|often)?\s*(?:like|love|prefer|enjoy)\s+([a-z0-9 ,'\-]{3,40})", re.I)
_EN_AVOID = re.compile(r"i\s+(?:usually\s+)?(?:don'?t|do not|never)\s+eat\s+([a-z0-9 ,'\-]{2,30})", re.I)
_EN_BUDGET = re.compile(r"(?:budget|spend)\s*(?:is|of)?\s*(\d{2,6})\s*(?:cny|yuan|rmb)\s*(?:per day|a day|daily|each day)?", re.I)
_EN_PACE = re.compile(r"i\s+prefer\s+(?:a\s+)?(relaxed|slow|balanced|packed|fast)\s*(?:pace|trip|schedule)?", re.I)


def _norm(text: str) -> str:
    return unicodedata.normalize("NFKC", str(text or "")).replace("\u3000", " ").strip()


def _clean_value(raw: str) -> str:
    value = _norm(raw)
    value = re.sub(r"[。;,!?？\s]+$", "", value)
    value = re.sub(r"\s{2,}", " ", value)
    return value[:MAX_VALUE_CHARS]


def _contains_any(text: str, needles: Sequence[str]) -> bool:
    lowered = text.casefold()
    return any(needle.casefold() in lowered for needle in needles)


def _is_food_related(text: str) -> bool:
    return _contains_any(text, _FOOD_HINTS)


def _broken_by_guard(text: str) -> Optional[str]:
    """返回"为什么这条消息不该被抽取"的原因;None 表示可以抽取。"""
    if not text or len(text) < 4:
        return "too_short"
    if _contains_any(text, _SENSITIVE):
        return "sensitive"
    if _contains_any(text, _REPORTED):
        return "reported_speech"
    if _contains_any(text, _TEMPORARY):
        return "temporary"
    if any(mark in text for mark in _QUESTION_MARKS) or _contains_any(text, _QUESTION_WORDS_EN):
        return "question"
    return None


def extract_candidates(content: Any, locale: str = DEFAULT_LOCALE) -> list[MemoryCandidate]:
    """纯函数:从**用户**消息里抽候选记忆。拿不准就返回空列表。"""
    text = _norm(content)
    if not text:
        return []

    reason = _broken_by_guard(text)
    if reason is not None:
        return []

    candidates: list[MemoryCandidate] = []

    # 1) 预算(最具体,先抽;命中后不再重复归到兴趣里)
    for pattern in (_ZH_BUDGET_A, _ZH_BUDGET_B, _EN_BUDGET):
        match = pattern.search(text)
        if match:
            amount = int(match.group(1))
            if 10 <= amount <= 100000:
                candidates.append(
                    MemoryCandidate(
                        key=KEY_BUDGET_DAILY,
                        value={"amount": amount, "currency": "CNY", "period": "day"},
                        evidence=match.group(0).strip(),
                        confidence=0.8,
                        locale=locale,
                    )
                )
            break

    # 2) 不吃的/忌口(否定优先,避免被 "喜欢" 规则覆盖)
    for pattern in (_ZH_AVOID, _EN_AVOID):
        for match in pattern.finditer(text):
            value = _clean_value(match.group(1))
            if value:
                candidates.append(
                    MemoryCandidate(
                        key=KEY_FOOD_AVOIDS,
                        value=value,
                        evidence=match.group(0).strip(),
                        confidence=0.75,
                        locale=locale,
                    )
                )

    # 3) 节奏
    pace_match = _ZH_PACE.search(text) or _EN_PACE.search(text)
    if pace_match:
        raw = pace_match.group(1).casefold()
        if raw in _PACE_MAP:
            candidates.append(
                MemoryCandidate(
                    key=KEY_PACE,
                    value=_PACE_MAP[raw],
                    evidence=pace_match.group(0).strip(),
                    confidence=0.7,
                    locale=locale,
                )
            )

    # 4) 喜欢什么(按是否和吃有关,分到美食或景点兴趣)
    for pattern in (_ZH_LIKE, _EN_LIKE):
        for match in pattern.finditer(text):
            value = _clean_value(match.group(1))
            if not value or len(value) < 2:
                continue
            key = KEY_FOOD_LIKES if _is_food_related(value) else KEY_INTERESTS
            candidates.append(
                MemoryCandidate(
                    key=key,
                    value=value,
                    evidence=match.group(0).strip(),
                    confidence=0.65,
                    locale=locale,
                )
            )

    # 去重(同 key + 同值只留一条)
    seen: set[tuple[str, str]] = set()
    unique: list[MemoryCandidate] = []
    for candidate in candidates:
        marker = (candidate.key, str(candidate.value))
        if marker in seen:
            continue
        seen.add(marker)
        unique.append(candidate)
    return unique


def validate_candidate(candidate: MemoryCandidate, content: str) -> bool:
    """二次校验:key 白名单、证据确实出现在原文、长度/数量限制。"""
    if candidate.key not in ALLOWED_KEYS:
        return False
    if not isinstance(candidate.evidence, str) or not candidate.evidence.strip():
        return False
    if _norm(candidate.evidence) not in _norm(content):
        return False
    if candidate.key in LIST_KEYS:
        value = candidate.value
        if not isinstance(value, str) or not (2 <= len(value) <= MAX_VALUE_CHARS):
            return False
    if candidate.key == KEY_BUDGET_DAILY:
        value = candidate.value
        if not isinstance(value, dict):
            return False
        amount = value.get("amount")
        if not isinstance(amount, int) or not (10 <= amount <= 100000):
            return False
        if value.get("currency") != "CNY" or value.get("period") != "day":
            return False
    if candidate.key == KEY_PACE and candidate.value not in {"relaxed", "balanced", "packed"}:
        return False
    if _contains_any(str(candidate.value), _SENSITIVE):
        return False
    return True


def merge_list_value(existing: Any, incoming: Any) -> list[str]:
    """把新值并入已有列表值:去重、保序、限制条数。"""
    result: list[str] = []
    for source in (existing, incoming):
        if source is None:
            continue
        items = source if isinstance(source, list) else [source]
        for item in items:
            text = _clean_value(str(item))
            if text and text not in result:
                result.append(text)
    return result[:MAX_LIST_ITEMS]


def process_user_message(
    db: Any,
    user_id: int,
    message_id: int,
    *,
    locale: str = DEFAULT_LOCALE,
    now: Optional[datetime] = None,
) -> list[int]:
    """在 user 消息落库后处理:抽取 → 写 pending → 记来源(幂等)。

    返回受影响的 memory_item_id 列表。任何异常都被兜住,绝不影响正常聊天。
    """
    from app.services.memory import repository

    try:
        message = repository.get_owned_message(db, user_id, message_id)
        if message is None or message.role != "user":
            return []

        snapshot = repository.get_settings_snapshot(db, user_id)
        if not snapshot.profile_learning_enabled:
            return []

        # 游标:清除记忆之后产生的消息才学习
        if (
            snapshot.learning_start_message_id is not None
            and message.id <= snapshot.learning_start_message_id
        ):
            return []

        if repository.is_excluded(db, user_id, message.id):
            return []

        candidates = [
            candidate
            for candidate in extract_candidates(message.content, locale=locale)
            if validate_candidate(candidate, message.content)
        ]
        if not candidates:
            return []

        affected: list[int] = []
        for candidate in candidates:
            item = repository.get_item_by_key(db, user_id, candidate.key)
            if item is None:
                item = _create_item(db, user_id, candidate)
            else:
                if item.status == "suppressed":
                    # 用户删过的,不自动复活
                    continue
                if item.source_type in {"manual", "explicit"}:
                    # 手工/显式优先,不被推断覆盖
                    pass
                elif candidate.key in LIST_KEYS:
                    item.value_json = _dump(
                        merge_list_value(_load(item.value_json), candidate.value)
                    )
                    item.updated_at = now or _utcnow()
                else:
                    item.value_json = _dump(candidate.value)
                    item.updated_at = now or _utcnow()

            repository.upsert_source(
                db,
                user_id=user_id,
                item_id=item.id,
                message_id=message.id,
                source_type=candidate.source_type,
            )
            affected.append(item.id)

        db.commit()
        return affected
    except Exception:  # noqa: BLE001 - 记忆抽取失败不影响回答
        db.rollback()
        return []


def _create_item(db: Any, user_id: int, candidate: MemoryCandidate):
    from app.models.memory_item import MemoryItem

    value = candidate.value
    item = MemoryItem(
        user_id=user_id,
        key=candidate.key,
        value_json=_dump(value),
        source_type=candidate.source_type,
        status="pending",
    )
    db.add(item)
    db.flush()
    return item


def _dump(value: Any) -> str:
    import json

    return json.dumps(value, ensure_ascii=False)


def _load(raw: Any) -> Any:
    import json

    try:
        return json.loads(raw) if isinstance(raw, str) else raw
    except Exception:  # noqa: BLE001
        return None


def _utcnow() -> datetime:
    from datetime import timezone

    return datetime.now(timezone.utc).replace(tzinfo=None)
