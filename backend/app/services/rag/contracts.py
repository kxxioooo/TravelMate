"""RAG 的对外契约(任务书《RAG》§6.1 / §7)。

这里的 DTO 与 Protocol 是**边界**:上层(Agent / API)只依赖这些类型,
不直接接触 Milvus、FlagEmbedding 或任何具体实现。

设计红线:
1. ``user_id`` 只留在服务端授权层,绝不进入可序列化的 DTO;
2. 送进模型的内容只保留必要字段(文本、来源、时间、来源编号),不含内部 ID 链;
3. 检索结果的"可追溯"= 能追到真实存在的来源,**不等于**该来源一定正确。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Optional, Protocol, Sequence, runtime_checkable


# --------------------------------------------------------------------------- #
# 基础 DTO
# --------------------------------------------------------------------------- #
@dataclass(frozen=True)
class CityTag:
    """会话城市标签(软提示,不是检索白名单)。"""

    city_name: str
    adcode: str = ""

    def to_payload(self) -> dict[str, str]:
        return {"city_name": self.city_name, "adcode": self.adcode}


@dataclass(frozen=True)
class KnowledgeHit:
    """一条知识命中(只描述"哪个片段、来自哪、多少分")。"""

    chunk_id: int
    document_id: int
    content: str
    score: float = 0.0
    title: str = ""
    source_url: Optional[str] = None
    source_name: Optional[str] = None
    category: str = ""
    language: str = "zh-CN"
    page_number: Optional[int] = None
    published_at: Optional[datetime] = None
    fetched_at: Optional[datetime] = None
    city_adcodes: tuple[str, ...] = ()
    #: local(本地知识库)/ web(联网)/ history / preference
    source_type: str = "local"

    def to_payload(self) -> dict[str, Any]:
        return {
            "chunk_id": self.chunk_id,
            "document_id": self.document_id,
            "content": self.content,
            "score": round(float(self.score), 4),
            "title": self.title,
            "source_url": self.source_url,
            "source_name": self.source_name,
            "category": self.category,
            "language": self.language,
            "page_number": self.page_number,
            "published_at": self.published_at.isoformat() if self.published_at else None,
            "fetched_at": self.fetched_at.isoformat() if self.fetched_at else None,
            "city_adcodes": list(self.city_adcodes),
            "source_type": self.source_type,
        }


@dataclass(frozen=True)
class RetrievalRequest:
    """一次检索请求。``user_id`` 刻意**不在这里**。"""

    question: str
    city_tags: tuple[CityTag, ...] = ()
    locale: str = "zh-CN"
    profile: Optional[dict[str, Any]] = None
    top_k: int = 6
    #: 是否允许联网(还要看全局开关与 Provider 是否可用)
    allow_web: bool = False


@dataclass(frozen=True)
class EvidenceItem:
    """喂给模型的一条证据(编号 + 文本 + 来源)。"""

    ordinal: int
    content: str
    source_type: str
    source_id: str
    title: str = ""
    source_url: Optional[str] = None
    page_number: Optional[int] = None
    published_at: Optional[datetime] = None
    retrieved_at: Optional[datetime] = None

    def to_payload(self) -> dict[str, Any]:
        return {
            "id": self.ordinal,
            "content": self.content,
            "source_type": self.source_type,
            "title": self.title,
            "source_url": self.source_url,
            "page_number": self.page_number,
            "published_at": self.published_at.isoformat() if self.published_at else None,
            "retrieved_at": self.retrieved_at.isoformat() if self.retrieved_at else None,
        }


@dataclass(frozen=True)
class EvidenceBundle:
    """本轮全部证据 + 引用映射(后续文档导出/多模型共享也消费它)。"""

    items: tuple[EvidenceItem, ...] = ()
    #: 是否真的发生了检索(避免谎称"已查询")
    searched: bool = False
    #: 检索状态:ok / disabled / empty / unavailable
    status: str = "empty"
    warnings: tuple[str, ...] = ()
    #: 实时事实(天气/价格等)是否存在;存在时证据不得覆盖它们
    has_realtime_facts: bool = False
    metadata: dict[str, Any] = field(default_factory=dict)

    def to_payload(self) -> dict[str, Any]:
        return {
            "evidence": [item.to_payload() for item in self.items],
            "searched": self.searched,
            "status": self.status,
            "warnings": list(self.warnings),
            "has_realtime_facts": self.has_realtime_facts,
        }


@dataclass(frozen=True)
class RagCitation:
    """前端展示用的引用(与 chat 响应的 ``citations`` 字段一致)。"""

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

    def to_payload(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "source_type": self.source_type,
            "source_id": self.source_id,
            "title": self.title,
            "url": self.url,
            "snippet": self.snippet,
            "published_at": self.published_at.isoformat() if self.published_at else None,
            "retrieved_at": self.retrieved_at.isoformat() if self.retrieved_at else None,
            "page_number": self.page_number,
            "is_current": self.is_current,
        }


# --------------------------------------------------------------------------- #
# Protocol:实现可替换(测试用假实现,生产用真实现)
# --------------------------------------------------------------------------- #
@runtime_checkable
class EmbeddingProvider(Protocol):
    """文本 → 向量。``version`` 参与 collection 命名与 vector_id 生成。"""

    dim: int
    version: str

    def encode_documents(self, texts: Sequence[str]) -> list[list[float]]: ...

    def encode_query(self, text: str) -> list[float]: ...


@runtime_checkable
class VectorStore(Protocol):
    """向量库最小接口(只存可重建的向量)。"""

    def ensure_collection(self, dim: int) -> None: ...

    def upsert(self, rows: Sequence[dict[str, Any]]) -> int: ...

    def search(
        self, vector: Sequence[float], *, top_k: int, filter_expr: Optional[str] = None
    ) -> list[dict[str, Any]]: ...

    def delete(self, vector_ids: Sequence[str]) -> int: ...

    def count(self) -> int: ...


@runtime_checkable
class KnowledgeRetriever(Protocol):
    """知识检索器(本地 / 联网 / 将来的向量库都实现它)。"""

    async def retrieve(self, request: RetrievalRequest) -> list[KnowledgeHit]: ...
