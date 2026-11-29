"""PowerPoint 渲染器(任务书《AI Agent 文档生成》§7.7)。

结构:封面 → 行程概览 → 每天一页(活动过多自动分页)→ 注意事项 → 来源页。
默认**只放文本与形状**,不下载任何网络图片(图片许可与安全风险太高)。

排版策略:
- 16:9(13.333 × 7.5 英寸);
- 每页最多 6 个要点,超出就分页,而不是把字号压到看不清;
- `fit_text_to_box()` 按预估行数与最长行估算字号,避免溢出。
"""

from __future__ import annotations

import hashlib
from pathlib import Path
from typing import Iterable, Optional

from app.schemas.documents import ItineraryDraft, SourceNote, TravelDay
from app.services.documents.contracts import (
    ERROR_GENERATION_FAILED,
    DocumentError,
    RenderResult,
    VerificationResult,
)
from app.services.documents.template_registry import StyleConfig, load_render_style
from app.services.documents.word_renderer import (
    PERIOD_LABELS,
    TEXT,
    _date_range_text,
    _period_label,
    _texts,
)

#: 16:9 画布尺寸(英寸)
SLIDE_WIDTH_IN = 13.333
SLIDE_HEIGHT_IN = 7.5
#: 内容区边距(英寸)
MARGIN_IN = 0.6


def init_presentation(template_path: Optional[str] = None):
    """载入模板(16:9)或新建 16:9 空白演示文稿。"""
    from pptx import Presentation
    from pptx.util import Inches

    if template_path:
        try:
            presentation = Presentation(str(template_path))
        except Exception as exc:  # noqa: BLE001
            raise DocumentError(
                ERROR_GENERATION_FAILED, "PPT 模板无法打开", detail=str(exc)
            ) from exc
    else:
        presentation = Presentation()
        presentation.slide_width = Inches(SLIDE_WIDTH_IN)
        presentation.slide_height = Inches(SLIDE_HEIGHT_IN)

    return presentation


def apply_slide_theme(presentation, locale: str = "zh-CN") -> StyleConfig:
    """统一尺寸与字体(不改模板母版结构,只在写入文字时指定字体)。"""
    from pptx.util import Inches

    presentation.slide_width = Inches(SLIDE_WIDTH_IN)
    presentation.slide_height = Inches(SLIDE_HEIGHT_IN)
    return load_render_style(locale)


def _blank_slide(presentation):
    """尽量用空白版式,避免模板占位符与我们的文本框重叠。"""
    from pptx.enum.shapes import PP_PLACEHOLDER

    layout_index = 6
    for index, layout in enumerate(presentation.slide_layouts):
        placeholders = [
            shape for shape in layout.placeholders if shape.placeholder_format.type != PP_PLACEHOLDER.DATE
        ]
        if not placeholders:
            layout_index = index
            break
    return presentation.slides.add_slide(presentation.slide_layouts[layout_index])


def _add_textbox(slide, *, left_in, top_in, width_in, height_in, text, size, bold=False, font="Microsoft YaHei"):
    from pptx.util import Inches, Pt

    box = slide.shapes.add_textbox(
        Inches(left_in), Inches(top_in), Inches(width_in), Inches(height_in)
    )
    frame = box.text_frame
    frame.word_wrap = True
    paragraph = frame.paragraphs[0]
    run = paragraph.add_run()
    run.text = text
    run.font.size = Pt(size)
    run.font.bold = bold
    # 中文字体同样要显式指定,否则会退回默认字体
    run.font.name = font
    return box


