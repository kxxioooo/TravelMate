"""记忆业务编排(任务书 §5.3 / §5.4)。

统一事务边界:
    锁 settings 行 → 重新核对 owner → 改数据 → 重建画像 → 递增 revision → 一次提交

删除语义(容易做错的地方):
- 删条目 ≠ 物理删行:置 ``suppressed``、清空 value_json、删掉来源,
  并把来源消息加入 exclusions,防止下次抽取又把它学回来;
- 清除学习:抑制全部 inferred 条目 + 更新 learning 游标(只学游标之后的消息);
- 清除历史共享:更新 history 游标 + 单条 exclusions 继续生效,**原始聊天保留**。
"""

from __future__ import annotations

import json
from datetime import datetime, timezone
from typing import Any, Optional

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.errors import AppError
from app.models.memory_item import MemoryItem
from app.models.memory_settings import MemorySettings
from app.services.memory import extraction, profile, repository

SUPPRESSED = "suppressed"
ACTIVE = "active"
PENDING = "pending"
MANUAL = "manual"
INFERRED = "inferred"


def _utcnow() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _require_settings_locked(db: Session, user_id: int) -> MemorySettings:
    """取(并锁)该用户的 settings 行;并发时通过 GET 后立即 UPDATE 的方式保证串行。"""
    row = repository.get_settings_row(db, user_id, create=True)
    if row is None:
        raise AppError("memory.settings_unavailable", detail="记忆设置不可用", status_code=500)
    # 显式 UPDATE 会拿到行锁(MySQL),并把 revision 一起推进
    row.updated_at = _utcnow()
    db.flush()
    return row


def _bump(row: MemorySettings) -> None:
    row.revision = int(row.revision or 0) + 1


# --------------------------------------------------------------------------- #
# 授权
# --------------------------------------------------------------------------- #
def get_settings(db: Session, user_id: int) -> dict[str, Any]:
    row = repository.get_settings_row(db, user_id, create=False)
    if row is None:
        return {
            "history_enabled": False,
            "profile_learning_enabled": False,
            "revision": 0,
        }
    return {
        "history_enabled": bool(row.history_enabled),
        "profile_learning_enabled": bool(row.profile_learning_enabled),
        "revision": int(row.revision or 0),
    }


def update_settings(
    db: Session,
    user_id: int,
    *,
    history_enabled: Optional[bool] = None,
    profile_learning_enabled: Optional[bool] = None,
) -> dict[str, Any]:
    """更新授权。关闭学习会立即重建画像(推断部分被剔除)。"""
    if history_enabled is None and profile_learning_enabled is None:
        raise AppError("validation.failed", detail="至少要提供一个开关", status_code=422)

    try:
        row = _require_settings_locked(db, user_id)
        if history_enabled is not None:
            row.history_enabled = bool(history_enabled)
        if profile_learning_enabled is not None:
            row.profile_learning_enabled = bool(profile_learning_enabled)
        _bump(row)
        db.commit()
    except AppError:
        db.rollback()
        raise
    except Exception:  # noqa: BLE001
        db.rollback()
        raise AppError("memory.settings_failed", detail="保存记忆授权失败", status_code=500)

    profile.rebuild_profile(db, user_id)
    return get_settings(db, user_id)


# --------------------------------------------------------------------------- #
# 条目
# --------------------------------------------------------------------------- #
def _serialize_item(item: MemoryItem, sources: list[Any]) -> dict[str, Any]:
    try:
        value = json.loads(item.value_json) if item.value_json else None
    except Exception:  # noqa: BLE001
        value = None

    return {
        "id": item.id,
        "key": item.key,
        "value": value,
        "source_type": item.source_type,
        "status": item.status,
        "confirmed_at": item.confirmed_at,
        "updated_at": item.updated_at,
        "sources": [
            {
                "message_id": source.message_id,
                "source_type": source.source_type,
                "observed_at": source.observed_at,
            }
            for source in sources
        ],
    }


def list_items(
    db: Session, user_id: int, *, status: Optional[str] = None, limit: int = 50, offset: int = 0
) -> list[dict[str, Any]]:
    items = repository.list_items(db, user_id, status=status, limit=limit, offset=offset)
    sources = repository.sources_for_items(db, [item.id for item in items])
    grouped: dict[int, list[Any]] = {}
    for source in sources:
        grouped.setdefault(source.memory_item_id, []).append(source)
    return [_serialize_item(item, grouped.get(item.id, [])) for item in items]


