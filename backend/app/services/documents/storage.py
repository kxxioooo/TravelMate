"""私有文件存储(任务书《AI Agent 文档生成》§7.8 / §13)。

安全与可靠性要点:

1. **私有目录**:`ensure_private_storage_root()` 会拒绝前端静态目录(/static、
   frontend/dist 等)与相对路径歧义,避免 .docx 被直接公开下载;
2. **临时文件先验证再原子落盘**:`finalize_file()` 只接受校验通过的临时文件,
   用 `os.replace` 同盘原子改名;DB 与文件系统没有跨系统事务,靠"先文件后状态"兜底;
3. **storage_key 只是相对对象名**(`<user>/<format>/<uuid>.docx`),不含用户名/手机号;
   下载路径绝不返回磁盘绝对路径;
4. **路径穿越防护**:`get_storage_path()` 把相对 key 解析后必须仍在 root 之内。
"""

from __future__ import annotations

import hashlib
import os
import shutil
import unicodedata
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import BinaryIO

from app.core.config import BACKEND_ROOT
from app.services.documents.contracts import (
    ERROR_INVALID_FORMAT,
    ERROR_STORAGE,
    FORMAT_SUFFIX,
    DocumentError,
    normalize_document_format,
)

#: 明确禁止的存储位置(前端静态目录):一旦命中直接报错
_FORBIDDEN_PARTS = {"dist", "public", "static", "node_modules", ".git"}


@dataclass(frozen=True)
class FileCheck:
    ok: bool
    size_bytes: int = 0
    detail: str = ""


def resolve_storage_root(root: str | None) -> Path:
    """按配置解析存储根目录(相对路径按 backend/ 解析)。"""
    raw = str(root or "").strip() or "./app/data/generated_documents"
    path = Path(raw)
    if not path.is_absolute():
        path = (BACKEND_ROOT / raw).resolve()
    return path


def ensure_private_storage_root(root: str | None) -> Path:
    """校验并创建私有存储根目录。"""
    path = resolve_storage_root(root)

    lowered_parts = {part.lower() for part in path.parts}
    if lowered_parts & _FORBIDDEN_PARTS:
        raise DocumentError(
            ERROR_STORAGE,
            "存储目录不能放在前端静态目录里(dist / public / static)",
            detail=str(path),
        )

    try:
        path.mkdir(parents=True, exist_ok=True)
    except Exception as exc:  # noqa: BLE001
        raise DocumentError(ERROR_STORAGE, "无法创建存储目录", detail=str(exc)) from exc

    # 目录里留一个标记文件,便于运维确认这是私有目录
    marker = path / ".private"
    if not marker.exists():
        try:
            marker.write_text("TravelMate 私有文档存储;不要配置成静态目录公开访问。\n", encoding="utf-8")
        except Exception:  # noqa: BLE001 - 标记失败不影响主流程
            pass
    return path


def build_storage_key(user_id: int, doc_format: str, document_id: str) -> str:
    """生成相对对象名。**只有用户 id / 格式 / 随机 id**,不含隐私字段。"""
    fmt = normalize_document_format(doc_format)
    safe_id = str(document_id).replace("-", "")[:32] or uuid.uuid4().hex[:32]
    return f"u{int(user_id)}/{fmt}/{safe_id}{FORMAT_SUFFIX[fmt]}"


def allocate_temp_path(root: str | None, user_id: int, job_id: str, doc_format: str) -> Path:
    """分配一个临时文件路径(独立 uuid 子目录,失败可整体删除)。"""
    base = ensure_private_storage_root(root)
    fmt = normalize_document_format(doc_format)
    job_dir = re_safe_name(job_id) or uuid.uuid4().hex
    directory = base / "_tmp" / f"u{int(user_id)}" / job_dir
    try:
        directory.mkdir(parents=True, exist_ok=True)
    except Exception as exc:  # noqa: BLE001
        raise DocumentError(ERROR_STORAGE, "无法创建临时目录", detail=str(exc)) from exc
    return directory / f"draft{uuid.uuid4().hex[:8]}{FORMAT_SUFFIX[fmt]}"


def re_safe_name(value: str | None, max_chars: int = 40) -> str:
    """把任意字符串收敛成可做目录名的片段。"""
    text = unicodedata.normalize("NFKC", str(value or ""))
    cleaned = "".join(ch for ch in text if ch.isalnum() or ch in "-_")
    return cleaned[:max_chars]


def calculate_file_sha256(path: str | Path, chunk_size: int = 1 << 20) -> str:
    """分块计算 SHA256(大文件也不吃内存)。"""
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(chunk_size), b""):
            digest.update(chunk)
    return digest.hexdigest()


