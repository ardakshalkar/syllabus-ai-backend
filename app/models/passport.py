"""Educational program passports (Паспорт ОП): the program's goal, its learning outcomes and the achievability
matrix, which says which outcomes each discipline serves.

The passports come as scanned PDFs (Provost office, Dec 2026). scripts/passports reads them: the outcomes with the
OCR vision model, the matrix by the table's grid, since the model misplaces marks between columns. The result is
imported with `python -m app.cli import-passports <bundle.json>`.

The passport is the authority on a program's outcomes (Ardak, Dec 2026): importing it copies the current edition's
goal and outcomes onto the program (Program.outcomes_source = "passport"), where they are edited on the program page
like any outcomes, and `import-programs` no longer overwrites them with the site's. The passport rows here stay the
machine reading of the scan.
"""

import uuid
from datetime import datetime

import sqlalchemy as sa
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.models.base import Base, UUIDPk


class ProgramPassport(UUIDPk, Base):
    """One edition of a program's passport (a program can have a 2024 and a 2025 one)."""

    __tablename__ = "program_passports"
    __table_args__ = (sa.UniqueConstraint("code", "year"),)

    code: Mapped[str] = mapped_column(sa.String(20), index=True)  # e.g. 7M06301, always Latin letters
    year: Mapped[int]
    # The program with this code, when it was imported from the site; None for a program the site does not list.
    program_id: Mapped[uuid.UUID | None] = mapped_column(
        sa.ForeignKey("programs.id", ondelete="SET NULL"), index=True
    )
    filename: Mapped[str] = mapped_column(sa.String(300))
    title: Mapped[str | None] = mapped_column(sa.String(300))  # as the file names it
    goal: Mapped[dict | None] = mapped_column(sa.JSON)  # {"ru": ..., "kk": ..., "en": ...}
    # The edition in force: the latest year of each code (an assumption until the Provost office confirms it).
    is_current: Mapped[bool] = mapped_column(default=False, server_default=sa.false())
    imported_at: Mapped[datetime] = mapped_column(sa.DateTime(timezone=True))

    outcomes: Mapped[list["PassportOutcome"]] = relationship(
        order_by="PassportOutcome.number", cascade="all, delete-orphan", lazy="selectin"
    )
    disciplines: Mapped[list["PassportDiscipline"]] = relationship(
        order_by="PassportDiscipline.position", cascade="all, delete-orphan", lazy="selectin"
    )


class PassportOutcome(UUIDPk, Base):
    """A program learning outcome as the passport states it (РО n)."""

    __tablename__ = "passport_outcomes"
    __table_args__ = (sa.UniqueConstraint("passport_id", "number"),)

    passport_id: Mapped[uuid.UUID] = mapped_column(
        sa.ForeignKey("program_passports.id", ondelete="CASCADE"), index=True
    )
    number: Mapped[int]
    text: Mapped[dict] = mapped_column(sa.JSON)  # {"ru": ..., "kk": ..., "en": ...}; a language may be empty


class PassportDiscipline(UUIDPk, Base):
    """A row of the achievability matrix: a discipline and the outcome numbers marked for it."""

    __tablename__ = "passport_disciplines"

    passport_id: Mapped[uuid.UUID] = mapped_column(
        sa.ForeignKey("program_passports.id", ondelete="CASCADE"), index=True
    )
    position: Mapped[int]  # order in the matrix
    # the № cell as read ("15"); None for sub-rows
    row_number: Mapped[str | None] = mapped_column(sa.String(10))
    # The row's text left of the outcome columns as the scan's text layer has it (kk/ru/en names, credits); OCR
    # noise included, which is why it is matched to the site's discipline rather than shown as a name.
    text: Mapped[str] = mapped_column(sa.Text)
    outcome_numbers: Mapped[list[int]] = mapped_column(sa.JSON, default=list)
    page: Mapped[int]
    # The site's discipline this row was matched to by name, and how well (0-100); None when nothing matched.
    program_discipline_id: Mapped[uuid.UUID | None] = mapped_column(
        sa.ForeignKey("program_disciplines.id", ondelete="SET NULL")
    )
    match_score: Mapped[int | None]
