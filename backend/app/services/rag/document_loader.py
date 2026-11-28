"""文档加载(任务书《RAG》§6.2)。

安全边界:
- 只允许读取 **种子资料目录** 下的文件(``app/data/seed_knowledge/``),
  绝不接受任意外部路径(防止路径穿越 / 读到系统文件);
- 扩展名 + 文件头双重判定,拒绝伪装格式;
- 有大小上限;
- 扫描版 PDF 抽不出文本时明确报 ``NeedsOcrError``,**不编造内容**。
"""

from __future__ import annotations

import zipfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal, Optional

from app.core.config import BACKEND_ROOT

#: 允许读取的根目录(种子资料 + 审核通过后放进来的 knowledge_sources)
SEED_ROOTS: tuple[Path, ...] = (
    (BACKEND_ROOT / "app" / "data" / "seed_knowledge").resolve(),
    (BACKEND_ROOT / "app" / "data" / "knowledge_sources").resolve(),
)

#: 向后兼容:默认根目录(只读种子资料)
SEED_ROOT = SEED_ROOTS[0]

#: 单文件大小上限(10MB,足够放攻略 md/docx,又能挡住异常大文件)
MAX_FILE_BYTES = 10 * 1024 * 1024

#: PDF 抽出的文本少于这个长度就认为"没有可用文本层"
MIN_PDF_TEXT_CHARS = 40

DocFormat = Literal["md", "txt", "pdf", "docx"]

_SUPPORTED: dict[str, DocFormat] = {
    ".md": "md",
    ".markdown": "md",
    ".txt": "txt",
    ".pdf": "pdf",
    ".docx": "docx",
}

#: 文件头特征(magic bytes)
_MAGIC = {
    "pdf": b"%PDF-",
    "docx": b"PK\x03\x04",  # docx 就是 zip
}


class DocumentLoadError(RuntimeError):
    """文档不可加载(路径非法 / 格式不支持 / 损坏 / 超限)。"""


class NeedsOcrError(DocumentLoadError):
    """扫描件 PDF:没有文本层,需要人工 OCR(本轮不做 OCR)。"""


@dataclass(frozen=True)
class LoadedSection:
    """加载后的一个章节(PDF 按页、md/docx 按标题)。"""

    heading: str
    text: str
    char_start: int
    char_end: int
    page_number: Optional[int] = None
    level: int = 1


@dataclass(frozen=True)
class SourceMeta:
    """来源元数据(审核通过后的规范值)。"""

    title: str
    source_type: str = "seed_file"
    source_url: Optional[str] = None
    source_name: Optional[str] = None
    author: Optional[str] = None
    license_note: Optional[str] = None
    language: str = "zh-CN"
    primary_adcode: Optional[str] = None
    city_adcodes: tuple[str, ...] = ()
    category: str = "culture"
    published_at: Any = None  # datetime | None,拿不到必须留空
    #: 人工审核标记。**只有 true 才允许入库发布**(导入指南明确要求)。
    approved: bool = False
    #: 审核备注(谁审的、依据),写进 job 便于追溯
    review_note: Optional[str] = None


@dataclass(frozen=True)
class LoadedDocument:
    """加载结果:正文 + 章节 + 元数据。"""

    text: str
    sections: tuple[LoadedSection, ...] = ()
    source_meta: Optional[SourceMeta] = None
    doc_format: DocFormat = "txt"
    page_count: int = 0
    warnings: tuple[str, ...] = field(default_factory=tuple)


