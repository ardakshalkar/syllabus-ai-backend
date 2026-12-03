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


async def test_the_passport_outcomes_win_and_are_edited_on_the_program(ref, client_for):
    texts = [{"ru": f"РО паспорта {n}", "kk": "", "en": f"Passport LO {n}"} for n in (1, 2, 3)]
    data = bundle()
    data["passports"][0]["outcomes"] = [{"number": n, "text": t} for n, t in enumerate(texts, 1)]
    async with pg.session_scope() as session:
        await _program(session)
        program_id = await session.scalar(sa.select(Program.id).where(Program.code == "6B04103"))
        report = await pas.import_bundle(session, data)
    assert report[0]["program_outcomes"] == "set from the passport"

    kok = client_for(ref["users"]["kok"])
    got = (await kok.get(f"/programs/{program_id}")).json()
    assert got["outcomes_source"] == "passport" and got["passport_year"] == 2025
    assert [o["text"] for o in got["outcomes"]] == [
        {"ru": f"РО паспорта {n}", "en": f"Passport LO {n}"} for n in (1, 2, 3)
    ]
    assert got["goal"] == TEXT

    # The site is imported again: it does not overwrite the passport's outcomes or goal.
    async with pg.session_scope() as session:
        site_report = await pi.import_programs(session, [site_program()])
    assert site_report.outcomes_from_passport == ["6B04103"]
    got = (await kok.get(f"/programs/{program_id}")).json()
    assert len(got["outcomes"]) == 3 and got["goal"] == TEXT

    # Corrected on the program page; a new passport import keeps the correction.
    fixed = await kok.patch(f"/programs/{program_id}/outcomes/2", json={"text": {"ru": "Исправлено"}})
    assert fixed.status_code == 200, fixed.text
    async with pg.session_scope() as session:
        report = await pas.import_bundle(session, data)
    assert report[0]["program_outcomes"] == "kept, edited by hand"
    got = (await kok.get(f"/programs/{program_id}")).json()
    assert got["outcomes"][1]["text"] == {"ru": "Исправлено"} and got["outcomes_edited_at"]

    # Restoring puts the passport's text back, without reading the site.
    restored = await kok.delete(f"/programs/{program_id}/outcome-edits")
    assert restored.status_code == 200, restored.text
    body = restored.json()
    assert body["outcomes_edited_at"] is None and body["outcomes_source"] == "passport"
    assert body["outcomes"][1]["text"] == {"ru": "РО паспорта 2", "en": "Passport LO 2"}


async def test_latest_edition_is_current(ref):
    async with pg.session_scope() as session:
        await pas.import_bundle(session, bundle(year=2024))
        await pas.import_bundle(session, bundle(year=2025))
    async with pg.session_scope() as session:
        current = dict(
            (await session.execute(sa.select(ProgramPassport.year, ProgramPassport.is_current))).all()
        )
    assert current == {2024: False, 2025: True}
