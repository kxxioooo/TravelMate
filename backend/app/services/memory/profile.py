"""画像合并与重建(任务书 §5.3)。

画像 = 显式偏好 + 已确认(active)记忆条目 的**确定性合并结果**,任何时候可重建。

优先级(高 → 低):
    显式偏好(UserPreference,用户主动保存)
    > 手工确认/编辑的条目(source_type=manual 或 status=active 且经确认)
    > 历史推断条目(inferred)

关键语义区分(不许混):
- 显式 `budget` 是**档位标签**(经济/普通/高品质),原样保留为 ``budget_level``;
- 推断的 ``budget.daily_cny`` 是**每日金额**,单独放在 ``daily_budget_cny``;
  两者含义不同,绝不互相覆盖。
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any, Optional

from sqlalchemy.orm import Session

from app.services import preference_service
from app.services.memory import extraction, repository

#: 画像里最多保留多少个兴趣/美食项(防上下文膨胀)
MAX_LIST_ITEMS = 12

#: 这些 key 在"通用问题"里不必注入(节省预算)
_QUESTION_SENSITIVE_KEYS = {
    "food.likes": ("吃", "美食", "餐厅", "菜", "food", "eat", "restaurant"),
    "food.avoids": ("吃", "美食", "餐厅", "菜", "food", "eat", "restaurant", "忌口"),
    "budget.daily_cny": ("预算", "钱", "花费", "budget", "cost", "spend"),
    "pace.style": ("节奏", "行程", "安排", "pace", "schedule"),
}


@dataclass(frozen=True)
class ProfileContext:
    """喂给模型的画像片段(只含必要字段,不含内部 ID)。"""

    summary: str
    data: dict[str, Any]

    def to_payload(self) -> dict[str, Any]:
        return {"summary": self.summary, **self.data}


def _load_json(raw: Any) -> Any:
    if isinstance(raw, (dict, list)):
        return raw
    try:
        return json.loads(raw) if isinstance(raw, str) else None
    except Exception:  # noqa: BLE001
        return None


def _as_list(value: Any) -> list[str]:
    if value is None:
        return []
    items = value if isinstance(value, list) else [value]
    result: list[str] = []
    for item in items:
        text = str(item).strip()
        if text and text not in result:
            result.append(text)
    return result[:MAX_LIST_ITEMS]


def load_explicit_preferences(db: Session, user_id: int) -> dict[str, Any]:
    """把现有 UserPreference 映射成受控 key;**不创造缺失值**,不改变原字段语义。"""
    preference = preference_service.get_preferences_by_user_id(db, user_id)
    if preference is None:
        return {}

    mapped: dict[str, Any] = {}

    interests = _as_list(preference.attraction_preferences)
    if interests:
        mapped[extraction.KEY_INTERESTS] = interests

    foods = _as_list(preference.food_preferences)
    if foods:
        mapped[extraction.KEY_FOOD_LIKES] = foods

    if preference.budget:
        # 档位标签,原样保留(不折算成金额)
        mapped["preference.budget_level"] = str(preference.budget).strip()

    if preference.travel_pace:
        mapped["preference.travel_pace"] = str(preference.travel_pace).strip()

    return mapped


def merge_profile(
    explicit: dict[str, Any],
    active_items: list[Any],
    learning_enabled: bool,
) -> dict[str, Any]:
    """合并成最终画像数据。

    ``active_items`` 里可能同时有 manual(手工确认)与 inferred(推断)条目:
    - 关闭学习时**排除** inferred(即便它曾被确认过,除非用户把它转成了 manual);
    - 同一 key 冲突不拼接,以更高优先级来源为准(显式 > manual > inferred)。
    """
    merged: dict[str, Any] = dict(explicit)

    # 先 manual,再 inferred,让 manual 有机会"先占位"
    ordered = sorted(
        active_items,
        key=lambda item: 0 if getattr(item, "source_type", "") == "manual" else 1,
    )

    for item in ordered:
        key = getattr(item, "key", None)
        if not isinstance(key, str) or not key:
            continue
        source_type = getattr(item, "source_type", "inferred")
        if source_type == "inferred" and not learning_enabled:
            continue
        if getattr(item, "status", "pending") != "active":
            continue

        value = _load_json(getattr(item, "value_json", None))
        if value is None or value == "" or value == []:
            continue

        if key in extraction.LIST_KEYS:
            merged[key] = _as_list(merged.get(key)) + [
                item_value for item_value in _as_list(value) if item_value not in _as_list(merged.get(key))
            ]
            merged[key] = _as_list(merged[key])
        elif key in merged and source_type == "inferred":
            # 显式/手工已经给出，推断不覆盖
            continue
        else:
            merged[key] = value

    return merged


def render_profile_summary(data: dict[str, Any]) -> str:
    """确定性模板生成可读摘要:无空类别、无内部 ID、含币种与周期。"""
    parts: list[str] = []

    def join(values: list[str]) -> str:
        return "、".join(values)

    interests = _as_list(data.get(extraction.KEY_INTERESTS))
    if interests:
        parts.append(f"兴趣:{join(interests)}")

    likes = _as_list(data.get(extraction.KEY_FOOD_LIKES))
    if likes:
        parts.append(f"喜欢的美食:{join(likes)}")

    avoids = _as_list(data.get(extraction.KEY_FOOD_AVOIDS))
    if avoids:
        parts.append(f"不吃:{join(avoids)}")

    budget = data.get(extraction.KEY_BUDGET_DAILY)
    if isinstance(budget, dict) and budget.get("amount"):
        parts.append(
            f"每日预算:{budget['amount']} {budget.get('currency', 'CNY')}/{budget.get('period', 'day')}"
        )

    level = data.get("preference.budget_level")
    if isinstance(level, str) and level.strip():
        parts.append(f"预算档位:{level.strip()}")

    pace = data.get(extraction.KEY_PACE) or data.get("preference.travel_pace")
    if isinstance(pace, str) and pace.strip():
        parts.append(f"节奏:{pace.strip()}")

    transport = data.get(extraction.KEY_TRANSPORT)
    if isinstance(transport, str) and transport.strip():
        parts.append(f"交通偏好:{transport.strip()}")

    habit = data.get(extraction.KEY_TRIP_HABIT)
    if isinstance(habit, str) and habit.strip():
        parts.append(f"旅行习惯:{habit.strip()}")

    return ";".join(parts)


def rebuild_profile(db: Session, user_id: int) -> Optional[Any]:
    """重建画像并写库;内容无变化时 version 不递增。"""
    row = repository.get_settings_row(db, user_id)
    learning_enabled = bool(row.profile_learning_enabled) if row else False

    explicit = load_explicit_preferences(db, user_id)
    items = repository.list_active_items(db, user_id)
    data = merge_profile(explicit, items, learning_enabled)
    summary = render_profile_summary(data)

    try:
        profile = repository.upsert_profile(
            db, user_id, summary=summary, profile_json=json.dumps(data, ensure_ascii=False)
        )
        db.commit()
        return profile
    except Exception:  # noqa: BLE001
        db.rollback()
        return None


def get_profile_for_context(
    db: Session, user_id: int, question: Optional[str] = None
) -> Optional[ProfileContext]:
    """取"与当前问题相关"的画像字段;通用问题可以什么都不注入。"""
    profile = repository.get_profile(db, user_id)
    if profile is None:
        # 首次读取时惰性构建(已有显式偏好也能立刻用)
        profile = rebuild_profile(db, user_id)
    if profile is None:
        return None

    data = _load_json(profile.profile_json)
    if not isinstance(data, dict) or not data:
        return None

    text = (question or "").casefold()
    selected: dict[str, Any] = {}
    for key, value in data.items():
        if not text:
            selected[key] = value
            continue
        hints = _QUESTION_SENSITIVE_KEYS.get(key)
        if hints is None:
            # 兴趣类默认都带上(城市/景点问题几乎总会用到)
            selected[key] = value
            continue
        if any(hint in text for hint in hints):
            selected[key] = value

    if not selected:
        return None

    return ProfileContext(summary=profile.summary or render_profile_summary(selected), data=selected)
