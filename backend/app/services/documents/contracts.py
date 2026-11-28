"""文档生成模块的内部契约与安全工具(任务书《AI Agent 文档生成》§7.1)。

这里的函数只做"确定性、可测试"的事:
- 格式白名单;
- 安全文件名(去掉路径分隔符、控制字符、`../`);
- 随机后缀,避免可预测的下载文件名;
- 把内部结果收敛成**只含安全字段**的工具返回值(不含磁盘路径)。

文件名/路径安全是这一层最容易被忽略、也最容易被利用的地方,
所以每个函数都单独有测试。
"""

from __future__ import annotations

import re
import unicodedata
import uuid
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Literal, Optional, Protocol, Sequence

DocumentFormat = Literal["docx", "pptx"]

#: 允许的格式与 MIME(服务端固定,不接受前端传)
FORMAT_MIME: dict[str, str] = {
    "docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    "pptx": "application/vnd.openxmlformats-officedocument.presentationml.presentation",
}
FORMAT_SUFFIX: dict[str, str] = {"docx": ".docx", "pptx": ".pptx"}

#: 任务/文件状态
JOB_PENDING = "pending"
JOB_RUNNING = "running"
JOB_SUCCEEDED = "succeeded"
JOB_FAILED = "failed"
JOB_CANCELLED = "cancelled"

DOC_PENDING = "pending"
DOC_READY = "ready"
DOC_FAILED = "failed"
DOC_EXPIRED = "expired"
DOC_DELETED = "deleted"

#: 受控错误码(不允许把 traceback 或异常类名透给前端)
ERROR_DISABLED = "EXPORT_DISABLED"
ERROR_MISSING_FIELDS = "MISSING_FIELDS"
ERROR_INVALID_FORMAT = "INVALID_FORMAT"
ERROR_INVALID_TEMPLATE = "TEMPLATE_INVALID"
ERROR_GENERATION_FAILED = "GENERATION_FAILED"
ERROR_QUOTA_EXCEEDED = "QUOTA_EXCEEDED"
ERROR_INSUFFICIENT_EVIDENCE = "INSUFFICIENT_EVIDENCE"
ERROR_TIMEOUT = "GENERATION_TIMEOUT"
ERROR_STORAGE = "STORAGE_UNAVAILABLE"
ERROR_NOT_FOUND = "NOT_FOUND"
ERROR_NOT_READY = "NOT_READY"
ERROR_EXPIRED = "EXPIRED"

#: 文件名里要剔除的字符:路径分隔符、Windows 保留字符、控制字符
_UNSAFE_FILENAME = re.compile(r'[\\/:*?"<>|\x00-\x1f\x7f]')
#: 连续空白
_SPACES = re.compile(r"\s+")


class DocumentError(RuntimeError):
    """带受控错误码的文档生成异常。"""

    def __init__(self, code: str, message: str = "", *, detail: Optional[str] = None) -> None:
        super().__init__(message or code)
        self.code = code
        self.message = message or code
        #: 仅用于日志/内部排查,**不返回给前端**
        self.detail = detail


def normalize_document_format(value: Any) -> str:
    """只允许 docx / pptx(大小写不敏感),其它一律拒绝。"""
    text = str(value or "").strip().lower().lstrip(".")
    if text not in FORMAT_MIME:
        raise DocumentError(ERROR_INVALID_FORMAT, "只支持 docx 或 pptx")
    return text


def make_safe_title(value: Any, max_chars: int = 80) -> str:
    """把任意标题收敛成安全的文件名片段。

    - 去掉路径分隔符、`..`、控制字符与 Windows 保留字符;
    - 折叠空白;
    - 空结果回退到 ``travel_guide``;
    - 按**字符**(不是字节)截断,避免切坏中文。
    """
    text = unicodedata.normalize("NFKC", str(value or ""))
    text = text.replace("..", "")
    text = _UNSAFE_FILENAME.sub("", text)
    text = _SPACES.sub(" ", text).strip(" .")
    if not text:
        return "travel_guide"
    return text[:max_chars].strip() or "travel_guide"