def fit_text_to_box(frame, text: str, max_lines: int, base_size: int, min_size: int = 11) -> None:
    """按行数估算缩小字号;不做精确排版(没有 Office 引擎)。"""
    from pptx.util import Pt

    lines = max(1, len(text.split("\n")))
    longest = max((len(line) for line in text.split("\n")), default=0)
    # 粗略:每行可容纳约 46 个中文字符(16pt 下)
    estimated_lines = max(lines, (longest + 45) // 46)
    size = base_size
    if estimated_lines > max_lines:
        ratio = max_lines / float(estimated_lines)
        size = max(min_size, int(base_size * ratio))
    for paragraph in frame.paragraphs:
        for run in paragraph.runs:
            run.font.size = Pt(size)


def add_title_slide(presentation, draft: ItineraryDraft, style: StyleConfig):
    texts = _texts(draft.language)
    slide = _blank_slide(presentation)

    _add_textbox(
        slide,
        left_in=MARGIN_IN,
        top_in=2.3,
        width_in=SLIDE_WIDTH_IN - MARGIN_IN * 2,
        height_in=1.6,
        text=draft.title,
        size=style.slide_title_size + 6,
        bold=True,
        font=style.heading_font,
    )

    bits: list[str] = []
    if draft.cities:
        bits.append(" / ".join(city.name for city in draft.cities))
    bits.append(f"{texts['days_label']}: {draft.travel_days}")
    bits.append(_date_range_text(draft, texts["undetermined"]))
    _add_textbox(
        slide,
        left_in=MARGIN_IN,
        top_in=4.1,
        width_in=SLIDE_WIDTH_IN - MARGIN_IN * 2,
        height_in=1.0,
        text=" · ".join(bits),
        size=style.slide_bullet_size + 2,
        font=style.body_font,
    )
    return slide


def add_overview_slide(presentation, draft: ItineraryDraft, style: StyleConfig):
    texts = _texts(draft.language)
    slide = _blank_slide(presentation)

    _add_textbox(
        slide, left_in=MARGIN_IN, top_in=0.4,
        width_in=SLIDE_WIDTH_IN - MARGIN_IN * 2, height_in=0.8,
        text=texts["overview"], size=style.slide_title_size, bold=True, font=style.heading_font,
    )

    lines: list[str] = []
    if draft.cities:
        lines.append(f"{texts['cities_label']}: " + " / ".join(city.name for city in draft.cities))
    lines.append(f"{texts['days_label']}: {draft.travel_days}")
    lines.append(f"{texts['dates_label']}: " + _date_range_text(draft, texts["undetermined"]))
    if draft.travelers:
        lines.append(f"{texts['travelers_label']}: {draft.travelers}")
    if draft.budget_note:
        lines.append(f"{texts['budget_label']}: {draft.budget_note}")
    for day in draft.days:
        theme = day.theme or texts["no_activity"]
        lines.append(f"{texts['day'].format(n=day.day_index)}: {theme}")

    from pptx.util import Inches

    box = slide.shapes.add_textbox(
        Inches(MARGIN_IN), Inches(1.3),
        Inches(SLIDE_WIDTH_IN - MARGIN_IN * 2), Inches(SLIDE_HEIGHT_IN - 2.0),
    )
    frame = box.text_frame
    frame.word_wrap = True
    for index, line in enumerate(lines[: style.max_bullets_per_slide * 2]):
        paragraph = frame.paragraphs[0] if index == 0 else frame.add_paragraph()
        paragraph.text = "• " + line
    fit_text_to_box(frame, "\n".join(lines), max_lines=12, base_size=style.slide_bullet_size)
    return slide


def add_day_slides(presentation, day: TravelDay, draft: ItineraryDraft, style: StyleConfig) -> list:
    """每天一页;活动超过上限就拆成两页(不硬塞)。"""
    from pptx.util import Inches

    texts = _texts(draft.language)
    chunks: list[list] = []
    current: list = []
    for activity in day.activities:
        current.append(activity)
        if len(current) >= style.max_bullets_per_slide:
            chunks.append(current)
            current = []
    if current or not chunks:
        chunks.append(current)

    slides = []
    for page_index, activities in enumerate(chunks):
        slide = _blank_slide(presentation)
        heading = texts["day"].format(n=day.day_index)
        if day.theme:
            heading = f"{heading} · {day.theme}"
        if len(chunks) > 1:
            heading = f"{heading} ({page_index + 1}/{len(chunks)})"

        _add_textbox(
            slide, left_in=MARGIN_IN, top_in=0.35,
            width_in=SLIDE_WIDTH_IN - MARGIN_IN * 2, height_in=0.8,
            text=heading, size=style.slide_title_size - 2, bold=True, font=style.heading_font,
        )

        meta: list[str] = []
        if day.city_names:
            meta.append(" / ".join(day.city_names))
        meta.append(day.day_date.isoformat() if day.day_date else texts["undetermined"])
        _add_textbox(
            slide, left_in=MARGIN_IN, top_in=1.15,
            width_in=SLIDE_WIDTH_IN - MARGIN_IN * 2, height_in=0.4,
            text=" · ".join(meta), size=style.slide_bullet_size - 4, font=style.body_font,
        )

        box = slide.shapes.add_textbox(
            Inches(MARGIN_IN), Inches(1.7),
            Inches(SLIDE_WIDTH_IN - MARGIN_IN * 2), Inches(SLIDE_HEIGHT_IN - 2.4),
        )
        frame = box.text_frame
        frame.word_wrap = True

        if not activities:
            frame.paragraphs[0].text = texts["no_activity"]
            fit_text_to_box(frame, texts["no_activity"], max_lines=6, base_size=style.slide_bullet_size)
        else:
            rendered: list[str] = []
            for index, activity in enumerate(activities):
                period = _period_label(draft.language, activity.period)
                place_name = (activity.place.name if activity.place else "") or ""
                # 地点与标题同名时只写一次,避免「武侯祠 @ 武侯祠」
                same_as_title = bool(place_name) and (
                    place_name.strip() == activity.title.strip()
                    or place_name.strip() in activity.title.strip()
                )
                place = f" @ {place_name}" if place_name and not same_as_title else ""
                line = f"• [{period}] {activity.title}{place}"
                if activity.description:
                    line += f" — {activity.description}"
                if activity.transport_note:
                    line += f" ({activity.transport_note})"
                rendered.append(line)
                paragraph = frame.paragraphs[0] if index == 0 else frame.add_paragraph()
                paragraph.text = line
            fit_text_to_box(
                frame, "\n".join(rendered),
                max_lines=10, base_size=style.slide_bullet_size,
            )
        slides.append(slide)
    return slides


def add_tips_slide(presentation, draft: ItineraryDraft, style: StyleConfig):
    texts = _texts(draft.language)
    slide = _blank_slide(presentation)
    _add_textbox(
        slide, left_in=MARGIN_IN, top_in=0.4,
        width_in=SLIDE_WIDTH_IN - MARGIN_IN * 2, height_in=0.8,
        text=texts["tips"], size=style.slide_title_size, bold=True, font=style.heading_font,
    )

    lines: list[str] = []
    if draft.food_tips:
        lines.append(f"{texts['food']}:")
        lines.extend(f"  - {tip}" for tip in draft.food_tips)
    if draft.practical_tips:
        lines.extend(f"- {tip}" for tip in draft.practical_tips)
    if draft.unknowns:
        lines.append(f"{texts['unknowns']}:")
        lines.extend(f"  - {item}" for item in draft.unknowns)
    if not lines:
        lines = [texts["no_tips"]]

    from pptx.util import Inches

    box = slide.shapes.add_textbox(
        Inches(MARGIN_IN), Inches(1.3),
        Inches(SLIDE_WIDTH_IN - MARGIN_IN * 2), Inches(SLIDE_HEIGHT_IN - 2.0),
    )
    frame = box.text_frame
    frame.word_wrap = True
    for index, line in enumerate(lines):
        paragraph = frame.paragraphs[0] if index == 0 else frame.add_paragraph()
        paragraph.text = line
    fit_text_to_box(frame, "\n".join(lines), max_lines=12, base_size=style.slide_bullet_size - 1)
    return slide


def add_sources_slide(presentation, sources: list[SourceNote], draft: ItineraryDraft, style: StyleConfig) -> list:
    """来源超长自动分页。"""
    from pptx.util import Inches

    texts = _texts(draft.language)
    entries: list[str] = []
    for index, source in enumerate(sources, start=1):
        bits = [f"[{index}]"]
        if source.title:
            bits.append(source.title)
        bits.append(f"({source.source_type})")
        if not source.verified:
            bits.append("未核实")
        if source.url:
            bits.append(source.url)
        entries.append(" ".join(bits))
    if not entries:
        entries = [texts["undetermined"]]
    entries.append(texts["freshness"])

    per_slide = style.max_bullets_per_slide
    chunks = [entries[i : i + per_slide] for i in range(0, len(entries), per_slide)] or [entries]

    slides = []
    for page_index, chunk in enumerate(chunks):
        slide = _blank_slide(presentation)
        heading = texts["sources"]
        if len(chunks) > 1:
            heading = f"{heading} ({page_index + 1}/{len(chunks)})"
        _add_textbox(
            slide, left_in=MARGIN_IN, top_in=0.4,
            width_in=SLIDE_WIDTH_IN - MARGIN_IN * 2, height_in=0.8,
            text=heading, size=style.slide_title_size - 2, bold=True, font=style.heading_font,
        )
        box = slide.shapes.add_textbox(
            Inches(MARGIN_IN), Inches(1.3),
            Inches(SLIDE_WIDTH_IN - MARGIN_IN * 2), Inches(SLIDE_HEIGHT_IN - 2.0),
        )
        frame = box.text_frame
        frame.word_wrap = True
        for index, line in enumerate(chunk):
            paragraph = frame.paragraphs[0] if index == 0 else frame.add_paragraph()
            paragraph.text = line
        fit_text_to_box(frame, "\n".join(chunk), max_lines=10, base_size=style.slide_bullet_size - 3)
        slides.append(slide)
    return slides


def render_pptx(
    draft: ItineraryDraft,
    output_path: str,
    template_path: Optional[str] = None,
    max_slides: int = 40,
) -> RenderResult:
    """渲染并保存 .pptx;幻灯片数超过上限时明确报错(不静默截断内容)。"""
    locale = draft.language
    warnings: list[str] = []

    presentation = init_presentation(template_path)
    style = apply_slide_theme(presentation, locale)

    add_title_slide(presentation, draft, style)
    add_overview_slide(presentation, draft, style)
    for day in draft.days:
        add_day_slides(presentation, day, draft, style)
    add_tips_slide(presentation, draft, style)
    add_sources_slide(presentation, draft.sources, draft, style)

    slide_count = len(presentation.slides)
    if slide_count > max_slides:
        raise DocumentError(
            ERROR_GENERATION_FAILED,
            f"幻灯片数量 {slide_count} 超过上限 {max_slides},请减少天数或活动",
        )

    target = Path(output_path)
    if not target.parent.exists():
        target.parent.mkdir(parents=True, exist_ok=True)
    try:
        presentation.save(str(target))
    except Exception as exc:  # noqa: BLE001
        try:
            target.unlink(missing_ok=True)
        except Exception:  # noqa: BLE001
            pass
        raise DocumentError(ERROR_GENERATION_FAILED, "PPT 保存失败", detail=str(exc)) from exc

    size = target.stat().st_size
    if size <= 0:
        raise DocumentError(ERROR_GENERATION_FAILED, "PPT 文件为空")

    if draft.start_date is None:
        warnings.append("dates_undetermined")

    return RenderResult(
        path=str(target),
        doc_format="pptx",
        size_bytes=size,
        sha256=hashlib.sha256(target.read_bytes()).hexdigest(),
        page_estimate=0,
        slide_count=slide_count,
        warnings=tuple(warnings),
    )


def verify_pptx(path: str, expected: ItineraryDraft | None = None) -> VerificationResult:
    """重新用 python-pptx 打开,核对页数/标题/每日标题/非空文本。"""
    file_path = Path(path)
    if not file_path.exists():
        return VerificationResult(False, "文件不存在")

    try:
        from pptx import Presentation

        presentation = Presentation(str(file_path))
    except Exception as exc:  # noqa: BLE001
        return VerificationResult(False, f"打不开:{type(exc).__name__}")

    slide_count = len(presentation.slides)
    if slide_count < 2:
        return VerificationResult(False, "幻灯片过少", slide_count=slide_count)

    texts: list[str] = []
    for slide in presentation.slides:
        for shape in slide.shapes:
            if shape.has_text_frame:
                for paragraph in shape.text_frame.paragraphs:
                    value = "".join(run.text for run in paragraph.runs).strip()
                    if value:
                        texts.append(value)

    joined = "\n".join(texts)
    char_count = len(joined)
    if char_count < 40:
        return VerificationResult(False, "文本过少,疑似空演示文稿", slide_count=slide_count, text_char_count=char_count)

    if expected is not None:
        if expected.title.strip() and expected.title.strip() not in joined:
            return VerificationResult(False, "缺少标题", slide_count=slide_count, text_char_count=char_count)
        labels = _texts(expected.language)
        for day in expected.days:
            marker = labels["day"].format(n=day.day_index)
            if marker not in joined:
                return VerificationResult(False, f"缺少 {marker}", slide_count=slide_count, text_char_count=char_count)

    return VerificationResult(
        ok=True, detail="", slide_count=slide_count, text_char_count=char_count
    )
