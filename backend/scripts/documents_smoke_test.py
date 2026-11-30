"""文档渲染冒烟测试(任务书 v0.3.5 §1 / §4.8)。

不依赖数据库、不依赖大模型:直接用一份固定行程渲染真实 .docx / .pptx,
再用 `python-docx` / `python-pptx` 重新打开校验内容与 OOXML 结构。

用法(在 backend/ 下):
    .venv/Scripts/python.exe scripts/documents_smoke_test.py
    .venv/Scripts/python.exe scripts/documents_smoke_test.py --keep   # 保留产物
"""

from __future__ import annotations

import argparse
import hashlib
import sys
import tempfile
import zipfile
from pathlib import Path

BACKEND_ROOT = Path(__file__).resolve().parents[1]
if str(BACKEND_ROOT) not in sys.path:
    sys.path.insert(0, str(BACKEND_ROOT))

from app.schemas.documents import ItineraryDraft  # noqa: E402
from app.services.documents import ppt_renderer, storage, word_renderer  # noqa: E402


def build_sample_draft(days: int = 3) -> ItineraryDraft:
    return ItineraryDraft.model_validate(
        {
            "title": f"冒烟测试行程 {days} 天",
            "language": "zh-CN",
            "cities": [{"name": "杭州", "city_name": "杭州"}],
            "travel_days": days,
            "days": [
                {
                    "day_index": index,
                    "theme": f"第 {index} 天主题",
                    "activities": [
                        {
                            "period": "morning",
                            "title": f"第 {index} 天上午活动",
                            "description": "用于验证真实渲染的活动描述。",
                            "transport_note": "地铁 1 号线",
                        },
                        {
                            "period": "afternoon",
                            "title": f"第 {index} 天下午活动",
                            "description": "第二个活动,验证多段落排版。",
                        },
                    ],
                }
                for index in range(1, days + 1)
            ],
            "food_tips": ["本地小吃建议"],
            "practical_tips": ["提前预约热门景点"],
            "sources": [{"source_type": "manual", "source_id": "smoke", "title": "冒烟测试来源"}],
            "unknowns": ["具体出发日期"],
        }
    )


def _check(label: str, ok: bool, detail: str = "") -> bool:
    print(f"{'PASS' if ok else 'FAIL'}  {label}" + (f"  -> {detail}" if detail else ""))
    return ok


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Docx/Pptx 真实渲染冒烟测试")
    parser.add_argument("--keep", action="store_true", help="保留生成的文件")
    parser.add_argument("--out", type=Path, default=None, help="输出目录(默认临时目录)")
    args = parser.parse_args(argv)

    out_dir = args.out or Path(tempfile.mkdtemp(prefix="tm_docs_"))
    out_dir.mkdir(parents=True, exist_ok=True)
    draft = build_sample_draft()
    results: list[bool] = []

    # ---------- Word ----------
    docx_path = out_dir / "smoke.docx"
    render = word_renderer.render_word(draft, str(docx_path))
    results.append(_check("生成 .docx", docx_path.exists() and render.size_bytes > 0, f"{render.size_bytes} 字节"))
    results.append(
        _check(
            "SHA256 与文件一致",
            render.sha256 == hashlib.sha256(docx_path.read_bytes()).hexdigest(),
        )
    )
    with zipfile.ZipFile(docx_path) as archive:
        names = set(archive.namelist())
    results.append(_check("是合法 OOXML", "[Content_Types].xml" in names and "word/document.xml" in names))

    import docx  # noqa: PLC0415

    opened = docx.Document(str(docx_path))
    text = "\n".join(p.text for p in opened.paragraphs)
    results.append(_check("python-docx 能重新打开", True, f"{len(opened.paragraphs)} 段"))
    results.append(_check("含标题", draft.title in text))
    results.append(_check("含全部 3 天", all(f"第 {i} 天" in text for i in (1, 2, 3))))
    verification = word_renderer.verify_docx(str(docx_path), draft)
    results.append(_check("verify_docx 通过", verification.ok, verification.detail))
    file_check = storage.validate_generated_file(docx_path, "docx", 10 * 1024 * 1024)
    results.append(_check("storage 校验通过", file_check.ok, file_check.detail))

    # ---------- PowerPoint ----------
    pptx_path = out_dir / "smoke.pptx"
    ppt_render = ppt_renderer.render_pptx(draft, str(pptx_path), max_slides=40)
    results.append(_check("生成 .pptx", pptx_path.exists() and ppt_render.size_bytes > 0, f"{ppt_render.size_bytes} 字节"))
    with zipfile.ZipFile(pptx_path) as archive:
        ppt_names = set(archive.namelist())
    results.append(
        _check("PPT 是合法 OOXML", "[Content_Types].xml" in ppt_names and "ppt/presentation.xml" in ppt_names)
    )

    from pptx import Presentation  # noqa: PLC0415

    presentation = Presentation(str(pptx_path))
    slide_texts = []
    for slide in presentation.slides:
        for shape in slide.shapes:
            if shape.has_text_frame:
                slide_texts.append(shape.text_frame.text)
    joined = "\n".join(slide_texts)
    results.append(_check("python-pptx 能重新打开", True, f"{len(presentation.slides)} 页"))
    results.append(_check("PPT 含标题", draft.title in joined))
    results.append(_check("PPT 含每日行程", all(f"第 {i} 天" in joined for i in (1, 2, 3))))
    ppt_verification = ppt_renderer.verify_pptx(str(pptx_path), draft)
    results.append(_check("verify_pptx 通过", ppt_verification.ok, ppt_verification.detail))

    passed = sum(1 for item in results if item)
    print(f"\n===== 文档冒烟:{passed}/{len(results)} 通过 =====")
    print(f"产物目录:{out_dir}")

    if not args.keep:
        for path in (docx_path, pptx_path):
            try:
                path.unlink(missing_ok=True)
            except OSError:
                pass
    return 0 if passed == len(results) else 1


if __name__ == "__main__":
    raise SystemExit(main())
