"""分块(任务书《RAG》§6.4)。

策略:
1. 先按**标题/页**切章节(``parse_heading_sections``),不把不相关章节混进同一个块;
2. 章节内用 ``RecursiveCharacterTextSplitter`` 按中文标点优先级切;
3. **长度单位是字符**,不是 token —— 配置项就叫 ``RAG_CHUNK_SIZE``(字符),
   不允许在文档/日志里把它说成 token;
4. 过短的块在同标题内合并,避免只留一行页眉;
5. ``validate_chunks`` 校验非空、顺序连续、索引唯一。

700 字符 / 120 重叠只是**起始参数**,不是"最优解";调参要跑检索评测(450/700/1000)。
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass, field
from typing import Any, Iterable, Optional, Sequence

from app.services.rag.document_loader import LoadedDocument, LoadedSection

DEFAULT_CHUNK_SIZE = 700
DEFAULT_CHUNK_OVERLAP = 120
#: 小于这个长度的块尝试与同标题的相邻块合并
MIN_CHUNK_CHARS = 80
#: 单块硬上限(防止 splitter 出的块异常长)
MAX_CHUNK_CHARS = 4000

#: 中文优先的分隔符顺序
SEPARATORS = ["\n\n", "\n", "。", "！", "？", "；", ";", "，", ",", " ", ""]


class ChunkingError(RuntimeError):
    """分块失败(参数非法 / 结果为空)。"""


@dataclass(frozen=True)
class Section:
    """章节(标题 + 正文 + 定位信息)。"""

    heading: str
    text: str
    level: int = 1
    page_number: Optional[int] = None
    char_start: Optional[int] = None
    char_end: Optional[int] = None


@dataclass(frozen=True)
class ChunkDraft:
    """待入库的片段草稿。"""

    chunk_index: int
    content: str
    heading_path: str = ""
    page_number: Optional[int] = None
    char_start: Optional[int] = None
    char_end: Optional[int] = None
    language: str = "zh-CN"
    adcodes: tuple[str, ...] = ()
    content_hash: str = ""


def parse_heading_sections(loaded_doc: LoadedDocument) -> list[Section]:
    """把 LoadedDocument 的 sections 规范成 Section 列表(无章节时整篇一块)。"""
    sections: list[Section] = [
        Section(
            heading=item.heading or "正文",
            text=item.text,
            level=getattr(item, "level", 1) or 1,
            page_number=item.page_number,
            char_start=item.char_start,
            char_end=item.char_end,
        )
        for item in loaded_doc.sections
        if (item.text or "").strip()
    ]

    if sections:
        return sections

    body = (loaded_doc.text or "").strip()
    if not body:
        return []
    return [Section(heading="正文", text=body, level=1, char_start=0, char_end=len(body))]


def build_splitter(chunk_size: int = DEFAULT_CHUNK_SIZE, chunk_overlap: int = DEFAULT_CHUNK_OVERLAP):
    """构造 ``RecursiveCharacterTextSplitter``(长度单位:字符)。"""
    if chunk_size <= 0:
        raise ChunkingError("chunk_size 必须大于 0")
    if chunk_overlap < 0 or chunk_overlap >= chunk_size:
        raise ChunkingError("chunk_overlap 必须 >= 0 且小于 chunk_size")

    try:
        from langchain_text_splitters import RecursiveCharacterTextSplitter
    except Exception as exc:  # noqa: BLE001
        raise ChunkingError(
            "缺少 langchain-text-splitters,无法分块:pip install -r requirements-rag.txt"
        ) from exc

    return RecursiveCharacterTextSplitter(
        chunk_size=chunk_size,
        chunk_overlap=chunk_overlap,
        separators=SEPARATORS,
        length_function=len,  # 字符数
        keep_separator=True,
    )


def split_sections(
    sections: Sequence[Section],
    *,
    chunk_size: int = DEFAULT_CHUNK_SIZE,
    chunk_overlap: int = DEFAULT_CHUNK_OVERLAP,
) -> list[ChunkDraft]:
    """章节内局部切分;同标题下的过短块会被合并。"""
    splitter = build_splitter(chunk_size, chunk_overlap)
    drafts: list[ChunkDraft] = []
    index = 0

    for section in sections:
        text = (section.text or "").strip()
        if not text:
            continue

        pieces = splitter.split_text(text) if len(text) > chunk_size else [text]
        pieces = [piece.strip() for piece in pieces if piece and piece.strip()]

        merged: list[str] = []
        for piece in pieces:
            if merged and len(piece) < MIN_CHUNK_CHARS and len(merged[-1]) + len(piece) <= chunk_size:
                merged[-1] = f"{merged[-1]}\n{piece}"
            else:
                merged.append(piece)

        offset = section.char_start or 0
        for piece in merged:
            drafts.append(
                ChunkDraft(
                    chunk_index=index,
                    content=piece[:MAX_CHUNK_CHARS],
                    heading_path=section.heading,
                    page_number=section.page_number,
                    char_start=offset,
                    char_end=offset + len(piece),
                )
            )
            offset += len(piece)
            index += 1

    return drafts


def attach_chunk_metadata(
    chunks: Iterable[ChunkDraft], document_meta: Any
) -> list[ChunkDraft]:
    """把文档级元数据(语言、城市)落到每个片段。"""
    adcodes: tuple[str, ...] = ()
    language = "zh-CN"

    if document_meta is not None:
        raw_adcodes = getattr(document_meta, "city_adcodes", ()) or ()
        adcodes = tuple(str(code) for code in raw_adcodes if str(code).strip())
        if not adcodes:
            primary = getattr(document_meta, "primary_adcode", None)
            adcodes = (str(primary),) if primary else ()
        language = str(getattr(document_meta, "language", "zh-CN") or "zh-CN")

    result: list[ChunkDraft] = []
    for chunk in chunks:
        digest = hashlib.sha256(chunk.content.encode("utf-8")).hexdigest()
        result.append(
            ChunkDraft(
                chunk_index=chunk.chunk_index,
                content=chunk.content,
                heading_path=chunk.heading_path,
                page_number=chunk.page_number,
                char_start=chunk.char_start,
                char_end=chunk.char_end,
                language=chunk.language or language,
                adcodes=chunk.adcodes or adcodes,
                content_hash=digest,
            )
        )
    return result


def validate_chunks(chunks: Sequence[ChunkDraft]) -> None:
    """校验:非空、顺序连续、索引唯一、长度合理。"""
    if not chunks:
        raise ChunkingError("分块结果为空(文档没有可索引的正文)")

    seen: set[int] = set()
    expected = 0
    for chunk in chunks:
        if not (chunk.content or "").strip():
            raise ChunkingError(f"第 {chunk.chunk_index} 块内容为空")
        if chunk.chunk_index in seen:
            raise ChunkingError(f"chunk_index 重复: {chunk.chunk_index}")
        if chunk.chunk_index != expected:
            raise ChunkingError(
                f"chunk_index 不连续:期望 {expected},实际 {chunk.chunk_index}"
            )
        if len(chunk.content) > MAX_CHUNK_CHARS:
            raise ChunkingError(
                f"第 {chunk.chunk_index} 块过长({len(chunk.content)} > {MAX_CHUNK_CHARS})"
            )
        seen.add(chunk.chunk_index)
        expected += 1


def drop_quote_only_chunks(chunks: Sequence[ChunkDraft]) -> list[ChunkDraft]:
    """丢掉"整块都是 Markdown 引用行"的片段,并重新编号。

    真实场景:知识卡片顶部常有一段 ``> 资料类型 / 资料来源 / 许可备注`` 的引用块。
    这些是**元数据**,已经结构化存进 ``knowledge_documents`` 的
    ``source_url`` / ``license_note`` / ``author``;如果还作为正文片段入库,
    就会被检索命中并被当成"证据",既浪费预算又容易误导。
    """
    kept: list[ChunkDraft] = []
    for chunk in chunks:
        lines = [line.strip() for line in (chunk.content or "").splitlines() if line.strip()]
        if lines and all(line.startswith(">") for line in lines):
            continue
        kept.append(chunk)

    return [
        ChunkDraft(
            chunk_index=index,
            content=chunk.content,
            heading_path=chunk.heading_path,
            page_number=chunk.page_number,
            char_start=chunk.char_start,
            char_end=chunk.char_end,
            language=chunk.language,
            adcodes=chunk.adcodes,
            content_hash=chunk.content_hash,
        )
        for index, chunk in enumerate(kept)
    ]


def build_chunks(
    loaded_doc: LoadedDocument,
    *,
    chunk_size: int = DEFAULT_CHUNK_SIZE,
    chunk_overlap: int = DEFAULT_CHUNK_OVERLAP,
) -> list[ChunkDraft]:
    """完整流程:章节 → 切分 → 挂元数据 → 去掉纯引用块 → 校验。"""
    sections = parse_heading_sections(loaded_doc)
    drafts = split_sections(sections, chunk_size=chunk_size, chunk_overlap=chunk_overlap)
    chunks = attach_chunk_metadata(drafts, loaded_doc.source_meta)
    chunks = drop_quote_only_chunks(chunks)
    validate_chunks(chunks)
    return chunks


__all__ = [
    "ChunkDraft",
    "ChunkingError",
    "DEFAULT_CHUNK_OVERLAP",
    "DEFAULT_CHUNK_SIZE",
    "Section",
    "attach_chunk_metadata",
    "build_chunks",
    "build_splitter",
    "parse_heading_sections",
    "split_sections",
    "validate_chunks",
]
