"""A School administrator can leave a syllabus out of the system

Revision ID: 0034
Revises: 0033
Create Date: 2026-11-19 18:00:00.000000
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0034"
down_revision: str | None = "0033"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("syllabi", sa.Column("excluded_at", sa.DateTime(timezone=True), nullable=True))
    op.add_column("syllabi", sa.Column("excluded_by", sa.Uuid(), sa.ForeignKey("users.id"), nullable=True))
    op.add_column("syllabi", sa.Column("exclusion_reason", sa.Text(), nullable=True))


def downgrade() -> None:
    op.drop_column("syllabi", "exclusion_reason")
    op.drop_column("syllabi", "excluded_by")
    op.drop_column("syllabi", "excluded_at")
