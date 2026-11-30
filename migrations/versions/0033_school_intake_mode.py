"""How a School's syllabi arrive: collected from Drive, or uploaded by its professors

Every existing School collects from Drive, which is the process in use, so that is the default.

Revision ID: 0033
Revises: 0032
Create Date: 2026-11-19 15:00:00.000000
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0033"
down_revision: str | None = "0032"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "schools", sa.Column("intake_mode", sa.String(length=10), nullable=False, server_default="drive")
    )


def downgrade() -> None:
    op.drop_column("schools", "intake_mode")
