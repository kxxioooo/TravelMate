"""RAG 路由(任务书《RAG》§11.1 / §11.3)。

只注册三条**普通用户**接口:

    GET  /rag/status
    POST /rag/search
    GET  /rag/citations/{message_id}

**管理路由刻意不注册**:当前用户模型没有管理员角色,把"登录=管理员"当成权限
会直接造成越权。资料导入走服务器上的 CLI(`scripts/rag_ingest.py`),
等真正有角色体系后再开放 `/rag/admin/*`。
"""

from fastapi import APIRouter, Depends, HTTPException, Path, Request, status
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.api.deps import get_current_user
from app.core.config import get_settings
from app.core.locale import resolve_request_locale
from app.db.session import get_db
from app.models.conversation import Conversation
from app.models.knowledge_chunk import KnowledgeChunk
from app.models.knowledge_document import DOC_STATUS_PUBLISHED, KnowledgeDocument
from app.models.message import Message
from app.models.rag_message_citation import RagMessageCitation
from app.models.user import User
from app.schemas.rag import (
    RagCitationsResponse,
    RagSearchRequest,
    RagSearchResponse,
    RagSourceResponse,
    RagStatusResponse,
)

router = APIRouter(prefix="/rag", tags=["rag"])

MESSAGE_NOT_FOUND_DETAIL = "消息不存在"


@router.get("/status", response_model=RagStatusResponse)
def get_rag_status_endpoint(
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> RagStatusResponse:
    """RAG 是否可用(不返回路径/Key/源码信息)。"""
    settings = get_settings()

    enabled = bool(getattr(settings, "rag_enabled", False))
    local_enabled = bool(getattr(settings, "rag_local_enabled", True))
    web_enabled = bool(getattr(settings, "rag_web_enabled", False))

    # 联网必须同时满足:开关开 + Provider 真的可用(有 Key)
    web_search_enabled = False
    if web_enabled:
        try:
            from app.services.rag.web_search_provider import get_search_provider

            web_search_enabled = bool(getattr(get_search_provider(settings), "enabled", False))
        except Exception:  # noqa: BLE001 - 配置异常等同于不可用
            web_search_enabled = False

    document_count = 0
    chunk_count = 0
    try:
        document_count = int(
            db.scalar(
                select(func.count(KnowledgeDocument.id)).where(
                    KnowledgeDocument.status == DOC_STATUS_PUBLISHED
                )
            )
            or 0
        )
        chunk_count = int(
            db.scalar(
                select(func.count(KnowledgeChunk.id)).where(
                    KnowledgeChunk.index_status == "ready"
                )
            )
            or 0
        )
    except Exception:  # noqa: BLE001 - 库里还没有 RAG 表时按 0 处理
        document_count = 0
        chunk_count = 0

    provider_name = str(getattr(settings, "rag_embedding_provider", "") or "")
    notice = None
    if provider_name == "hash":
        notice = "embedding_provider_hash_offline_test_only"

    return RagStatusResponse(
        enabled=enabled,
        local_enabled=local_enabled,
        web_search_enabled=web_search_enabled,
        index_ready=chunk_count > 0,
        document_count=document_count,
        chunk_count=chunk_count,
        embedding_provider=provider_name,
        embedding_model=str(getattr(settings, "rag_embedding_model", "") or ""),
        notice=notice,
    )


@router.post("/search", response_model=RagSearchResponse)
async def search_rag_endpoint(
    payload: RagSearchRequest,
    request: Request,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> RagSearchResponse:
    """检索知识库(调试 / 用户显式触发)。

    路由里**不直接跑向量模型**:全部委托给 ``retrieval_service``,
    并且只返回公开来源,不返回画像或历史原文。
    """
    settings = get_settings()
    if not bool(getattr(settings, "rag_enabled", False)):
        return RagSearchResponse(status="disabled", results=[], total_returned=0)

    locale = resolve_request_locale(request, explicit=payload.locale)

    embedding = None
    vectors = None
    index_version = None
    try:
        from app.services.rag.embedding_provider import get_embedding_provider
        from app.services.rag.vector_store import get_vector_store

        embedding = get_embedding_provider(settings)
        vectors = get_vector_store(settings)
        index_version = str(getattr(embedding, "version", "") or "") or None
        vectors.ensure_collection(int(getattr(embedding, "dim", 1024) or 1024))
    except Exception:  # noqa: BLE001 - 依赖缺失时退回纯 BM25
        embedding = None
        vectors = None

    cities = [{"city_name": payload.city_name}] if payload.city_name else []

    try:
        from app.services.rag import retrieval_service

        outcome = await retrieval_service.retrieve_all(
            payload.query,
            db,
            user_id=current_user.id,
            conversation_cities=cities,
            conversation_id=None,
            locale=locale,
            settings=settings,
            embedding=embedding,
            vectors=vectors,
            index_version=index_version,
            allow_web=bool(payload.latest),
            max_items=payload.top_k,
            max_chars=int(getattr(settings, "rag_max_evidence_chars", 6000) or 6000),
        )
    except Exception as exc:  # noqa: BLE001 - 检索失败给受控错误
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="知识库检索暂时不可用",
        ) from exc

    bundle = outcome.bundle
    results = [
        RagSourceResponse(
            id=item.ordinal,
            source_type=item.source_type,
            source_id=item.source_id,
            title=item.title,
            url=item.source_url,
            snippet=(item.content or "")[:200] or None,
            published_at=item.published_at,
            retrieved_at=item.retrieved_at,
            page_number=item.page_number,
            is_current=item.source_type == "tool",
        )
        for item in bundle.items[: payload.top_k]
    ]

    return RagSearchResponse(
        results=results,
        status=bundle.status if bundle.status in {"ok", "partial", "empty", "unavailable", "disabled"} else "empty",
        warnings=list(bundle.warnings),
        total_returned=len(results),
    )


@router.get("/citations/{message_id}", response_model=RagCitationsResponse)
def get_message_citations_endpoint(
    message_id: int = Path(..., ge=1),
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> RagCitationsResponse:
    """读取某条 assistant 消息保存的引用。

    先 join ``messages -> conversations`` 校验归属;**不存在与不属于本人统一 404**,
    避免用状态码枚举别人的 message_id。
    """
    owned = db.scalar(
        select(Message.id)
        .join(Conversation, Conversation.id == Message.conversation_id)
        .where(Message.id == message_id, Conversation.user_id == current_user.id)
    )
    if owned is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail=MESSAGE_NOT_FOUND_DETAIL
        )

    rows = list(
        db.scalars(
            select(RagMessageCitation)
            .where(RagMessageCitation.message_id == message_id)
            .order_by(RagMessageCitation.ordinal.asc())
        )
    )

    citations = [
        RagSourceResponse(
            id=row.ordinal,
            source_type=row.source_type,
            source_id=row.source_id,
            title=row.title or "",
            url=row.url,
            snippet=row.snippet,
            published_at=row.published_at,
            retrieved_at=row.retrieved_at,
            page_number=row.page_number,
            is_current=bool(row.is_current),
        )
        for row in rows
    ]

    return RagCitationsResponse(message_id=message_id, citations=citations)