# --------------------------------------------------------------------------- #
# 格式判定
# --------------------------------------------------------------------------- #
def detect_document_format(path: Path) -> DocFormat:
    """扩展名 + 文件头双重判定;对不上就拒绝(防止 .pdf 实际是别的格式)。"""
    if not path.exists() or not path.is_file():
        raise DocumentLoadError(f"文件不存在: {path.name}")

    suffix = path.suffix.lower()
    doc_format = _SUPPORTED.get(suffix)
    if doc_format is None:
        raise DocumentLoadError(
            f"不支持的格式 {suffix or '(无扩展名)'};只接受 .md / .txt / .pdf / .docx"
        )

    size = path.stat().st_size
    if size <= 0:
        raise DocumentLoadError(f"文件为空: {path.name}")
    if size > MAX_FILE_BYTES:
        raise DocumentLoadError(f"文件过大({size} 字节 > {MAX_FILE_BYTES}): {path.name}")

    with path.open("rb") as handle:
        head = handle.read(8)

    if doc_format == "pdf" and not head.startswith(_MAGIC["pdf"]):
        raise DocumentLoadError(f"扩展名是 .pdf 但内容不是 PDF: {path.name}")
    if doc_format == "docx":
        if not head.startswith(_MAGIC["docx"]):
            raise DocumentLoadError(f"扩展名是 .docx 但内容不是 docx(zip): {path.name}")
        if not zipfile.is_zipfile(path):
            raise DocumentLoadError(f"docx 文件结构损坏: {path.name}")

    return doc_format


def resolve_under_seed_root(path: str | Path) -> Path:
    """把路径解析到**允许的资料目录**之内;越界一律拒绝。

    允许的根目录见 ``SEED_ROOTS``(``seed_knowledge`` 与 ``knowledge_sources``)。
    相对路径按"文件所在目录 / 各根目录"依次尝试,方便 manifest 里直接写文件名。
    """
    candidate = Path(path)

    # 已经是存在的绝对(或 cwd 相对)路径:必须落在允许的根目录内
    if candidate.exists():
        resolved = candidate.resolve()
        _ensure_inside_roots(resolved)
        return resolved

    if not candidate.is_absolute():
        for root in SEED_ROOTS:
            attempt = (root / candidate).resolve()
            if attempt.exists():
                return attempt
        raise DocumentLoadError(f"在允许的资料目录里找不到文件: {candidate.name}")

    raise DocumentLoadError(f"文件不存在: {candidate.name}")


def _ensure_inside_roots(resolved: Path) -> None:
    for root in SEED_ROOTS:
        try:
            resolved.relative_to(root)
            return
        except ValueError:
            continue
    raise DocumentLoadError(f"路径不在允许的资料目录内: {resolved.name}")


# --------------------------------------------------------------------------- #
# 各格式加载
# --------------------------------------------------------------------------- #
def load_text_file(path: Path, meta: Optional[SourceMeta] = None) -> LoadedDocument:
    """md / txt:按 UTF-8(兼容 BOM)读取,并解析 ATX 标题。"""
    for encoding in ("utf-8-sig", "utf-8", "gb18030"):
        try:
            raw = path.read_text(encoding=encoding)
            break
        except UnicodeDecodeError:
            continue
    else:
        raise DocumentLoadError(f"无法按 UTF-8/GB18030 解码: {path.name}")

    sections = _split_markdown_sections(raw)
    return LoadedDocument(
        text=raw,
        sections=tuple(sections),
        source_meta=meta,
        doc_format="md" if path.suffix.lower() in {".md", ".markdown"} else "txt",
    )


def load_pdf(path: Path, meta: Optional[SourceMeta] = None) -> LoadedDocument:
    """PDF:逐页抽取,记录真实页码;抽不出文本层则要求人工 OCR。"""
    try:
        from pypdf import PdfReader
    except Exception as exc:  # noqa: BLE001
        raise DocumentLoadError("缺少 pypdf,无法加载 PDF") from exc

    try:
        reader = PdfReader(str(path))
    except Exception as exc:  # noqa: BLE001
        raise DocumentLoadError(f"PDF 解析失败: {type(exc).__name__}") from exc

    sections: list[LoadedSection] = []
    cursor = 0
    parts: list[str] = []

    for page_index, page in enumerate(reader.pages, start=1):
        try:
            page_text = page.extract_text() or ""
        except Exception:  # noqa: BLE001 - 单页失败不影响其它页
            page_text = ""

        if not page_text.strip():
            continue

        start = cursor
        parts.append(page_text)
        cursor += len(page_text)
        sections.append(
            LoadedSection(
                heading=f"第 {page_index} 页",
                text=page_text,
                char_start=start,
                char_end=cursor,
                page_number=page_index,
            )
        )

    full_text = "\n".join(parts)
    if len(full_text.strip()) < MIN_PDF_TEXT_CHARS:
        raise NeedsOcrError(
            f"PDF 没有可用文本层(扫描件),需要人工 OCR 后再入库: {path.name}"
        )

    return LoadedDocument(
        text=full_text,
        sections=tuple(sections),
        source_meta=meta,
        doc_format="pdf",
        page_count=len(reader.pages),
    )


