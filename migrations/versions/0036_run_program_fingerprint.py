"""What the programs said when a check ran, so a re-check of the same file sees changed outcomes or a new passport

Revision ID: 0036
Revises: 0035
Create Date: 2026-12-02 21:00:00.000000
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0036"
down_revision: str | None = "0035"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("assessment_runs", sa.Column("program_fingerprint", sa.String(64), nullable=True))


def downgrade() -> None:
    op.drop_column("assessment_runs", "program_fingerprint")
