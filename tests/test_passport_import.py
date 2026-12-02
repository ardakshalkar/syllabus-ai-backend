"""Program passports read from the scanned PDFs (`python -m app.cli import-passports`)."""

import sqlalchemy as sa

from app.db import pg
from app.models import Program, ProgramDiscipline, ProgramPassport, School
from app.services import passport_import as pas
from app.services import program_import as pi
from tests.test_program_import import site_program

TEXT = {"ru": "Применяет", "kk": "Қолданады", "en": "Applies"}


def bundle(year=2025, rows=None, outcomes=2) -> dict:
    return {
        "passports": [
            {
                "code": "6В04103",  # Cyrillic В, as in the file names
                "year": year,
                "file": f"Паспорт ОП 6В04103 Финансы {year}.pdf",
                "title": "Финансы",
                "goal": TEXT,
                "outcomes": [{"number": n, "text": TEXT} for n in range(1, outcomes + 1)],
                "rows": rows
                if rows is not None
                else [
                    {"page": 5, "text": "12 Статистика / Statistics ru 5", "outcomes": [2, 1, 1]},
                    {"page": 5, "text": "13 Корпоративные финансы Corporate finance ru 6", "outcomes": [2]},
                    {"page": 6, "text": "Дипломная работа 8", "outcomes": []},
                ],
            }
        ]
    }


async def _program(session) -> None:
    session.add(School(slug="economics-management", name="Школа экономики и менеджмента"))
    await session.flush()
    await pi.import_programs(session, [site_program()])


def test_match_prefers_the_longer_name_at_a_tie():
    short = ProgramDiscipline(name={"ru": "Маркетинг"})
    long = ProgramDiscipline(name={"ru": "Цифровой маркетинг"})
    found, score = pas.match("7 Цифровой маркетинг / Digital marketing 5", [short, long])
    assert found is long and score == 100
    assert pas.match("Дипломная работа", [short, long])[0] is None


async def test_import_links_rows_to_site_disciplines_and_replaces_on_reimport(ref):
    async with pg.session_scope() as session:
        await _program(session)
        report = await pas.import_bundle(session, bundle())
    assert (report[0]["created"], report[0]["program"], report[0]["rows"], report[0]["matched"]) == (
        True,
        "6B04103",
        3,
        2,
    )

    async with pg.session_scope() as session:
        passport = await session.scalar(sa.select(ProgramPassport))
        program = await session.scalar(sa.select(Program).where(Program.code == "6B04103"))
        assert passport.code == "6B04103" and passport.program_id == program.id and passport.is_current
        assert [o.number for o in passport.outcomes] == [1, 2]
        first, second, thesis = passport.disciplines
        assert first.row_number == "12" and first.outcome_numbers == [1, 2]
        sites = {d.id: d.name["en"] for d in program.disciplines}
        assert sites[first.program_discipline_id] == "Statistics en"
        assert sites[second.program_discipline_id] == "Corporate finance en"
        assert thesis.row_number is None and thesis.program_discipline_id is None

    # Importing again replaces the readings instead of adding to them.
    async with pg.session_scope() as session:
        report = await pas.import_bundle(
            session, bundle(rows=[{"page": 4, "text": "Статистика", "outcomes": [1]}])
        )
    assert report[0]["created"] is False
    async with pg.session_scope() as session:
        passport = await session.scalar(sa.select(ProgramPassport))
        assert [d.text for d in passport.disciplines] == ["Статистика"]


async def test_latest_edition_is_current(ref):
    async with pg.session_scope() as session:
        await pas.import_bundle(session, bundle(year=2024))
        await pas.import_bundle(session, bundle(year=2025))
    async with pg.session_scope() as session:
        current = dict(
            (await session.execute(sa.select(ProgramPassport.year, ProgramPassport.is_current))).all()
        )
    assert current == {2024: False, 2025: True}