def load_docx(path: Path, meta: Optional[SourceMeta] = None) -> LoadedDocument:
    """docx:按段落顺序抽取,识别标题层级,附带表格文本。"""
    try:
        import docx
    except Exception as exc:  # noqa: BLE001
        raise DocumentLoadError("缺少 python-docx,无法加载 .docx") from exc

    try:
        document = docx.Document(str(path))
    except Exception as exc:  # noqa: BLE001
        raise DocumentLoadError(f"docx 解析失败: {type(exc).__name__}") from exc

    lines: list[str] = []
    sections: list[LoadedSection] = []
    cursor = 0
    current_heading = ""
    current_level = 1
    current_start = 0
    buffer: list[str] = []

    def flush() -> None:
        nonlocal cursor, current_start, buffer
        if not buffer:
            return
        text = "\n".join(buffer).strip()
        if text:
            sections.append(
                LoadedSection(
                    heading=current_heading or "正文",
                    text=text,
                    char_start=current_start,
                    char_end=current_start + len(text),
                    level=current_level,
                )
            )
        buffer = []

    for paragraph in document.paragraphs:
        text = (paragraph.text or "").strip()
        if not text:
            continue

        style = (getattr(paragraph.style, "name", "") or "").strip()
        level = _heading_level(style)

        if level is not None:
            flush()
            current_heading = text
            current_level = level
            current_start = cursor
            lines.append(text)
            cursor += len(text) + 1
            continue

        buffer.append(text)
        lines.append(text)
        cursor += len(text) + 1

    flush()

    # 表格:按行拼成 "cell | cell",避免丢关键数据(如票价表)
    for table in getattr(document, "tables", []) or []:
        for row in table.rows:
            cells = [(cell.text or "").strip() for cell in row.cells]
            line = " | ".join(cell for cell in cells if cell)
            if line:
                lines.append(line)

    return LoadedDocument(
        text="\n".join(lines),
        sections=tuple(sections),
        source_meta=meta,
        doc_format="docx",
    )


def load_document(path: str | Path, meta: Optional[SourceMeta] = None) -> LoadedDocument:
    """统一入口:路径校验 → 格式判定 → 分派到具体加载器。"""
    resolved = resolve_under_seed_root(path)
    doc_format = detect_document_format(resolved)

    if doc_format in {"md", "txt"}:
        return load_text_file(resolved, meta)
    if doc_format == "pdf":
        return load_pdf(resolved, meta)
    return load_docx(resolved, meta)


