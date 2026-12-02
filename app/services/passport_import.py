"""Import program passports read from the scanned PDFs (scripts/passports) into program_passports.

The bundle is one JSON file:
    {"passports": [{"code": "6B03104", "year": 2025, "file": "...pdf", "title": "...",
                    "goal": {"ru": ..., "kk": ..., "en": ...},
                    "outcomes": [{"number": 1, "text": {"ru": ..., "kk": ..., "en": ...}}, ...],
                    "rows": [{"page": 5, "text": "15 Жаңа кезеңдегі ... / История ... 5", "outcomes": [1]}, ...]}]}

A passport is identified by code and year; importing it again replaces its outcomes and rows, which are machine
readings nobody edits. Each row is matched by name to a discipline the site lists for the program, in the database
it is imported into (discipline ids differ between databases). The latest edition of each code is marked current.

The current edition's goal and outcomes are then copied onto the program, the passport being the authority over the
site. Corrections are made there, on the program page (program_outcomes.py); a program whose outcomes were edited by
hand keeps them until someone restores the passport's text.
"""

import re
from datetime import UTC, datetime
from typing import Any

import sqlalchemy as sa
from rapidfuzz import fuzz
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import PassportDiscipline, PassportOutcome, Program, ProgramDiscipline, ProgramPassport
from app.services.program_import import normalize_code, replace_outcomes

# partial_ratio of a site name inside the row's text; lower scores were wrong names in Dec 2026
MATCH_MIN = 85
_ROW_NUMBER = re.compile(r"^(\d{1,2})\s")


def _norm(text: str) -> str:
    return re.sub(r"[^\w]+", " ", text.lower().replace("ё", "е")).strip()


def match(row: str, disciplines: list[ProgramDiscipline]) -> tuple[ProgramDiscipline | None, int]:
    """The site discipline whose Russian or English name best appears in a matrix row, and the score. A short name
    ("Маркетинг") also appears inside longer ones, so at a tie the longer name wins."""
    text = _norm(row)
    best, best_score, best_len = None, 0.0, 0
    for d in disciplines:
        for lang in ("ru", "en"):
            name = _norm((d.name or {}).get(lang) or "")
            if len(name) < 5:
                continue
            score = fuzz.partial_ratio(name, text)
            if score > best_score or (score == best_score and len(name) > best_len):
                best, best_score, best_len = d, score, len(name)
    return (best, round(best_score)) if best_score >= MATCH_MIN else (None, round(best_score))


async def import_bundle(session: AsyncSession, data: dict[str, Any]) -> list[dict]:
    """Create or replace every passport in the bundle; one report line per passport. The caller commits, or
    rolls back for a dry run."""
    now = datetime.now(UTC)
    report = []
    for item in data.get("passports", []):
        code = normalize_code(item["code"])
        year = int(item["year"])
        program = await session.scalar(sa.select(Program).where(Program.code == code))
        passport = await session.scalar(
            sa.select(ProgramPassport).where(ProgramPassport.code == code, ProgramPassport.year == year)
        )
        created = passport is None
        if passport is None:
            passport = ProgramPassport(code=code, year=year, imported_at=now, filename=item["file"])
            session.add(passport)
        passport.program_id = program.id if program else None
        passport.filename = item["file"]
        passport.title = item.get("title")
        passport.goal = item.get("goal")
        passport.imported_at = now
        if not created:
            # Delete the old readings first: the unit of work inserts new rows before deleting orphans, and outcome
            # numbers are unique per passport.
            passport.outcomes.clear()
            passport.disciplines.clear()
            await session.flush()
        passport.outcomes = [
            PassportOutcome(number=int(o["number"]), text=o["text"]) for o in item.get("outcomes", [])
        ]
        disciplines = list(program.disciplines) if program else []
        rows, matched = [], 0
        for position, row in enumerate(item.get("rows", []), start=1):
            site, score = match(row["text"], disciplines) if disciplines else (None, None)
            matched += site is not None
            number = _ROW_NUMBER.match(row["text"])
            rows.append(
                PassportDiscipline(
                    position=position,
                    row_number=number.group(1) if number else None,
                    text=row["text"],
                    outcome_numbers=sorted(set(row.get("outcomes") or [])),
                    page=int(row["page"]),
                    program_discipline_id=site.id if site else None,
                    match_score=score,
                )
            )
        passport.disciplines = rows
        columns = max((n for r in rows for n in r.outcome_numbers), default=0)
        report.append(
            {
                "code": code,
                "year": year,
                "created": created,
                "program": program.code if program else None,
                "outcomes": len(passport.outcomes),
                "highest_marked": columns,
                "rows": len(rows),
                "matched": matched,
                "site_disciplines": len(disciplines),
            }
        )
    await session.flush()
    # The latest edition of each code is the one in force.
    latest = dict(
        (
            await session.execute(
                sa.select(ProgramPassport.code, sa.func.max(ProgramPassport.year)).group_by(
                    ProgramPassport.code
                )
            )
        ).all()
    )
    for passport in (await session.scalars(sa.select(ProgramPassport))).all():
        passport.is_current = passport.year == latest[passport.code]
    await session.flush()

    # The passport is the authority on the outcomes: the current edition's go onto the program, unless someone has
    # edited the program's outcomes by hand since.
    by_edition = {(r["code"], r["year"]): r for r in report}
    for passport in (
        await session.scalars(sa.select(ProgramPassport).where(ProgramPassport.is_current))
    ).all():
        line = by_edition.get((passport.code, passport.year))
        if line is None or passport.program_id is None or not outcome_texts(passport):
            continue
        program = await session.get(Program, passport.program_id)
        if program.outcomes_edited_at is not None:
            line["program_outcomes"] = "kept, edited by hand"
        else:
            apply_to_program(program, passport)
            line["program_outcomes"] = "set from the passport"
    await session.flush()
    return report


def _clean(text: dict | None) -> dict[str, str]:
    return {lang: " ".join(v.split()) for lang, v in (text or {}).items() if v and v.strip()}


def outcome_texts(passport: ProgramPassport) -> list[dict[str, str]]:
    """The passport's outcomes in number order, empty languages left out (the shape ProgramOutcome.text has)."""
    return [t for o in passport.outcomes if (t := _clean(o.text))]


def apply_to_program(program: Program, passport: ProgramPassport) -> None:
    """The program's outcomes and goal become the passport's. Outcome rows keep their ids by number, so the links
    earlier checks made to them stay."""
    replace_outcomes(program, outcome_texts(passport))
    if goal := _clean(passport.goal):
        program.goal = goal
    program.outcomes_source = "passport"
    program.outcomes_edited_at = None
