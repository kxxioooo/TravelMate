"""记忆 / 画像路由(任务书 §5.4)。

    GET    /api/v1/memory/settings
    PATCH  /api/v1/memory/settings
    GET    /api/v1/memory/profile
    GET    /api/v1/memory/items
    POST   /api/v1/memory/items
    PATCH  /api/v1/memory/items/{item_id}
    POST   /api/v1/memory/items/{item_id}/confirm
    DELETE /api/v1/memory/items/{item_id}
    GET    /api/v1/memory/history-sources
    DELETE /api/v1/memory/history-sources/{message_id}
    POST   /api/v1/memory/clear-learned
    POST   /api/v1/memory/clear-history

所有接口都要求登录,user_id 只来自 ``current_user.id``;
越权访问别人的 item/message 统一 404(不暴露存在性)。
"""

from typing import Optional

from fastapi import APIRouter, Depends, Query, Response, status
from sqlalchemy.orm import Session

from app.api.deps import get_current_user
from app.db.session import get_db
from app.models.user import User
from app.schemas.memory import (
    MemoryClearResponse,
    MemoryHistorySourceResponse,
    MemoryItemCreateRequest,
    MemoryItemResponse,
    MemoryItemUpdateRequest,
    MemoryProfileResponse,
    MemorySettingsPatch,
    MemorySettingsResponse,
    MemorySourceResponse,
)
from app.services.memory import service as memory_service

router = APIRouter(prefix="/memory", tags=["memory"])


@router.get("/settings", response_model=MemorySettingsResponse)
def get_memory_settings(
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> MemorySettingsResponse:
    return MemorySettingsResponse(**memory_service.get_settings(db, current_user.id))


@router.patch("/settings", response_model=MemorySettingsResponse)
def patch_memory_settings(
    payload: MemorySettingsPatch,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> MemorySettingsResponse:
    data = memory_service.update_settings(
        db,
        current_user.id,
        history_enabled=payload.history_enabled,
        profile_learning_enabled=payload.profile_learning_enabled,
    )
    return MemorySettingsResponse(**data)


@router.get("/profile", response_model=MemoryProfileResponse)
def get_memory_profile(
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> MemoryProfileResponse:
    return MemoryProfileResponse(**memory_service.get_profile(db, current_user.id))


@router.get("/items", response_model=list[MemoryItemResponse])
def list_memory_items(
    item_status: Optional[str] = Query(default=None, alias="status", max_length=16),
    limit: int = Query(default=50, ge=1, le=100),
    offset: int = Query(default=0, ge=0),
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> list[MemoryItemResponse]:
    rows = memory_service.list_items(
        db, current_user.id, status=item_status, limit=limit, offset=offset
    )
    return [
        MemoryItemResponse(
            **{**row, "sources": [MemorySourceResponse(**src) for src in row.get("sources", [])]}
        )
        for row in rows
    ]


@router.post("/items", response_model=MemoryItemResponse, status_code=status.HTTP_201_CREATED)
def create_memory_item(
    payload: MemoryItemCreateRequest,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> MemoryItemResponse:
    row = memory_service.create_manual_item(db, current_user.id, payload.key, payload.value)
    return MemoryItemResponse(
        **{**row, "sources": [MemorySourceResponse(**src) for src in row.get("sources", [])]}
    )


@router.patch("/items/{item_id}", response_model=MemoryItemResponse)
def update_memory_item(
    item_id: int,
    payload: MemoryItemUpdateRequest,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> MemoryItemResponse:
    row = memory_service.update_item(db, current_user.id, item_id, payload.value)
    return MemoryItemResponse(
        **{**row, "sources": [MemorySourceResponse(**src) for src in row.get("sources", [])]}
    )


@router.post("/items/{item_id}/confirm", response_model=MemoryItemResponse)
def confirm_memory_item(
    item_id: int,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> MemoryItemResponse:
    row = memory_service.confirm_item(db, current_user.id, item_id)
    return MemoryItemResponse(
        **{**row, "sources": [MemorySourceResponse(**src) for src in row.get("sources", [])]}
    )


@router.delete("/items/{item_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_memory_item(
    item_id: int,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> Response:
    memory_service.delete_item(db, current_user.id, item_id)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.get("/history-sources", response_model=list[MemoryHistorySourceResponse])
def list_memory_history_sources(
    limit: int = Query(default=50, ge=1, le=100),
    offset: int = Query(default=0, ge=0),
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> list[MemoryHistorySourceResponse]:
    rows = memory_service.list_history_sources(db, current_user.id, limit=limit, offset=offset)
    return [MemoryHistorySourceResponse(**row) for row in rows]


@router.delete("/history-sources/{message_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_memory_history_source(
    message_id: int,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> Response:
    memory_service.exclude_message(db, current_user.id, message_id)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.post("/clear-learned", response_model=MemoryClearResponse)
def clear_learned_memory(
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> MemoryClearResponse:
    memory_service.clear_learned_profile(db, current_user.id)
    return MemoryClearResponse(**memory_service.get_settings(db, current_user.id))


@router.post("/clear-history", response_model=MemoryClearResponse)
def clear_history_memory(
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> MemoryClearResponse:
    memory_service.clear_history_memory(db, current_user.id)
    return MemoryClearResponse(**memory_service.get_settings(db, current_user.id))
