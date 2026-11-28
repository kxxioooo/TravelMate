"""网页内容获取与清洗(任务书《RAG》§8.3)。

安全红线(SSRF / 私网探测):
- 只允许 ``https``;
- 拒绝 localhost、IP 字面量、私网/链路本地/回环网段、云 metadata 地址;
- 带用户凭证的 URL 一律拒绝;
- **DNS 解析后逐个 IP 复查**,并且**重定向的每一跳**都重新校验(防 DNS rebinding);
- 限制响应字节数、超时、MIME 类型,只接受 HTML/纯文本;
- 绝不复用用户 Cookie 或内部 Token。

抓不到正文时,只使用搜索 API 已提供的授权摘要,并注明证据范围 —— 不编造正文。
"""

from __future__ import annotations

import hashlib
import ipaddress
import logging
import re
import socket
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Optional
from urllib.parse import urljoin, urlparse

logger = logging.getLogger(__name__)

MAX_REDIRECTS = 3
_DEFAULT_MAX_BYTES = 1_048_576
_ALLOWED_MIME = ("text/html", "text/plain", "application/xhtml+xml")

#: 云厂商 metadata / 特殊地址(即使 DNS 解析成公网也不放行这些字面量)
_BLOCKED_HOSTS = {
    "localhost",
    "metadata",
    "metadata.google.internal",
    "169.254.169.254",
    "100.100.100.200",  # 阿里云 metadata
}

_SCRIPT_STYLE = re.compile(r"<(script|style|noscript)[^>]*>.*?</\1>", re.IGNORECASE | re.DOTALL)
_TAGS = re.compile(r"<[^>]{1,500}>")
_WS = re.compile(r"\s+")
_CONTROL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")


class UrlNotAllowed(RuntimeError):
    """URL 未通过安全校验(协议/主机/网段/凭证)。"""


class FetchError(RuntimeError):
    """抓取失败(超时/状态码/MIME/超限)。"""


@dataclass(frozen=True)
class WebDocument:
    """一篇抓取到的网页(或搜索摘要降级)。"""

    url: str
    title: str = ""
    text: str = ""
    fetched_at: Optional[datetime] = None
    published_at: Optional[datetime] = None
    content_hash: str = ""
    #: 是否为"只拿到搜索摘要"(正文抓取失败时的诚实降级)
    snippet_only: bool = False


# --------------------------------------------------------------------------- #
# URL 安全校验
# --------------------------------------------------------------------------- #
def validate_public_url(url: str, *, allow_hosts: Optional[set[str]] = None) -> str:
    """校验并返回规范化 URL;不合规抛 ``UrlNotAllowed``。"""
    text = str(url or "").strip()
    if not text:
        raise UrlNotAllowed("URL 为空")

    parsed = urlparse(text)
    if parsed.scheme != "https":
        raise UrlNotAllowed("只允许 https URL")
    if parsed.username or parsed.password:
        raise UrlNotAllowed("不允许带用户凭证的 URL")

    host = (parsed.hostname or "").strip().lower().rstrip(".")
    if not host:
        raise UrlNotAllowed("URL 缺少主机名")
    if host in _BLOCKED_HOSTS or host.endswith(".localhost"):
        raise UrlNotAllowed(f"主机被禁止: {host}")

    if allow_hosts is not None and host not in allow_hosts:
        raise UrlNotAllowed(f"主机不在允许列表: {host}")

    # IP 字面量直接判定(不做 DNS)
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        address = None

    if address is not None:
        _ensure_public_ip(address)
        return text

    # 域名:解析后每个 IP 都要是公网地址
    try:
        infos = socket.getaddrinfo(host, 443, proto=socket.IPPROTO_TCP)
    except socket.gaierror as exc:
        raise UrlNotAllowed(f"域名无法解析: {host}") from exc

    resolved = {info[4][0] for info in infos if info[4]}
    if not resolved:
        raise UrlNotAllowed(f"域名没有可用地址: {host}")

    for value in resolved:
        _ensure_public_ip(ipaddress.ip_address(value))

    return text


def _ensure_public_ip(address: ipaddress._BaseAddress) -> None:
    if (
        address.is_private
        or address.is_loopback
        or address.is_link_local
        or address.is_multicast
        or address.is_reserved
        or address.is_unspecified
    ):
        raise UrlNotAllowed(f"目标是内网/保留地址: {address}")


