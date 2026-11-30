"""用户助手开关的 HTTP 接口(任务书 v0.3.5 §6.6)。

- 身份只来自 `Depends(get_current_user)`;请求体里没有、也不接受 `user_id`;
- 允许用户**保存**偏好,但响应必须诚实给出 `web_effective/debate_effective` 与原因,
  界面不得把"保存成功"显示成"已经联网/已经在辩论"。
"""

from __future__ import annotations

import logging

from fastapi import APIRouter, Depends
from sqlalchemy.orm import Session

from app.api.deps import get_current_user
from app.core.errors import AppError
from app.db.session import get_db
from app.models.user import User
from app.schemas.assistant_settings import AssistantSettingsPatch, AssistantSettingsResponse
from app.services import assistant_settings_service
from app.services.documents.contracts import DocumentError

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/assistant", tags=["assistant"])


@router.get("/settings", response_model=AssistantSettingsResponse)
def get_assistant_settings_endpoint(
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> AssistantSettingsResponse:
    """返回本人保存值 + 服务端能力 + 本次有效状态。"""
    payload = assistant_settings_service.to_response_payload(db, current_user.id)
    return AssistantSettingsResponse.model_validate(payload)


@router.patch("/settings", response_model=AssistantSettingsResponse)
def patch_assistant_settings_endpoint(
    body: AssistantSettingsPatch,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> AssistantSettingsResponse:
    """只改白名单里的两个开关;DB 失败返回受控错误(UI 不做假成功)。"""
    patch = {
        key: value
        for key, value in body.model_dump(exclude_none=True).items()
        if key in ("web_search_enabled", "multi_agent_debate_enabled", "revision")
    }
    try:
        assistant_settings_service.update_user_settings(db, current_user.id, patch)
        db.commit()
    except DocumentError as exc:
        db.rollback()
        raise AppError(exc.code, detail=exc.message, status_code=409) from exc
    except Exception as exc:  # noqa: BLE001
        db.rollback()
        logger.warning("assistant settings update failed: %s", type(exc).__name__)
        raise AppError(
            "SETTINGS_UNAVAILABLE", detail="设置保存失败,请稍后再试", status_code=503
        ) from exc

    assistant_settings_service.reset_cache_for_user(current_user.id)
    payload = assistant_settings_service.to_response_payload(db, current_user.id)
    return AssistantSettingsResponse.model_validate(payload)