def validate_generated_file(
    path: str | Path, doc_format: str, max_bytes: int
) -> FileCheck:
    """检查存在/非空/大小/能否被 python-docx、python-pptx 真正打开。"""
    file_path = Path(path)
    if not file_path.exists() or not file_path.is_file():
        return FileCheck(False, 0, "文件不存在")

    size = file_path.stat().st_size
    if size <= 0:
        return FileCheck(False, 0, "文件为空")
    if size > max_bytes:
        return FileCheck(False, size, f"文件超过上限({size} > {max_bytes})")

    fmt = normalize_document_format(doc_format)
    try:
        if fmt == "docx":
            import docx

            document = docx.Document(str(file_path))
            # 必须真的有内容(至少一个非空段落)
            if not any((p.text or "").strip() for p in document.paragraphs):
                return FileCheck(False, size, "docx 没有可读文本")
        else:
            from pptx import Presentation

            presentation = Presentation(str(file_path))
            if len(presentation.slides) < 1:
                return FileCheck(False, size, "pptx 没有幻灯片")
    except DocumentError:
        raise
    except Exception as exc:  # noqa: BLE001
        return FileCheck(False, size, f"{fmt} 打不开:{type(exc).__name__}")

    return FileCheck(True, size, "")


def finalize_file(
    temp_path: str | Path, root: str | None, storage_key: str
) -> str:
    """把**已验证**的临时文件原子移动到最终位置,返回实际绝对路径。

    只做同盘 `os.replace`;跨盘会退化为 copy+replace(少见,但保留可用性)。
    """
    base = ensure_private_storage_root(root)
    target = get_storage_path(root, storage_key)
    if not target.parent.exists():
        target.parent.mkdir(parents=True, exist_ok=True)

    source = Path(temp_path)
    if not source.exists():
        raise DocumentError(ERROR_STORAGE, "临时文件不存在")

    try:
        os.replace(source, target)
    except OSError:
        # 跨盘:先复制再删除
        try:
            shutil.copy2(source, target)
            source.unlink(missing_ok=True)
        except Exception as exc:  # noqa: BLE001
            raise DocumentError(ERROR_STORAGE, "文件落盘失败", detail=str(exc)) from exc

    # 清理空的临时子目录(失败不影响结果)
    try:
        source.parent.rmdir()
    except Exception:  # noqa: BLE001
        pass

    if not target.exists():
        raise DocumentError(ERROR_STORAGE, "落盘后文件不存在")
    return str(target)


def get_storage_path(root: str | None, storage_key: str) -> Path:
    """把相对 key 解析为绝对路径;必须仍在 root 之内(防路径穿越)。

    明确拒绝:绝对路径(`/x`、`C:\\x`)、`~` 开头、以及含 `..` 的 key。
    这些都不该出现在 `storage_key` 里(它由服务端 `build_storage_key()` 生成),
    放行只会掩盖上游 bug,所以一律报错而不是"智能纠正"。
    """
    key = str(storage_key or "").strip()
    if not key:
        raise DocumentError(ERROR_STORAGE, "存储键为空")
    if key.startswith(("/", "\\", "~")) or (len(key) > 1 and key[1] == ":"):
        raise DocumentError(ERROR_STORAGE, "存储键不能是绝对路径")
    if ".." in Path(key).parts:
        raise DocumentError(ERROR_STORAGE, "非法的存储键")

    base = resolve_storage_root(root)
    resolved = (base / key).resolve()
    try:
        resolved.relative_to(base)
    except ValueError as exc:
        raise DocumentError(ERROR_STORAGE, "存储键越界") from exc
    return resolved


def delete_storage_object(root: str | None, storage_key: str) -> bool:
    """删除对象;不存在也视为成功(幂等)。"""
    try:
        path = get_storage_path(root, storage_key)
    except DocumentError:
        return False
    try:
        path.unlink(missing_ok=True)
        return True
    except Exception:  # noqa: BLE001
        return False


def open_storage_object(root: str | None, storage_key: str) -> BinaryIO:
    """打开对象供下载(权限由 download_service 先校验)。"""
    path = get_storage_path(root, storage_key)
    if not path.exists():
        raise DocumentError(ERROR_STORAGE, "文件不存在")
    return path.open("rb")


def remove_stale_temporary_files(root: str | None, older_than_seconds: float) -> int:
    """清理 `_tmp/` 下超时的临时文件(只在这个专用目录里遍历)。"""
    import time

    base = resolve_storage_root(root)
    temp_root = (base / "_tmp").resolve()
    if not temp_root.exists():
        return 0

    deadline = time.time() - max(0.0, float(older_than_seconds))
    removed = 0
    for path in temp_root.rglob("*"):
        try:
            if not path.is_file():
                continue
            if path.stat().st_mtime > deadline:
                continue
            path.unlink(missing_ok=True)
            removed += 1
        except Exception:  # noqa: BLE001 - 单个文件失败不影响其它
            continue
    return removed