def make_artifact_filename(title: Any, doc_format: str, random_suffix: Optional[str] = None) -> str:
    """生成下载文件名:``<安全标题>_<随机后缀><扩展名>``。

    随机后缀让文件名不可预测(不能靠猜 URL 拿到别人的文件。
    实际下载仍需 owner 校验,这只是纵深防御)。
    """
    fmt = normalize_document_format(doc_format)
    suffix = (random_suffix or uuid.uuid4().hex[:8]).strip()
    suffix = _UNSAFE_FILENAME.sub("", suffix)[:16] or uuid.uuid4().hex[:8]
    return f"{make_safe_title(title)}_{suffix}{FORMAT_SUFFIX[fmt]}"


def build_download_url(document_id: str) -> str:
    """受控相对 API 路径(不是磁盘路径)。"""
    return f"/api/v1/documents/{document_id}/download"


@dataclass(frozen=True)
class RenderResult:
    """渲染结果(只含服务端需要的元数据)。"""

    path: str
    doc_format: str
    size_bytes: int = 0
    sha256: str = ""
    #: 页数估计(Word 不具备排版引擎,只作参考)
    page_estimate: int = 0
    slide_count: int = 0
    warnings: tuple[str, ...] = field(default_factory=tuple)


@dataclass(frozen=True)
class VerificationResult:
    ok: bool
    detail: str = ""
    page_count: int = 0
    slide_count: int = 0
    text_char_count: int = 0


@dataclass(frozen=True)
class GenerationRequest:
    """内部生成请求。``user_id``/``conversation_id`` **只由服务端注入**。"""

    user_id: int
    conversation_id: int
    request_text: str
    doc_format: DocumentFormat
    locale: str = "zh-CN"
    template_id: Optional[str] = None
    request_message_id: Optional[int] = None
    idempotency_key: str = ""
    turn_id: str = ""


class DocumentRenderer(Protocol):
    """渲染器协议(Word / PPT 各一份实现)。"""

    doc_format: str

    def render(self, draft: Any, output_path: str, template_path: Optional[str] = None) -> RenderResult: ...

    def verify(self, path: str, draft: Any) -> VerificationResult: ...


class ArtifactStorage(Protocol):
    """存储协议(本地私有目录实现,未来可换对象存储)。"""

    def allocate_temp_path(self, user_id: int, job_id: str, doc_format: str) -> str: ...

    def finalize(self, temp_path: str, user_id: int, document_id: str, doc_format: str) -> str: ...

    def open(self, storage_key: str): ...

    def delete(self, storage_key: str) -> bool: ...


def build_safe_tool_result(
    *,
    status: str,
    document_id: Optional[str] = None,
    job_id: Optional[str] = None,
    filename: Optional[str] = None,
    doc_format: Optional[str] = None,
    size_bytes: int = 0,
    created_at: Optional[datetime] = None,
    expires_at: Optional[datetime] = None,
    error_code: Optional[str] = None,
    message: str = "",
    missing_fields: Sequence[str] = (),
) -> dict[str, Any]:
    """构造给模型的工具结果:**只含安全字段**。

    绝不包含 ``storage_key``、绝对路径、用户隐私上下文或 traceback。
    """
    data: dict[str, Any] = {"status": status}

    if status == DOC_READY and document_id:
        data["artifact"] = {
            "id": document_id,
            "job_id": job_id or "",
            "filename": filename or "",
            "format": doc_format or "",
            "mime_type": FORMAT_MIME.get(str(doc_format or ""), ""),
            "size_bytes": int(size_bytes),
            "created_at": created_at.isoformat() if created_at else None,
            "expires_at": expires_at.isoformat() if expires_at else None,
            "download_url": build_download_url(document_id),
        }

    if error_code:
        data["error_code"] = error_code
    if message:
        data["message"] = message
    if missing_fields:
        data["missing_fields"] = list(missing_fields)

    return data
