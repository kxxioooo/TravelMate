"""assistant_settings 表(任务书 v0.3.5 §6.3)。

Revision ID: 0006_assistant_settings
Revises: 0005_document_generation

只新增一张用户级开关表;不动已有的 documents / memory / rag 表。
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "0006_assistant_settings"
down_revision: Union[str, None] = "0005_document_generation"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "assistant_settings",
        sa.Column("user_id", sa.BigInteger(), nullable=False),
        sa.Column(
            "web_search_enabled", sa.Boolean(), nullable=False, server_default=sa.text("0")
        ),
        sa.Column(
            "multi_agent_debate_enabled",
            sa.Boolean(),
            nullable=False,
            server_default=sa.text("1"),
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(),
            nullable=False,
            server_default=sa.text("CURRENT_TIMESTAMP"),
        ),
        sa.Column("revision", sa.Integer(), nullable=False, server_default=sa.text("0")),
        sa.ForeignKeyConstraint(["user_id"], ["users.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("user_id"),
    )


def downgrade() -> None:
    op.drop_table("assistant_settings")
