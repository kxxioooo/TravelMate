"""记忆 / 画像 API 的出入参(任务书 §5.4 / §11.2)。

原则:
- 请求体**绝不接受** `user_id`(身份只来自 Cookie JWT);
- 未知字段 ``forbid``,避免客户端偷偷塞字段;
- 分页上限 100,字符串长度与数组长度都有上限;
- key 只允许受控白名单(在 service 层二次校验)。
"""

from __future__ import annotations

from datetime import datetime
from typing import Any, Literal, Optional

from pydantic import BaseModel, ConfigDict, Field, model_validator


class MemorySettingsResponse(BaseModel):
    history_enabled: bool
    profile_learning_enabled: bool
    revision: int = 0


class MemorySettingsPatch(BaseModel):
    """PATCH /memory/settings:两个开关至少给一个。"""

    model_config = ConfigDict(extra="forbid")

    history_enabled: Optional[bool] = None
    profile_learning_enabled: Optional[bool] = None

    @model_validator(mode="after")
    def _at_least_one(self) -> "MemorySettingsPatch":
        if self.history_enabled is None and self.profile_learning_enabled is None:
            raise ValueError("history_enabled / profile_learning_enabled 至少要提供一个")
        return self


class MemorySourceResponse(BaseModel):
    message_id: Optional[int] = None
    source_type: str = "inferred"
    observed_at: Optional[datetime] = None


class MemoryItemResponse(BaseModel):
    id: int
    key: str
    value: Any = None
    source_type: str
    status: str
    confirmed_at: Optional[datetime] = None
    updated_at: Optional[datetime] = None
    sources: list[MemorySourceResponse] = Field(default_factory=list)


class MemoryItemCreateRequest(BaseModel):
    """手工新增/恢复一条记忆(直接 active,优先级高于推断)。"""

    model_config = ConfigDict(extra="forbid")

    key: str = Field(..., min_length=3, max_length=64)
    value: Any = None


class MemoryItemUpdateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    value: Any = None


class MemoryProfileResponse(BaseModel):
    summary: str = ""
    profile_json: dict[str, Any] = Field(default_factory=dict)
    version: int = 0
    updated_at: Optional[datetime] = None


class MemoryHistorySourceResponse(BaseModel):
    """管理页展示的一条历史来源(只含预览,不返回他人数据)。"""

    message_id: int
    conversation_id: int
    created_at: Optional[datetime] = None
    preview: str = ""
    excluded: bool = False


class MemoryClearResponse(BaseModel):
    cleared: bool = True
    history_enabled: bool = False
    profile_learning_enabled: bool = False
    revision: int = 0


ItemStatus = Literal["active", "pending", "suppressed"]