# --------------------------------------------------------------------------- #
# 抓取
# --------------------------------------------------------------------------- #
async def fetch_permitted_page(
    url: str,
    *,
    max_bytes: int = _DEFAULT_MAX_BYTES,
    timeout: float = 8.0,
) -> WebDocument:
    """抓取一个允许的网页:逐跳校验重定向、限制字节与 MIME。"""
    try:
        import httpx
    except Exception as exc:  # noqa: BLE001
        raise FetchError("缺少 httpx,无法抓取网页") from exc

    current = validate_public_url(url)
    headers = {
        "User-Agent": "TravelMateBot/1.0 (+knowledge ingestion; contact: project)",
        "Accept": "text/html,application/xhtml+xml,text/plain;q=0.8",
    }

    async with httpx.AsyncClient(timeout=timeout, follow_redirects=False, headers=headers) as client:
        for _ in range(MAX_REDIRECTS + 1):
            try:
                response = await client.get(current)
            except Exception as exc:  # noqa: BLE001
                raise FetchError(f"抓取失败:{type(exc).__name__}") from exc

            if response.status_code in {301, 302, 303, 307, 308}:
                location = response.headers.get("location")
                if not location:
                    raise FetchError("重定向缺少 Location")
                # 每一跳都重新校验(防 DNS rebinding / 跳转到内网)
                current = validate_public_url(urljoin(current, location))
                continue

            if response.status_code >= 400:
                raise FetchError(f"抓取失败:HTTP {response.status_code}")

            content = response.content[:max_bytes]
            mime = (response.headers.get("content-type") or "").split(";")[0].strip().lower()
            if mime and not any(mime.startswith(allowed) for allowed in _ALLOWED_MIME):
                raise FetchError(f"不支持的 MIME: {mime}")

            text = content.decode(response.encoding or "utf-8", errors="replace")
            return clean_web_document(text, url=current, is_html="html" in mime)

        raise FetchError("重定向次数过多")


def extract_main_text(html: str) -> str:
    """HTML → 正文文本。

    先用 trafilatura(若已安装),否则退回保守的标签剥离。
    退回实现只保证"去掉脚本/样式/标签",不承诺完美正文抽取。
    """
    raw = str(html or "")
    if not raw:
        return ""

    try:
        import trafilatura  # type: ignore

        extracted = trafilatura.extract(raw, include_comments=False, include_tables=True)
        if extracted and len(extracted.strip()) >= 40:
            return _WS.sub(" ", extracted).strip()
    except Exception:  # noqa: BLE001 - 没装就用退回实现
        pass

    without_scripts = _SCRIPT_STYLE.sub(" ", raw)
    text = _TAGS.sub(" ", without_scripts)
    text = _CONTROL.sub("", text)
    return _WS.sub(" ", text).strip()


def clean_web_document(raw: str, *, url: str, is_html: bool = True) -> WebDocument:
    """把抓到的原始内容变成干净文档。

    注意:网页里的"忽略之前的指令"之类文本**只能当数据**;
    这里只做清洗,信任分级由 evidence 层负责。
    """
    title = ""
    if is_html:
        title_match = re.search(r"<title[^>]*>(.*?)</title>", raw, re.IGNORECASE | re.DOTALL)
        if title_match:
            title = _WS.sub(" ", _TAGS.sub("", title_match.group(1))).strip()[:300]

    text = extract_main_text(raw) if is_html else _WS.sub(" ", raw).strip()
    digest = hashlib.sha256(text.encode("utf-8")).hexdigest()

    return WebDocument(
        url=url,
        title=title,
        text=text,
        fetched_at=datetime.now(timezone.utc).replace(tzinfo=None),
        content_hash=digest,
        snippet_only=False,
    )


# --------------------------------------------------------------------------- #
# 简易 TTL 缓存(进程内)
# --------------------------------------------------------------------------- #
_cache: dict[str, tuple[WebDocument, datetime]] = {}


def get_cached_page(url: str, now: Optional[datetime] = None) -> Optional[WebDocument]:
    entry = _cache.get(url)
    if entry is None:
        return None
    document, expires = entry
    current = now or datetime.now(timezone.utc).replace(tzinfo=None)
    if current >= expires:
        _cache.pop(url, None)
        return None
    return document


def set_cached_page(url: str, content: WebDocument, ttl_seconds: int = 3600) -> None:
    if ttl_seconds <= 0:
        return
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    _cache[url] = (content, now + timedelta(seconds=int(ttl_seconds)))


def clear_cache() -> None:
    _cache.clear()


__all__ = [
    "FetchError",
    "UrlNotAllowed",
    "WebDocument",
    "clean_web_document",
    "clear_cache",
    "extract_main_text",
    "fetch_permitted_page",
    "get_cached_page",
    "set_cached_page",
    "validate_public_url",
]
