"""RAG 相关 Pydantic Schema(任务书《RAG》§11.2)。

约束:
- ``query`` 长度限制在 2~500;``top_k`` 1~10;
- ``RagStatusResponse`` 只暴露**状态**,不含服务器路径、Key、源码信息;
- 引用响应字段与 chat 的 ``citations`` 完全一致,前端可以复用同一个组件。
"""

from datetime import datetime
from typing import Literal, Optional

from pydantic import BaseModel, ConfigDict, Field

RagSearchStatus = Literal["ok", "partial", "empty", "unavailable", "disabled"]


class RagSearchRequest(BaseModel):
    """调试/资料检索请求。"""

    query: str = Field(..., min_length=2, max_length=500)
    city_name: Optional[str] = Field(default=None, max_length=100)
    latest: bool = False
    top_k: int = Field(default=6, ge=1, le=10)
    locale: Optional[str] = Field(default=None, max_length=16)


class RagSourceResponse(BaseModel):
    """单条来源(URL / 页码 / 日期都可能是 None)。"""

    id: int
    source_type: str
    source_id: str
    title: str = ""
    url: Optional[str] = None
    snippet: Optional[str] = None
    published_at: Optional[datetime] = None
    retrieved_at: Optional[datetime] = None
    page_number: Optional[int] = None
    is_current: bool = False


class RagSearchResponse(BaseModel):
    """检索结果:状态 + 来源 + 警告(警告给调试用,前端可忽略)。"""

    results: list[RagSourceResponse] = Field(default_factory=list)
    status: RagSearchStatus = "empty"
    warnings: list[str] = Field(default_factory=list)
    total_returned: int = 0


class RagStatusResponse(BaseModel):
    """RAG 公开状态。

    只回答"能不能用",不回答"内部怎么实现":
    - ``enabled``:总开关;
    - ``index_ready``:知识库是否有可用索引;
    - ``web_search_enabled``:联网是否真的可用(无 Key 时为 false);
    - ``embedding_provider``:让调用方知道当前用的是真实模型还是降级实现。
    """

    enabled: bool = False
    local_enabled: bool = False
    web_search_enabled: bool = False
    index_ready: bool = False
    document_count: int = 0
    chunk_count: int = 0
    embedding_provider: str = ""
    embedding_model: str = ""
    #: 说明性文字(例如"当前为离线降级 embedding,仅测试用")
    notice: Optional[str] = None


class RagCitationsResponse(BaseModel):
    """某条 assistant 消息保存下来的引用。"""

    model_config = ConfigDict(from_attributes=True)

    message_id: int
    citations: list[RagSourceResponse] = Field(default_factory=list)
