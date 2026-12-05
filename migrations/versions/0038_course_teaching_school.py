"""Who teaches a course of the list: teachers by language stream, and the School that teaches the course

`semester_courses.teachers` was a list of addresses, the first leading; it becomes a list of
{"email", "lang", "lead"} (the old first address leads, no language). `teaching_school_id` names the School that
teaches the course when it is not the program's (a service course); its administrator assigns the teachers.

Revision ID: 0038
Revises: 0037
Create Date: 2026-12-05 12:00:00.000000
"""

import json
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0038"
down_revision: str | None = "0037"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def _rows(conn):
    return conn.execute(sa.text("SELECT id, teachers FROM semester_courses")).all()


def _load(value):
    return json.loads(value) if isinstance(value, str) else (value or [])


def upgrade() -> None:
    op.add_column(
        "semester_courses",
        sa.Column(
            "teaching_school_id", sa.Uuid(), sa.ForeignKey("schools.id", ondelete="SET NULL"), nullable=True
        ),
    )
    conn = op.get_bind()
    for row_id, value in _rows(conn):
        teachers = _load(value)
        if not teachers or isinstance(teachers[0], dict):
            continue
        new = [{"email": e, "lang": None, "lead": i == 0} for i, e in enumerate(teachers)]
        conn.execute(
            sa.text("UPDATE semester_courses SET teachers = CAST(:t AS json) WHERE id = :id"),
            {"t": json.dumps(new), "id": row_id},
        )


def downgrade() -> None:
    conn = op.get_bind()
    for row_id, value in _rows(conn):
        teachers = _load(value)
        if not teachers or not isinstance(teachers[0], dict):
            continue
        ordered = sorted(teachers, key=lambda t: not t.get("lead"))
        old = list(dict.fromkeys(t["email"] for t in ordered))
        conn.execute(
            sa.text("UPDATE semester_courses SET teachers = CAST(:t AS json) WHERE id = :id"),
            {"t": json.dumps(old), "id": row_id},
        )
    op.drop_column("semester_courses", "teaching_school_id")
