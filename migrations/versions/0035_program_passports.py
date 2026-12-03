"""Educational program passports: goal, learning outcomes and the achievability matrix

Revision ID: 0035
Revises: 0034
Create Date: 2026-12-02 18:00:00.000000
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0035"
down_revision: str | None = "0034"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "program_passports",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("code", sa.String(20), nullable=False),
        sa.Column("year", sa.Integer(), nullable=False),
        sa.Column("program_id", sa.Uuid(), sa.ForeignKey("programs.id", ondelete="SET NULL"), nullable=True),
        sa.Column("filename", sa.String(300), nullable=False),
        sa.Column("title", sa.String(300), nullable=True),
        sa.Column("goal", sa.JSON(), nullable=True),
        sa.Column("is_current", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("imported_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint("code", "year"),
    )
    op.create_index("ix_program_passports_code", "program_passports", ["code"])
    op.create_index("ix_program_passports_program_id", "program_passports", ["program_id"])
    op.create_table(
        "passport_outcomes",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column(
            "passport_id",
            sa.Uuid(),
            sa.ForeignKey("program_passports.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("number", sa.Integer(), nullable=False),
        sa.Column("text", sa.JSON(), nullable=False),
        sa.UniqueConstraint("passport_id", "number"),
    )
    op.create_index("ix_passport_outcomes_passport_id", "passport_outcomes", ["passport_id"])
    op.create_table(
        "passport_disciplines",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column(
            "passport_id",
            sa.Uuid(),
            sa.ForeignKey("program_passports.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("position", sa.Integer(), nullable=False),
        sa.Column("row_number", sa.String(10), nullable=True),
        sa.Column("text", sa.Text(), nullable=False),
        sa.Column("outcome_numbers", sa.JSON(), nullable=False),
        sa.Column("page", sa.Integer(), nullable=False),
        sa.Column(
            "program_discipline_id",
            sa.Uuid(),
            sa.ForeignKey("program_disciplines.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column("match_score", sa.Integer(), nullable=True),
    )
    op.create_index("ix_passport_disciplines_passport_id", "passport_disciplines", ["passport_id"])
    op.add_column(
        "programs", sa.Column("outcomes_source", sa.String(10), nullable=False, server_default="site")
    )


def downgrade() -> None:
    op.drop_column("programs", "outcomes_source")
    op.drop_table("passport_disciplines")
    op.drop_table("passport_outcomes")
    op.drop_table("program_passports")
