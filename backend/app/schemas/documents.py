"""行程与文档的 Pydantic v2 契约(任务书《AI Agent 文档生成》§5)。

三条设计原则:

1. **先结构、后渲染**:模型只产出 ``ItineraryDraft`` 这种受校验的数据,
   渲染器只接收已校验对象,绝不让模型碰文件系统或执行代码;
2. **来源必须真实**:``SourceNote`` 只能来自服务端已核实的记录,
   模型自己编的 URL 不会变成有效来源;
3. **缺失就写缺失**:没有确切日期就用 ``day_index``,不虚构年月日;
   票价/营业时间等动态事实缺失就留在 ``unknowns`` 里。
"""

from __future__ import annotations

from datetime import date, datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

#: 文档格式(只允许这两种,扩展名由服务端决定)
DocumentFormat = Literal["docx", "pptx"]
#: 文档内容语言
DocumentLanguage = Literal["zh-CN", "en-US"]
#: 活动时间段
ActivityPeriod = Literal["morning", "afternoon", "evening", "unspecified"]
#: 来源类型,必须对应真实服务
SourceType = Literal["user_message", "user_profile", "rag", "amap", "manual"]


class SourceNote(BaseModel):
    """一条可追溯来源。

    ``verified`` 只在服务端确实核对过(工具返回 / 已发布 RAG 片段 / 用户自述)时才为 true。
    """

    model_config = ConfigDict(extra="forbid")

    source_type: SourceType
    source_id: str = Field(min_length=1, max_length=300)
    title: str = Field(default="", max_length=300)
    url: str | None = Field(default=None, max_length=2048)
    retrieved_at: datetime | None = None
    published_at: datetime | None = None
    page_number: int | None = Field(default=None, ge=1)
    verified: bool = False

    @field_validator("url")
    @classmethod
    def _only_http_url(cls, value: str | None) -> str | None:
        """只接受 http(s);模型编造的其它协议一律剔除。"""
        if value is None:
            return None
        text = value.strip()
        if not text:
            return None
        if not text.startswith(("http://", "https://")):
            raise ValueError("来源 URL 只允许 http(s)")
        return text


class TravelLocation(BaseModel):
    """一个地点(城市或具体景点)。"""

    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=1, max_length=160)
    city_name: str | None = Field(default=None, max_length=120)
    adcode: str | None = Field(default=None, max_length=20)
    poi_id: str | None = Field(default=None, max_length=64)
    address: str | None = Field(default=None, max_length=300)


class TravelActivity(BaseModel):
    """一天里的一个活动。"""

    model_config = ConfigDict(extra="forbid")

    period: ActivityPeriod = "unspecified"
    place: TravelLocation | None = None
    title: str = Field(min_length=1, max_length=160)
    description: str = Field(default="", max_length=1200)
    transport_note: str | None = Field(default=None, max_length=300)
    #: 只能是"用户计划预算"或已核实资料里的数字;**不得**冒充官方定价
    estimated_cost: str | None = Field(default=None, max_length=120)
    evidence_ids: list[str] = Field(default_factory=list, max_length=8)


class TravelDay(BaseModel):
    """一天行程。"""

    model_config = ConfigDict(extra="forbid")

    day_index: int = Field(ge=1, le=60)
    #: 用户没给具体日期时必须为 None(渲染时写"日期待定")
    day_date: date | None = None
    city_names: list[str] = Field(default_factory=list, max_length=20)
    theme: str = Field(default="", max_length=150)
    activities: list[TravelActivity] = Field(default_factory=list, max_length=16)


class ItineraryDraft(BaseModel):
    """Word 与 PPT 共用的唯一行程草稿。"""

    model_config = ConfigDict(extra="forbid")

    title: str = Field(min_length=1, max_length=200)
    language: DocumentLanguage = "zh-CN"
    cities: list[TravelLocation] = Field(default_factory=list, max_length=20)
    start_date: date | None = None
    end_date: date | None = None
    travel_days: int = Field(ge=1, le=60)
    travelers: int | None = Field(default=None, ge=1, le=100)
    #: 预算说明(用户计划预算),不当作真实定价
    budget_note: str | None = Field(default=None, max_length=400)
    summary: str = Field(default="", max_length=2000)
    days: list[TravelDay] = Field(min_length=1, max_length=60)
    food_tips: list[str] = Field(default_factory=list, max_length=30)
    practical_tips: list[str] = Field(default_factory=list, max_length=30)
    sources: list[SourceNote] = Field(default_factory=list, max_length=60)
    #: 明确标注"未确定"的字段清单,渲染时会展示出来
    unknowns: list[str] = Field(default_factory=list, max_length=30)

    @model_validator(mode="after")
    def _validate_days(self) -> "ItineraryDraft":
        indexes = [day.day_index for day in self.days]
        if indexes != list(range(1, len(self.days) + 1)):
            raise ValueError("days 必须从 1 开始连续编号")
        if self.travel_days != len(self.days):
            raise ValueError("travel_days 必须等于 days 的数量")
        if self.start_date and self.end_date and self.end_date < self.start_date:
            raise ValueError("end_date 不能早于 start_date")
        # 天数与起止日期冲突时宁可报错,也不静默改用户数据
        if self.start_date and self.end_date:
            span = (self.end_date - self.start_date).days + 1
            if span != self.travel_days:
                raise ValueError(
                    f"起止日期跨 {span} 天,与 travel_days={self.travel_days} 不一致"
                )
        for day in self.days:
            if day.day_date and self.start_date and day.day_date < self.start_date:
                raise ValueError(f"第 {day.day_index} 天的日期早于出发日期")
        return self

    def plain_text(self, max_chars: int = 4000) -> str:
        """给模型/摘要用的纯文本(不用于渲染)。"""
        lines = [self.title]
        if self.cities:
            lines.append("城市:" + "、".join(city.name for city in self.cities))
        lines.append(f"天数:{self.travel_days}")
        if self.start_date:
            lines.append(f"出发:{self.start_date.isoformat()}")
        for day in self.days:
            head = f"第 {day.day_index} 天"
            if day.theme:
                head += f"({day.theme})"
            lines.append(head)
            for activity in day.activities:
                place = activity.place.name if activity.place else ""
                lines.append(f"  - [{activity.period}] {activity.title}{' @ ' + place if place else ''}")
        return "\n".join(lines)[:max_chars]


# --------------------------------------------------------------------------- #
# Tool / API 侧用的轻量结果对象(不含磁盘路径)
# --------------------------------------------------------------------------- #
class DocumentArtifact(BaseModel):
    """返回给前端/模型的 artifact 元数据。**绝不包含 storage_key 或磁盘路径**。"""

    model_config = ConfigDict(extra="forbid")

    id: str
    job_id: str
    filename: str
    format: DocumentFormat
    status: str
    mime_type: str
    size_bytes: int = 0
    created_at: datetime | None = None
    expires_at: datetime | None = None
    download_url: str = ""
    #: 绑定的 assistant 消息(仅本人可见);刷新历史时按它重建附件卡片
    assistant_message_id: int | None = None


class DocumentGenerationOutcome(BaseModel):
    """生成结果:成功带 artifact,失败/需澄清带受控错误码。"""

    model_config = ConfigDict(extra="forbid")

    status: Literal["ready", "needs_clarification", "failed"]
    artifact: DocumentArtifact | None = None
    error_code: str | None = None
    message: str = ""
    missing_fields: list[str] = Field(default_factory=list)
    job_id: str | None = None
