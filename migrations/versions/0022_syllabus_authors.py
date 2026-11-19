"""The lecturers a Drive syllabus names, and how they were matched to an account

Revision ID: 0022
Revises: 0021
Create Date: 2026-11-19 12:00:00.000000
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision: str = "0022"
down_revision: str | None = "0021"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("syllabi", sa.Column("authors", JSONB(), nullable=True))
    op.add_column("syllabi", sa.Column("author_match", sa.String(length=20), nullable=True))
    op.create_index("ix_syllabi_author_match", "syllabi", ["author_match"])


def downgrade() -> None:
    op.drop_index("ix_syllabi_author_match", table_name="syllabi")
    op.drop_column("syllabi", "author_match")
    op.drop_column("syllabi", "authors")
