"""The course list of a semester: the courses a School says it teaches, and people's links of syllabi to them

Revision ID: 0031
Revises: 0030
Create Date: 2026-11-29 12:00:00.000000
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0031"
down_revision: str | None = "0030"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "semester_courses",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("semester", sa.String(40), nullable=False),
        sa.Column(
            "program_id",
            sa.Uuid(),
            sa.ForeignKey("programs.id", ondelete="CASCADE", name="fk_semester_courses_program_id_programs"),
            nullable=False,
        ),
        sa.Column("course_key", sa.String(200), nullable=False),
        sa.Column("code", sa.String(60)),
        sa.Column("title", sa.String(300), nullable=False),
        sa.Column("names", sa.JSON()),
        sa.Column("credits", sa.Float()),
        sa.Column("retake", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("source", sa.String(10), nullable=False),
        sa.Column(
            "created_by",
            sa.Uuid(),
            sa.ForeignKey("users.id", ondelete="SET NULL", name="fk_semester_courses_created_by_users"),
        ),
        sa.Column("updated_at", sa.DateTime(timezone=True)),
        sa.UniqueConstraint(
            "semester", "program_id", "course_key", name="uq_semester_courses_semester_program_id_course_key"
        ),
    )
    op.create_index("ix_semester_courses_semester", "semester_courses", ["semester"])
    op.create_index("ix_semester_courses_program_id", "semester_courses", ["program_id"])
    op.create_table(
        "semester_course_links",
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column(
            "semester_course_id",
            sa.Uuid(),
            sa.ForeignKey(
                "semester_courses.id",
                ondelete="CASCADE",
                name="fk_semester_course_links_semester_course_id_semester_courses",
            ),
            nullable=False,
        ),
        sa.Column(
            "syllabus_id",
            sa.Uuid(),
            sa.ForeignKey(
                "syllabi.id", ondelete="CASCADE", name="fk_semester_course_links_syllabus_id_syllabi"
            ),
            nullable=False,
        ),
        sa.Column("linked", sa.Boolean(), nullable=False),
        sa.Column(
            "user_id",
            sa.Uuid(),
            sa.ForeignKey("users.id", ondelete="SET NULL", name="fk_semester_course_links_user_id_users"),
        ),
        sa.PrimaryKeyConstraint("semester_course_id", "syllabus_id", name="pk_semester_course_links"),
    )
    op.create_index("ix_semester_course_links_syllabus_id", "semester_course_links", ["syllabus_id"])


def downgrade() -> None:
    op.drop_table("semester_course_links")
    op.drop_table("semester_courses")
