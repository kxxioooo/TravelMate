"""会话记忆授权快照:创建会话时一次性选择,创建后不可更改(任务书《会话记忆授权》§2.2)。

Revision ID: 0007_conversation_memory_consent
Revises: 0006_assistant_settings

只给 conversations 增加两个 BOOLEAN NOT NULL DEFAULT FALSE 字段;
不建新表,不碰 messages / memory_settings。
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "0007_conversation_memory_consent"
down_revision: Union[str, None] = "0006_assistant_settings"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column(
        "conversations",
        sa.Column(
            "history_sharing_enabled",
            sa.Boolean(),
            nullable=False,
            server_default=sa.text("0"),
        ),
    )
    op.add_column(
        "conversations",
        sa.Column(
            "profile_learning_enabled",
            sa.Boolean(),
            nullable=False,
            server_default=sa.text("0"),
        ),
    )


def downgrade() -> None:
    op.drop_column("conversations", "profile_learning_enabled")
    op.drop_column("conversations", "history_sharing_enabled")
