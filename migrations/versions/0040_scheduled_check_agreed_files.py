"""The syllabi a scheduled check was agreed to take (POST /sessions with only_counted)

Revision ID: 0040
Revises: 0039
Create Date: 2027-01-01 12:00:00.000000
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0040"
down_revision: str | None = "0039"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("check_sessions", sa.Column("agreed_syllabi", sa.JSON(none_as_null=True), nullable=True))


def downgrade() -> None:
    op.drop_column("check_sessions", "agreed_syllabi")
