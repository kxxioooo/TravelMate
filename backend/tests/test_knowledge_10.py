"""10 篇知识资料的入库一致性测试(任务书 v0.3.5 §1 / §5).

这里只做**不加载 embedding 模型**的静态与数据库检查(内存友好、可进 CI):
- manifest 里恰好 10 篇且 approved=true,md 文件都存在;
- MySQL 可连时:每篇都有 published 文档、ready chunk,且 chunk 都有 vector_id;
- MySQL 不可连时 skip(不让 CI 因为本机没起数据库而红)。

真正的向量完整性(`verify_knowledge_10.py --check`)需要 bge-m3,~3GB 空闲内存,
由 CLI 跑,不在 pytest 里跑。
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

BACKEND_ROOT = Path(__file__).resolve().parents[1]
MANIFEST = BACKEND_ROOT / "app" / "data" / "knowledge_sources" / "manifest.json"


@pytest.fixture(scope="module")
def manifest() -> dict:
    assert MANIFEST.exists(), f"缺少资料清单:{MANIFEST}"
    return json.loads(MANIFEST.read_text(encoding="utf-8"))


def test_manifest_has_ten_approved_documents(manifest):
    items = manifest.get("documents") or manifest.get("items") or []
    approved = [item for item in items if item.get("approved") is True]
    assert len(approved) == 10, f"approved 资料应为 10 篇,实际 {len(approved)}"
    for item in approved:
        assert item.get("title"), f"缺少 title:{item}"
        assert item.get("source_url"), f"缺少 source_url:{item}"


def test_manifest_files_exist(manifest):
    base = MANIFEST.parent
    items = manifest.get("documents") or manifest.get("items") or []
    for item in items:
        filename = item.get("file") or item.get("filename") or item.get("path")
        assert filename, f"清单条目缺少文件名字段:{item}"
        assert (base / filename).exists(), f"清单文件不存在:{filename}"


@pytest.fixture(scope="module")
def mysql_available() -> bool:
    try:
        import pymysql

        from app.core.config import get_settings

        settings = get_settings()
        connection = pymysql.connect(
            host=settings.mysql_host,
            port=int(settings.mysql_port),
            user=settings.mysql_user,
            password=settings.mysql_password,
            database=settings.mysql_database,
            connect_timeout=3,
        )
        connection.close()
        return True
    except Exception:  # noqa: BLE001
        return False


def test_database_has_ready_chunks_with_vectors(mysql_available):
    """真实库检查:每篇 approved 文档都有 ready chunk,且都有 vector_id。"""
    if not mysql_available:
        pytest.skip("本机 MySQL 不可用,跳过真实库检查")

    from sqlalchemy import create_engine, text
    from sqlalchemy.orm import sessionmaker

    from app.core.config import get_settings

    settings = get_settings()
    url = (
        f"mysql+pymysql://{settings.mysql_user}:{settings.mysql_password}"
        f"@{settings.mysql_host}:{settings.mysql_port}/{settings.mysql_database}?charset=utf8mb4"
    )
    engine = create_engine(url, pool_pre_ping=True)
    Session = sessionmaker(bind=engine)
    try:
        with Session() as db:
            rows = db.execute(
                text(
                    """
                    SELECT d.id,
                           d.title,
                           COUNT(c.id) AS total,
                           SUM(CASE WHEN c.index_status = 'ready' THEN 1 ELSE 0 END) AS ready,
                           SUM(CASE WHEN c.vector_id IS NULL OR c.vector_id = '' THEN 1 ELSE 0 END) AS no_vector
                    FROM knowledge_documents d
                    LEFT JOIN knowledge_chunks c ON c.document_id = d.id
                    WHERE d.status = 'published'
                    GROUP BY d.id, d.title
                    """
                )
            ).all()
    finally:
        engine.dispose()

    assert rows, "knowledge_documents 里没有 published 文档"
    broken = [
        (row[1], row[2], row[3], row[4])
        for row in rows
        if not row[2] or int(row[3] or 0) != int(row[2]) or int(row[4] or 0) != 0
    ]
    assert not broken, f"存在 chunk 不 ready 或缺 vector_id 的文档:{broken}"