def _validate_key_value(key: str, value: Any) -> Any:
    if key not in extraction.ALLOWED_KEYS:
        raise AppError("validation.failed", detail=f"不支持的记忆类型: {key}", status_code=422)

    if key in extraction.LIST_KEYS:
        if isinstance(value, str):
            text = extraction._clean_value(value)  # noqa: SLF001 - 同包内复用清洗
            if not text:
                raise AppError("validation.failed", detail="值不能为空", status_code=422)
            return text
        if isinstance(value, list):
            cleaned = [extraction._clean_value(str(item)) for item in value]  # noqa: SLF001
            cleaned = [item for item in cleaned if item]
            if not cleaned:
                raise AppError("validation.failed", detail="值不能为空", status_code=422)
            return cleaned[: extraction.MAX_LIST_ITEMS]
        raise AppError("validation.failed", detail="值类型不正确", status_code=422)

    if key == extraction.KEY_BUDGET_DAILY:
        if not isinstance(value, dict):
            raise AppError("validation.failed", detail="预算必须是对象", status_code=422)
        amount = value.get("amount")
        if not isinstance(amount, int) or not (10 <= amount <= 100000):
            raise AppError("validation.failed", detail="预算金额不合法", status_code=422)
        return {"amount": amount, "currency": "CNY", "period": "day"}

    if key == extraction.KEY_PACE:
        if value not in {"relaxed", "balanced", "packed"}:
            raise AppError("validation.failed", detail="节奏取值不合法", status_code=422)
        return value

    text = extraction._clean_value(str(value))  # noqa: SLF001
    if not text:
        raise AppError("validation.failed", detail="值不能为空", status_code=422)
    return text


def create_manual_item(db: Session, user_id: int, key: str, value: Any) -> dict[str, Any]:
    """手工新增(或"显式恢复"被删除的条目):直接 active,优先级高于推断。"""
    normalized = _validate_key_value(key, value)

    try:
        _require_settings_locked(db, user_id)
        item = repository.get_item_by_key(db, user_id, key)
        if item is None:
            item = MemoryItem(
                user_id=user_id,
                key=key,
                value_json=json.dumps(normalized, ensure_ascii=False),
                source_type=MANUAL,
                status=ACTIVE,
                confirmed_at=_utcnow(),
            )
            db.add(item)
        else:
            if item.status == SUPPRESSED and item.source_type == MANUAL:
                pass
            item.value_json = json.dumps(normalized, ensure_ascii=False)
            item.source_type = MANUAL
            item.status = ACTIVE
            item.confirmed_at = _utcnow()
            item.revision = int(item.revision or 0) + 1
        db.flush()
        db.commit()
    except AppError:
        db.rollback()
        raise
    except Exception:  # noqa: BLE001
        db.rollback()
        raise AppError("memory.save_failed", detail="保存记忆失败", status_code=500)

    profile.rebuild_profile(db, user_id)
    refreshed = repository.get_item_by_key(db, user_id, key)
    return _serialize_item(refreshed, repository.list_sources(db, refreshed.id))


def update_item(db: Session, user_id: int, item_id: int, value: Any) -> dict[str, Any]:
    item = repository.get_item(db, user_id, item_id)
    if item is None:
        raise AppError("memory.not_found", detail="未找到该记忆", status_code=404)

    normalized = _validate_key_value(item.key, value)

    try:
        _require_settings_locked(db, user_id)
        item.value_json = json.dumps(normalized, ensure_ascii=False)
        # 用户手工改过 → 变成 manual,优先级上升
        item.source_type = MANUAL
        item.status = ACTIVE
        item.confirmed_at = item.confirmed_at or _utcnow()
        item.revision = int(item.revision or 0) + 1
        db.commit()
    except AppError:
        db.rollback()
        raise
    except Exception:  # noqa: BLE001
        db.rollback()
        raise AppError("memory.save_failed", detail="保存记忆失败", status_code=500)

    profile.rebuild_profile(db, user_id)
    refreshed = repository.get_item(db, user_id, item_id)
    return _serialize_item(refreshed, repository.list_sources(db, refreshed.id))


def confirm_item(db: Session, user_id: int, item_id: int) -> dict[str, Any]:
    item = repository.get_item(db, user_id, item_id)
    if item is None:
        raise AppError("memory.not_found", detail="未找到该记忆", status_code=404)

    try:
        _require_settings_locked(db, user_id)
        item.status = ACTIVE
        item.confirmed_at = _utcnow()
        item.revision = int(item.revision or 0) + 1
        db.commit()
    except Exception:  # noqa: BLE001
        db.rollback()
        raise AppError("memory.save_failed", detail="确认记忆失败", status_code=500)

    profile.rebuild_profile(db, user_id)
    refreshed = repository.get_item(db, user_id, item_id)
    return _serialize_item(refreshed, repository.list_sources(db, refreshed.id))


