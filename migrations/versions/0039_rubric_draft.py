"""Rubric versions an administrator is still editing in the UI (/admin/rubric)

Revision ID: 0039
Revises: 0038
Create Date: 2026-12-12 12:00:00.000000
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0039"
down_revision: str | None = "0038"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "rubric_versions", sa.Column("is_draft", sa.Boolean(), nullable=False, server_default=sa.false())
    )


def downgrade() -> None:
    op.execute("DELETE FROM rubric_versions WHERE is_draft")
    op.drop_column("rubric_versions", "is_draft")
