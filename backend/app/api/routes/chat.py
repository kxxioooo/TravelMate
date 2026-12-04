"""Chat 路由(§36):

    GET  /api/v1/conversations/{id}/messages   该会话的全部最终消息
    POST /api/v1/conversations/{id}/messages   发一条用户消息,跑一次 Agent,拿回问答结果

Route 不自己写 Agent 逻辑:全部委托 agent_service.handle_user_message()。
两个接口都要求登录,并且先做会话所有权校验(不属于当前用户 -> 404)。
v0.3 使用普通 HTTP Request/Response,不做流式输出(§22)。

v0.3.1(契约 §1 / §8):
- locale 优先级 = body.locale > Accept-Language > zh-CN;
- locale **只影响本次新生成的 assistant 回答**,历史 `messages.content` 永不改写;
- 返回结构不变(user_message / assistant_message / activities)。
"""

from fastapi import APIRouter, Depends, HTTPException, Path, Request, status
from fastapi.responses import StreamingResponse
from sqlalchemy.orm import Session

from app.api.deps import get_current_user
from app.api.routes.conversations import _require_owned_conversation
from app.core.locale import resolve_request_locale
from app.db.session import get_db
from app.models.user import User
from app.schemas.chat import ChatMessageResponse, ChatSendRequest, ChatSendResponse
from app.services import agent_service, conversation_service
from app.services.deepseek_client import DeepSeekError

router = APIRouter(prefix="/conversations", tags=["chat"])

EMPTY_CONTENT_DETAIL = "消息内容不能为空"
AGENT_UNAVAILABLE_DETAIL = "AI 助手暂时不可用,请稍后重试"

SSE_HEADERS = {
    "Cache-Control": "no-cache, no-transform",
    "X-Accel-Buffering": "no",
}


@router.get("/{conversation_id}/messages", response_model=list[ChatMessageResponse])
def get_messages_endpoint(
    conversation_id: int = Path(..., ge=1),
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> list[ChatMessageResponse]:
    """读取会话消息(时间正序):先验证会话属于当前用户,再查 messages。

    历史消息一律原样返回:切语言不重写、不批量翻译(契约 §10)。
    """
    conversation = _require_owned_conversation(db, current_user.id, conversation_id)
    messages = conversation_service.get_conversation_messages(db, conversation.id)
    return [ChatMessageResponse.model_validate(message) for message in messages]


@router.post("/{conversation_id}/messages", response_model=ChatSendResponse)
async def send_message_endpoint(
    payload: ChatSendRequest,
    request: Request,
    conversation_id: int = Path(..., ge=1),
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> ChatSendResponse:
    """发送一条用户消息:Agent 可能调用多个工具,最后返回最终回答 + Activity。

    整体失败时:用户消息保留,绝不返回虚假的 assistant 成功消息,只给可重试错误。
    """
    conversation = _require_owned_conversation(db, current_user.id, conversation_id)

    content = (payload.content or "").strip()
    if not content:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=EMPTY_CONTENT_DETAIL
        )

    locale = resolve_request_locale(request, explicit=payload.locale)

    try:
        result = await agent_service.handle_user_message(
            db, current_user, conversation, content, locale=locale
        )
    except (DeepSeekError, agent_service.AgentError) as exc:
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY, detail=AGENT_UNAVAILABLE_DETAIL
        ) from exc

    return ChatSendResponse(
        user_message=ChatMessageResponse.model_validate(result["user_message"]),
        assistant_message=ChatMessageResponse.model_validate(result["assistant_message"]),
        activities=result["activities"],
        # 只有真正检索到证据时才非空;没有证据就是空数组,绝不虚构引用
        citations=result.get("citations") or [],
        # 只在工具真实生成并落库成功时才有值;绝不根据回答文本猜测文件
        artifacts=result.get("artifacts") or [],
    )


@router.post("/{conversation_id}/messages/stream")
async def stream_message_endpoint(
    payload: ChatSendRequest,
    request: Request,
    conversation_id: int = Path(..., ge=1),
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> StreamingResponse:
    """SSE 流式问答(任务书 §4.7)。

    先在请求级 session 里完成鉴权 + 会话归属 + content 校验,再返回
    StreamingResponse;真正的 Agent 执行在 ``stream_conversation_message``
    内部用独立 Session 完成(见 §4.7 的 session 生命周期约束)。
    """
    _require_owned_conversation(db, current_user.id, conversation_id)

    content = (payload.content or "").strip()
    if not content:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=EMPTY_CONTENT_DETAIL
        )

    locale = resolve_request_locale(request, explicit=payload.locale)

    return StreamingResponse(
        agent_service.stream_conversation_message(
            current_user.id, conversation_id, content, locale=locale
        ),
        media_type="text/event-stream",
        headers=SSE_HEADERS,
    )
