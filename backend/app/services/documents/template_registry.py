"""模板白名单与样式(任务书《AI Agent 文档生成》§7.5)。

设计取舍:
- 初版用**程序式模板**(纯代码构造,不需要外部 .docx/.pptx 素材),
  好处是不依赖二进制模板文件、可复现、样式统一;
- 模板 ID **只认白名单**,前端/模型传任何路径或别的名字都会被拒;
- 样式按语言分开(中文用雅黑,英文用 Calibri),PPT 固定 16:9。

模板版本会写进 `generated_documents.template_version`,便于将来复现旧文件。
"""

from __future__ import annotations

from dataclasses import dataclass

from app.services.documents.contracts import ERROR_INVALID_TEMPLATE, DocumentError

#: 默认模板 ID
TEMPLATE_WORD = "travel_guide_v1"
TEMPLATE_PPT = "travel_slides_v1"

#: 模板版本(改了样式/结构就递增,旧文件仍能追溯)
TEMPLATE_VERSIONS: dict[str, str] = {
    TEMPLATE_WORD: "word-1.0.0",
    TEMPLATE_PPT: "ppt-1.0.0",
}

#: 允许的 (模板, 格式) 组合
_ALLOWED: dict[str, tuple[str, ...]] = {
    "docx": (TEMPLATE_WORD,),
    "pptx": (TEMPLATE_PPT,),
}

#: 默认模板(按格式)
_DEFAULT: dict[str, str] = {"docx": TEMPLATE_WORD, "pptx": TEMPLATE_PPT}


@dataclass(frozen=True)
class TemplateInfo:
    template_id: str
    doc_format: str
    version: str
    #: 是否程序式模板(无需外部文件)
    programmatic: bool = True


@dataclass(frozen=True)
class StyleConfig:
    """中英文两套字体与排版。字号单位 pt。"""

    body_font: str
    heading_font: str
    body_size: int
    heading1_size: int
    heading2_size: int
    title_size: int
    #: Word 页边距(厘米)
    margin_cm: float
    #: PPT 正文字号
    slide_bullet_size: int
    slide_title_size: int
    #: PPT 每页最多几个要点
    max_bullets_per_slide: int = 6


_CN = StyleConfig(
    body_font="Microsoft YaHei",
    heading_font="Microsoft YaHei",
    body_size=10,
    heading1_size=16,
    heading2_size=13,
    title_size=22,
    margin_cm=2.2,
    slide_bullet_size=16,
    slide_title_size=28,
    max_bullets_per_slide=6,
)

_EN = StyleConfig(
    body_font="Calibri",
    heading_font="Calibri",
    body_size=11,
    heading1_size=16,
    heading2_size=13,
    title_size=22,
    margin_cm=2.2,
    slide_bullet_size=16,
    slide_title_size=28,
    max_bullets_per_slide=6,
)


def load_render_style(locale: str = "zh-CN") -> StyleConfig:
    """按语言返回样式;只影响**新生成**的文件,不改任何历史记录。"""
    return _EN if str(locale or "").lower().startswith("en") else _CN


def list_allowed_templates(doc_format: str | None = None) -> list[TemplateInfo]:
    """列出白名单模板(可只列某格式)。"""
    formats = [doc_format] if doc_format else list(_ALLOWED)
    out: list[TemplateInfo] = []
    for fmt in formats:
        for template_id in _ALLOWED.get(fmt, ()):
            out.append(
                TemplateInfo(
                    template_id=template_id,
                    doc_format=fmt,
                    version=TEMPLATE_VERSIONS.get(template_id, "unknown"),
                )
            )
    return out


def resolve_template(
    template_id: str | None, doc_format: str, locale: str = "zh-CN"
) -> TemplateInfo:
    """解析模板 ID:空值取默认;非白名单一律拒绝(不允许传路径)。"""
    fmt = str(doc_format or "").strip().lower()
    if fmt not in _ALLOWED:
        raise DocumentError(ERROR_INVALID_TEMPLATE, f"不支持的格式:{doc_format}")

    chosen = (str(template_id).strip() if template_id else "") or _DEFAULT[fmt]
    if chosen not in _ALLOWED[fmt]:
        allowed = ", ".join(_ALLOWED[fmt])
        raise DocumentError(
            ERROR_INVALID_TEMPLATE, f"模板 {chosen!r} 不在允许列表({allowed})"
        )

    return TemplateInfo(
        template_id=chosen,
        doc_format=fmt,
        version=TEMPLATE_VERSIONS.get(chosen, "unknown"),
    )


def get_template_version(template_id: str) -> str:
    return TEMPLATE_VERSIONS.get(str(template_id or ""), "unknown")


def validate_template(path: str | None, doc_format: str) -> bool:
    """程序式模板不需要外部文件;传了路径就必须是可打开的真实 Office 文件。"""
    if path is None:
        return True

    fmt = str(doc_format or "").lower()
    try:
        if fmt == "docx":
            import docx

            docx.Document(str(path))
        elif fmt == "pptx":
            from pptx import Presentation

            Presentation(str(path))
        else:
            return False
        return True
    except Exception:  # noqa: BLE001 - 打不开就算非法模板
        return False
