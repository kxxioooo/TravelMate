"""文档清洗(任务书《RAG》§6.3)。

关键取舍:
- **不做**激进的 NFKC 归一化:那会改变字符数与偏移,导致 chunk 的
  ``char_start/char_end`` 对不上原文。这里只做"安全归一化"(去控制字符、统一换行),
  真正的检索用归一化副本在 tokenizer 里另行处理;
- 去页眉页脚只按"高频重复行"规则,并保留疑似含史实的句子;
- ``sanitize_untrusted_text`` 清掉 HTML/脚本与控制字符,但**不**当作提示词注入的
  完整防护 —— 最终仍把证据标注为不可信数据。
"""

from __future__ import annotations

import hashlib
import re
from collections import Counter
from typing import Any, Optional

#: 连续重复多少行才算页眉/页脚
_BOILERPLATE_MIN_REPEAT = 3
#: 单行长度上限:超过这个长度不可能是一行页眉
_BOILERPLATE_MAX_LINE = 80

_CONTROL_CHARS = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
_SCRIPT_BLOCKS = re.compile(r"<(script|style)[^>]*>.*?</\1>", re.IGNORECASE | re.DOTALL)
_HTML_TAGS = re.compile(r"<[^>]{1,200}>")
_MULTI_SPACE = re.compile(r"[ \t\u00a0]{2,}")
_MULTI_NEWLINE = re.compile(r"\n{3,}")


def normalize_unicode(text: str) -> str:
    """安全归一化:统一换行、去掉控制字符。

    刻意**不用** NFKC:那会改变全角/半角与合字,进而改变字符偏移,
    让 chunk 的 char_start/char_end 与 ``body_text`` 不一致。
    """
    if not text:
        return ""
    value = text.replace("\r\n", "\n").replace("\r", "\n")
    return _CONTROL_CHARS.sub("", value)


def normalize_whitespace(text: str) -> str:
    """折叠多余空格与空行,但保留段落分隔与行首缩进语义。"""
    if not text:
        return ""
    value = _MULTI_SPACE.sub(" ", text)
    value = _MULTI_NEWLINE.sub("\n\n", value)
    lines = [line.rstrip() for line in value.split("\n")]
    return "\n".join(lines).strip()


def strip_boilerplate(text: str) -> str:
    """去掉高频重复的短行(典型页眉/页脚/导航残留)。

    只在"同一短行重复 ≥3 次"时删除,避免误删正文里的强调句。
    """
    if not text:
        return ""

    lines = text.split("\n")
    counter = Counter(
        line.strip()
        for line in lines
        if line.strip() and len(line.strip()) <= _BOILERPLATE_MAX_LINE
    )
    if not counter:
        return text

    repeated = {
        line for line, count in counter.items() if count >= _BOILERPLATE_MIN_REPEAT
    }
    if not repeated:
        return text

    kept = [line for line in lines if line.strip() not in repeated or not line.strip()]
    return "\n".join(kept)


def sanitize_untrusted_text(text: str) -> str:
    """清掉脚本/样式块、HTML 标签与控制字符。

    注意:这只是"降低脏数据",**不能**当作防提示词注入的完整方案;
    证据在喂给模型时仍必须以"不可信参考数据"的身份出现。
    """
    if not text:
        return ""
    value = _SCRIPT_BLOCKS.sub(" ", text)
    value = _HTML_TAGS.sub(" ", value)
    value = normalize_unicode(value)
    return normalize_whitespace(value)


def calculate_sha256(text: str) -> str:
    """对清洗后的内容计算稳定 hash(用于去重与版本比对)。"""
    return hashlib.sha256((text or "").encode("utf-8")).hexdigest()


def clean_document_text(text: str) -> str:
    """入库前的标准清洗链:归一化 → 去样板 → 收敛空白。"""
    return normalize_whitespace(strip_boilerplate(normalize_unicode(text)))


def deduplicate_documents(
    db: Any, content_hash: str, source_url: Optional[str] = None
) -> Optional[Any]:
    """按内容 hash 查重(URL 不是唯一判据:同一篇可能挂在多个域名下)。

    返回已存在的文档行或 None。
    """
    if not content_hash:
        return None

    from sqlalchemy import select

    from app.models.knowledge_document import KnowledgeDocument

    statement = select(KnowledgeDocument).where(
        KnowledgeDocument.content_hash == content_hash,
        KnowledgeDocument.status != "archived",
    )
    # URL 只作为提示,不参与判重;命中多条时取最新一条
    statement = statement.order_by(KnowledgeDocument.id.desc()).limit(1)
    return db.scalar(statement)


__all__ = [
    "calculate_sha256",
    "clean_document_text",
    "deduplicate_documents",
    "normalize_unicode",
    "normalize_whitespace",
    "sanitize_untrusted_text",
    "strip_boilerplate",
]
