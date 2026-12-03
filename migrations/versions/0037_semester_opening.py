"""Opening a semester: its status (draft / open / closed), and who teaches each course of its list

Revision ID: 0037
Revises: 0036
Create Date: 2026-12-03 12:00:00.000000
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0037"
down_revision: str | None = "0036"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("semesters", sa.Column("status", sa.String(10), nullable=False, server_default="open"))
    op.add_column("semesters", sa.Column("opened_at", sa.DateTime(timezone=True), nullable=True))
    op.add_column("semester_courses", sa.Column("teachers", sa.JSON(), nullable=False, server_default="[]"))
    op.add_column(
        "semester_courses", sa.Column("confirmed", sa.Boolean(), nullable=False, server_default=sa.true())
    )


def downgrade() -> None:
    op.drop_column("semester_courses", "confirmed")
    op.drop_column("semester_courses", "teachers")
    op.drop_column("semesters", "opened_at")
    op.drop_column("semesters", "status")