def delete_item(db: Session, user_id: int, item_id: int) -> None:
    """抑制条目:清空值、删来源、把来源消息加入排除,防止被重新学回来。"""
    item = repository.get_item(db, user_id, item_id)
    if item is None:
        raise AppError("memory.not_found", detail="未找到该记忆", status_code=404)

    try:
        _require_settings_locked(db, user_id)

        sources = repository.list_sources(db, item.id)
        message_ids = [source.message_id for source in sources if source.message_id]

        for source in sources:
            db.delete(source)
        db.flush()

        for message_id in message_ids:
            repository.add_exclusion(db, user_id, message_id)

        item.status = SUPPRESSED
        item.value_json = "null"
        item.revision = int(item.revision or 0) + 1
        db.commit()
    except Exception:  # noqa: BLE001
        db.rollback()
        raise AppError("memory.delete_failed", detail="删除记忆失败", status_code=500)

    profile.rebuild_profile(db, user_id)


# --------------------------------------------------------------------------- #
# 历史来源与清除
# --------------------------------------------------------------------------- #
def list_history_sources(
    db: Session, user_id: int, *, limit: int = 50, offset: int = 0
) -> list[dict[str, Any]]:
    return repository.list_history_sources(db, user_id, limit=limit, offset=offset)


def exclude_message(db: Session, user_id: int, message_id: int) -> None:
    """排除一条历史来源:加排除 + 删它产生的来源 + 必要时停用相关推断条目。"""
    message = repository.get_owned_message(db, user_id, message_id)
    if message is None:
        raise AppError("memory.not_found", detail="未找到该消息", status_code=404)

    try:
        _require_settings_locked(db, user_id)
        repository.add_exclusion(db, user_id, message_id)
        affected = repository.delete_sources_for_message(db, user_id, message_id)

        for item_id in affected:
            item = repository.get_item(db, user_id, item_id)
            if item is None or item.source_type != INFERRED:
                continue
            remaining = repository.list_sources(db, item.id)
            if not remaining:
                # 没有剩余来源了:推断条目停用(值清空)
                item.status = SUPPRESSED
                item.value_json = "null"
                item.revision = int(item.revision or 0) + 1
        db.commit()
    except Exception:  # noqa: BLE001
        db.rollback()
        raise AppError("memory.delete_failed", detail="排除来源失败", status_code=500)

    profile.rebuild_profile(db, user_id)


def clear_learned_profile(db: Session, user_id: int) -> dict[str, Any]:
    """清除全部历史推断:抑制 inferred 条目、推进学习游标;显式偏好保留。"""
    try:
        row = _require_settings_locked(db, user_id)

        items = list(
            db.scalars(
                select(MemoryItem).where(
                    MemoryItem.user_id == user_id,
                    MemoryItem.source_type == INFERRED,
                )
            )
        )
        for item in items:
            for source in repository.list_sources(db, item.id):
                if source.message_id:
                    repository.add_exclusion(db, user_id, source.message_id)
                db.delete(source)
            item.status = SUPPRESSED
            item.value_json = "null"
            item.revision = int(item.revision or 0) + 1

        row.learning_start_message_id = repository.max_own_message_id(db, user_id)
        _bump(row)
        db.commit()
    except Exception:  # noqa: BLE001
        db.rollback()
        raise AppError("memory.delete_failed", detail="清除学习记忆失败", status_code=500)

    profile.rebuild_profile(db, user_id)
    return {"cleared_items": len(items), **get_settings(db, user_id)}


def clear_history_memory(db: Session, user_id: int) -> dict[str, Any]:
    """停止共享既有历史:**原始聊天保留**,只推进游标并清空画像里的推断部分。"""
    try:
        row = _require_settings_locked(db, user_id)
        row.history_start_message_id = repository.max_own_message_id(db, user_id)
        _bump(row)
        db.commit()
    except Exception:  # noqa: BLE001
        db.rollback()
        raise AppError("memory.delete_failed", detail="清除历史共享失败", status_code=500)

    return {"cleared": True, **get_settings(db, user_id)}


def get_profile(db: Session, user_id: int) -> dict[str, Any]:
    row = repository.get_profile(db, user_id)
    if row is None:
        row = profile.rebuild_profile(db, user_id)
    if row is None:
        return {"summary": "", "profile_json": {}, "version": 0, "updated_at": None}

    try:
        data = json.loads(row.profile_json) if row.profile_json else {}
    except Exception:  # noqa: BLE001
        data = {}

    return {
        "summary": row.summary or "",
        "profile_json": data,
        "version": int(row.version or 0),
        "updated_at": row.updated_at,
    }
