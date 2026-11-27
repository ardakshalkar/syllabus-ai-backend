"""A School's word that a syllabus is a study plan course, kept by the course's code or title

Revision ID: 0030
Revises: 0029
Create Date: 2026-11-27 18:00:00.000000
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0030"
down_revision: str | None = "0029"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "syllabus_plan_courses",
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("syllabus_id", sa.Uuid(), sa.ForeignKey("syllabi.id", ondelete="CASCADE"), nullable=False),
        sa.Column("course_key", sa.String(200), nullable=False),
        sa.Column("user_id", sa.Uuid(), sa.ForeignKey("users.id", ondelete="SET NULL")),
        sa.PrimaryKeyConstraint("syllabus_id", "course_key", name="pk_syllabus_plan_courses"),
    )
    op.create_index("ix_syllabus_plan_courses_course_key", "syllabus_plan_courses", ["course_key"])


def downgrade() -> None:
    op.drop_table("syllabus_plan_courses")
