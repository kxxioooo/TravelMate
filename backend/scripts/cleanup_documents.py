#!/usr/bin/env python3
"""TravelMate 过期文档清理:仅由服务器计划任务调用。

用法(在 backend/ 下):
    .venv/bin/python scripts/cleanup_documents.py
    .venv/bin/python scripts/cleanup_documents.py --log-level DEBUG

退出码:0 成功;1 部分/全部清理失败;2 另一个清理任务正在执行。

注意:依赖 MySQL 的 GET_LOCK 做单实例互斥;SQLite 测试库没有该函数,
因此本脚本只面向生产 MySQL。单元测试直接调用 `cleanup_expired_documents()`。
"""

from __future__ import annotations

import argparse
import json
import logging
import sys
from pathlib import Path

BACKEND = Path(__file__).resolve().parents[1]
if str(BACKEND) not in sys.path:
    sys.path.insert(0, str(BACKEND))

from sqlalchemy import text  # noqa: E402

from app.db.session import SessionLocal, engine  # noqa: E402
from app.services.documents.generation_service import (  # noqa: E402
    cleanup_expired_documents,
)

logger = logging.getLogger("travelmate.document_cleanup")
LOCK_NAME = "travelmate_document_cleanup_v1"


def run_cleanup() -> int:
    """用专用连接获取 MySQL 锁,调用已有清理函数。

    返回:0 成功;1 部分/全部清理失败;2 另一个清理任务正在执行。
    专用锁连接始终保持打开,避免 Session commit 后连接被换掉。
    """
    try:
        with engine.connect() as lock_conn:
            acquired = lock_conn.execute(
                text("SELECT GET_LOCK(:name, 0)"), {"name": LOCK_NAME}
            ).scalar()
            if acquired != 1:
                logger.warning("cleanup skipped: another runner holds the lock")
                return 2
            try:
                with SessionLocal() as db:
                    try:
                        result = cleanup_expired_documents(db)
                    except Exception:
                        db.rollback()
                        raise
                logger.info("cleanup summary: %s", json.dumps(result, ensure_ascii=False))
                return 1 if int(result.get("failed", 0)) > 0 else 0
            finally:
                # 与 GET_LOCK 使用同一数据库连接,确保锁确实释放。
                lock_conn.execute(
                    text("SELECT RELEASE_LOCK(:name)"), {"name": LOCK_NAME}
                )
    except Exception:
        logger.exception("document cleanup failed")
        return 1


def main(argv: list[str] | None = None) -> int:
    """命令行入口;任务计划程序读取非零退出码判失败。"""
    parser = argparse.ArgumentParser(description="Clean expired TravelMate documents")
    parser.add_argument("--log-level", default="INFO", choices=("INFO", "DEBUG", "WARNING"))
    args = parser.parse_args(argv)
    logging.basicConfig(
        level=getattr(logging, args.log_level),
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
    )
    return run_cleanup()


if __name__ == "__main__":
    raise SystemExit(main())