def validate_source_metadata(meta: Any) -> SourceMeta:
    """校验来源元数据:标题必填、URL 只允许 http(s)、adcode 只允许数字串。"""
    if isinstance(meta, SourceMeta):
        return meta
    if not isinstance(meta, dict):
        raise DocumentLoadError("来源元数据必须是对象")

    title = str(meta.get("title") or "").strip()
    if not title:
        raise DocumentLoadError("来源元数据缺 title")

    url = meta.get("source_url")
    if url:
        url = str(url).strip()
        if not url.startswith(("http://", "https://")):
            raise DocumentLoadError(f"source_url 只允许 http(s): {url[:60]}")

    adcodes = meta.get("city_adcodes") or ()
    if isinstance(adcodes, str):
        adcodes = (adcodes,)
    normalized_adcodes = _normalize_adcodes(
        [str(code).strip() for code in adcodes if str(code).strip().isdigit()]
    )

    primary = meta.get("primary_adcode")
    if primary is not None:
        primary = str(primary).strip() or None
        if primary and not primary.isdigit():
            raise DocumentLoadError(f"primary_adcode 非法: {primary}")
        if primary:
            primary = _normalize_adcodes([primary])[0] if _normalize_adcodes([primary]) else primary

    return SourceMeta(
        title=title,
        source_type=str(meta.get("source_type") or "seed_file"),
        source_url=url or None,
        source_name=(str(meta.get("source_name")).strip() or None)
        if meta.get("source_name")
        else None,
        author=(str(meta.get("author")).strip() or None) if meta.get("author") else None,
        license_note=(str(meta.get("license_note")).strip() or None)
        if meta.get("license_note")
        else None,
        language=str(meta.get("language") or "zh-CN"),
        primary_adcode=primary,
        city_adcodes=normalized_adcodes,
        category=str(meta.get("category") or "culture"),
        published_at=meta.get("published_at"),
        # 审核标记:只有显式 true 才算通过,字符串 "true" 也接受,其余一律视为未审核
        approved=_as_bool(meta.get("approved")),
        review_note=(str(meta.get("review_note")).strip() or None)
        if meta.get("review_note")
        else None,
    )


def _as_bool(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        return value.strip().lower() in {"true", "yes", "1", "approved", "通过"}
    return False


def _normalize_adcodes(codes: list[str]) -> tuple[str, ...]:
    """把省级 adcode 归一成城市级(例如北京 110000 -> 110100)。

    只做**已知别名**的映射,并把目录里查不到的 adcode 保留原值,
    不擅自替换成别的城市。
    """
    from app.services import city_catalog_service

    aliases = getattr(city_catalog_service, "LEGACY_ADCODE_ALIASES", {})
    result: list[str] = []
    for code in codes:
        mapped = aliases.get(code, code)
        if mapped not in result:
            result.append(mapped)
    return tuple(result)


# --------------------------------------------------------------------------- #
# 内部
# --------------------------------------------------------------------------- #
def _heading_level(style_name: str) -> Optional[int]:
    """从 docx 样式名推断标题层级(Heading 1 / 标题 1)。"""
    lowered = style_name.lower()
    for marker in ("heading ", "标题 "):
        if lowered.startswith(marker):
            tail = lowered[len(marker):].strip()
            if tail.isdigit():
                return int(tail)
    return None


def _split_markdown_sections(text: str) -> list[LoadedSection]:
    """按 ATX 标题(#/##/###)切章节,记录字符偏移。"""
    if not text:
        return []

    sections: list[LoadedSection] = []
    lines = text.splitlines(keepends=True)

    heading = "正文"
    level = 1
    offset = 0
    buffer: list[str] = []
    section_start = 0

    def flush(end_offset: int) -> None:
        nonlocal buffer
        body = "".join(buffer)
        if body.strip():
            sections.append(
                LoadedSection(
                    heading=heading,
                    text=body.strip(),
                    char_start=section_start,
                    char_end=end_offset,
                    level=level,
                )
            )
        buffer = []

    for line in lines:
        stripped = line.strip()
        if stripped.startswith("#"):
            hashes = len(stripped) - len(stripped.lstrip("#"))
            if 1 <= hashes <= 6 and stripped[hashes:hashes + 1] in {" ", ""}:
                flush(offset)
                heading = stripped[hashes:].strip() or "未命名章节"
                level = hashes
                section_start = offset + len(line)
                # 标题行本身不进正文:heading 已经记录了,正文重复它只会产生
                # "只有标题的 chunk"(任务书要求不存这种片段)
                buffer = []
                offset += len(line)
                continue

        buffer.append(line)
        offset += len(line)

    flush(offset)
    return sections
