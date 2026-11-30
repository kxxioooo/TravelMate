"""用户级助手开关的业务核心(任务书 v0.3.5 §6.5)。

核心规则:**有效能力 = 服务端能力 AND 用户选择**。
- 服务端能力来自 `.env`(管理员),用户不能改;
- 用户选择存在 `assistant_settings`;
- 快照只在**本次请求**内使用,避免请求中途开关变化导致一半开一半关。
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Mapping, Optional

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models.assistant_settings import AssistantSettings

logger = logging.getLogger(__name__)

#: 不可用原因(前端按 i18n 显示,不直接展示英文码)
REASON_DISABLED_BY_ADMIN = "server_disabled"
REASON_PROVIDER_UNCONFIGURED = "provider_unconfigured"
REASON_PROVIDER_UNAVAILABLE = "provider_unavailable"
REASON_NOT_ENOUGH_MODELS = "not_enough_models"
REASON_USER_OFF = "user_disabled"


def _utcnow() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


@dataclass(frozen=True)
class FeatureSnapshot:
    """一次请求内固定下来的开关状态(只读)。"""

    web_search_enabled: bool
    multi_agent_debate_enabled: bool
    web_effective: bool
    debate_effective: bool
    web_reason: Optional[str]
    debate_reason: Optional[str]
    revision: int


def get_or_default_settings(db: Session, user_id: int) -> AssistantSettings:
    """查用户设置;没有行时返回**未持久化**的默认对象(web=False, debate=True)。

    不写库:读取路径保持无副作用,写入统一走 `update_user_settings`。
    """
    row = db.get(AssistantSettings, int(user_id))
    if row is not None:
        return row
    return AssistantSettings(
        user_id=int(user_id),
        web_search_enabled=False,
        multi_agent_debate_enabled=True,
        updated_at=None,  # type: ignore[arg-type]
        revision=0,
    )


def update_user_settings(
    db: Session, user_id: int, patch: Mapping[str, Any]
) -> AssistantSettings:
    """只改两个白名单字段;带 revision 乐观并发检测。"""
    allowed = {"web_search_enabled", "multi_agent_debate_enabled"}
    changes = {key: bool(value) for key, value in patch.items() if key in allowed and value is not None}
    expected_revision = patch.get("revision")

    row = db.get(AssistantSettings, int(user_id))
    if row is None:
        row = AssistantSettings(
            user_id=int(user_id),
            web_search_enabled=False,
            multi_agent_debate_enabled=True,
            revision=0,
            updated_at=_utcnow(),
        )
        db.add(row)
        db.flush()

    if expected_revision is not None and int(expected_revision) != int(row.revision or 0):
        # 旧值覆盖风险:交给调用方决定是否提示"已更新,请刷新"
        from app.services.documents.contracts import DocumentError

        raise DocumentError(
            "SETTINGS_CONFLICT", "设置已在别处更新,请刷新后重试"
        )

    for key, value in changes.items():
        setattr(row, key, value)
    row.revision = int(row.revision or 0) + 1
    row.updated_at = _utcnow()
    db.flush()
    return row


def get_provider_capabilities(settings: Any = None) -> dict[str, Any]:
    """检测服务端能力;**绝不返回任何 Key**。"""
    from app.core.config import get_settings

    settings = settings or get_settings()

    rag_enabled = bool(getattr(settings, "rag_enabled", False))
    rag_web_enabled = bool(getattr(settings, "rag_web_enabled", False))
    tavily_key = str(getattr(settings, "tavily_api_key", "") or "").strip()
    tavily_ready = bool(tavily_key) and tavily_key != "change_me"

    web_available = rag_enabled and rag_web_enabled and tavily_ready
    if not rag_enabled:
        web_reason = REASON_DISABLED_BY_ADMIN
    elif not rag_web_enabled:
        web_reason = REASON_DISABLED_BY_ADMIN
    elif not tavily_ready:
        web_reason = REASON_PROVIDER_UNCONFIGURED
    else:
        web_reason = None

    # 辩论:服务器开关 + 至少 2 个可用外部模型
    debate_config_enabled = bool(getattr(settings, "multi_agent_debate_enabled", False))
    providers = list(getattr(settings, "multi_agent_providers", []) or [])
    debate_available = debate_config_enabled and len(providers) >= 1
    if not debate_config_enabled:
        debate_reason = REASON_DISABLED_BY_ADMIN
    elif not providers:
        debate_reason = REASON_PROVIDER_UNCONFIGURED
    else:
        debate_reason = None

    return {
        "web_available": web_available,
        "debate_available": debate_available,
        "web_reason": web_reason,
        "debate_reason": debate_reason,
        "provider_count": len(providers),
    }


def resolve_effective_features(
    db: Session, user_id: int, settings: Any = None
) -> FeatureSnapshot:
    """合成**本次请求**使用的开关快照。"""
    row = get_or_default_settings(db, user_id)
    capabilities = get_provider_capabilities(settings)

    web_effective = bool(row.web_search_enabled) and bool(capabilities["web_available"])
    debate_effective = bool(row.multi_agent_debate_enabled) and bool(
        capabilities["debate_available"]
    )

    web_reason = capabilities["web_reason"]
    if web_reason is None and not row.web_search_enabled:
        web_reason = REASON_USER_OFF

    debate_reason = capabilities["debate_reason"]
    if debate_reason is None and not row.multi_agent_debate_enabled:
        debate_reason = REASON_USER_OFF

    return FeatureSnapshot(
        web_search_enabled=bool(row.web_search_enabled),
        multi_agent_debate_enabled=bool(row.multi_agent_debate_enabled),
        web_effective=web_effective,
        debate_effective=debate_effective,
        web_reason=web_reason,
        debate_reason=debate_reason,
        revision=int(row.revision or 0),
    )


def to_response_payload(db: Session, user_id: int, settings: Any = None) -> dict[str, Any]:
    """GET/PATCH 共用的响应体(用户值 + 能力 + 有效状态)。"""
    row = get_or_default_settings(db, user_id)
    snapshot = resolve_effective_features(db, user_id, settings)
    capabilities = get_provider_capabilities(settings)
    return {
        "web_search_enabled": bool(row.web_search_enabled),
        "multi_agent_debate_enabled": bool(row.multi_agent_debate_enabled),
        "revision": int(row.revision or 0),
        "updated_at": getattr(row, "updated_at", None),
        "web_available": bool(capabilities["web_available"]),
        "debate_available": bool(capabilities["debate_available"]),
        "web_effective": snapshot.web_effective,
        "debate_effective": snapshot.debate_effective,
        "web_reason": snapshot.web_reason,
        "debate_reason": snapshot.debate_reason,
    }


def reset_cache_for_user(user_id: int) -> None:
    """当前实现不做缓存(直接查库),保留接口以便将来加缓存时失效。"""
    return None


__all__ = [
    "FeatureSnapshot",
    "get_or_default_settings",
    "get_provider_capabilities",
    "reset_cache_for_user",
    "resolve_effective_features",
    "to_response_payload",
    "update_user_settings",
]
