"""Alembic 运行环境。

要点:
- 导入 ``app.models`` 让**全部**模型注册到 ``Base.metadata``(漏一个就会漏表);
- 数据库 URL 从 ``app.core.config.get_settings()`` 推导,不硬编码密码;
- 支持 ``-x url=...`` 覆盖(生成迁移时用临时 SQLite,避免碰到真实库)。
"""

from __future__ import annotations

import sys
from logging.config import fileConfig
from pathlib import Path

from alembic import context
from sqlalchemy import engine_from_config, pool

# 让 `alembic` 命令能在 backend/ 下直接找到 app 包
BACKEND_ROOT = Path(__file__).resolve().parents[1]
if str(BACKEND_ROOT) not in sys.path:
    sys.path.insert(0, str(BACKEND_ROOT))

from app.core.config import build_database_url, get_settings  # noqa: E402
from app.db.base import Base  # noqa: E402
from app import models  # noqa: E402,F401  注册全部表

config = context.config

if config.config_file_name is not None:
    fileConfig(config.config_file_name)

target_metadata = Base.metadata


def _database_url() -> str:
    """数据库 URL 优先级:``-x url=...`` > ini/命令行设置 > 按 .env 构造。

    这样测试脚本可以把迁移跑在临时 SQLite 上,而正式运行仍然读 .env。
    """
    override = context.get_x_argument(as_dictionary=True).get("url")
    if override:
        return override

    configured = config.get_main_option("sqlalchemy.url", None)
    if configured:
        return configured

    return build_database_url(get_settings())


def run_migrations_offline() -> None:
    context.configure(
        url=_database_url(),
        target_metadata=target_metadata,
        literal_binds=True,
        dialect_opts={"paramstyle": "named"},
        compare_type=True,
        render_as_batch=True,
    )
    with context.begin_transaction():
        context.run_migrations()


def run_migrations_online() -> None:
    section = config.get_section(config.config_ini_section, {})
    section["sqlalchemy.url"] = _database_url()

    connectable = engine_from_config(
        section, prefix="sqlalchemy.", poolclass=pool.NullPool
    )

    with connectable.connect() as connection:
        context.configure(
            connection=connection,
            target_metadata=target_metadata,
            compare_type=True,
            render_as_batch=True,
        )
        with context.begin_transaction():
            context.run_migrations()


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
