"""助手开关的请求/响应契约(任务书 v0.3.5 §6.6)。

红线:
- **没有 `user_id` 字段** —— 身份只能来自已认证的 Cookie;
- PATCH 至少一个字段非空,`extra=forbid` 防止夹带其它字段;
- 响应里同时给"用户保存值"和"服务端有效状态",UI 才能显示"已开启但不可用"。
"""

from __future__ import annotations

from datetime import datetime
from typing import Optional

from pydantic import BaseModel, ConfigDict, Field, model_validator


class AssistantSettingsPatch(BaseModel):
    """只允许改这两个开关。"""

    model_config = ConfigDict(extra="forbid")

    web_search_enabled: Optional[bool] = None
    multi_agent_debate_enabled: Optional[bool] = None
    #: 可选:客户端上次看到的 revision(用于并发检测)
    revision: Optional[int] = Field(default=None, ge=0)

    @model_validator(mode="after")
    def _at_least_one(self) -> "AssistantSettingsPatch":
        if self.web_search_enabled is None and self.multi_agent_debate_enabled is None:
            raise ValueError("至少要提供一个开关字段")
        return self


class AssistantSettingsResponse(BaseModel):
    """用户保存值 + 服务端能力 + 本次有效状态。"""

    model_config = ConfigDict(extra="forbid")

    web_search_enabled: bool = False
    multi_agent_debate_enabled: bool = True
    revision: int = 0
    updated_at: Optional[datetime] = None

    #: 服务端是否具备能力(与用户选择无关)
    web_available: bool = False
    debate_available: bool = False
    #: 本次请求真正生效的状态(用户选择 AND 服务端能力)
    web_effective: bool = False
    debate_effective: bool = False
    #: 不可用原因(机器可读,前端按 i18n 显示)
    web_reason: Optional[str] = None
    debate_reason: Optional[str] = None
