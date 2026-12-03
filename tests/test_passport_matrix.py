"""The outcomes a program passport's achievability matrix assigns to a course, and how a check passes them on to the
criterion on course and program outcomes (services/passport_matrix.py, services/checks.program_context)."""

from datetime import UTC, datetime

from app.ai.types import ExtractedContent
from app.db import pg
from app.models import (
    CourseProgram,
    LinkSource,
    PassportDiscipline,
    PassportOutcome,
    Program,
    ProgramOutcome,
    ProgramPassport,
)
from app.services import checks
from app.services import passport_matrix as pm

ROWS = [
    ("12 Жасанды интеллект / Искусственный интеллект / Artificial Intelligence 5", [2, 3]),
    ("13 Маркетинг / Маркетинг / Marketing 5", [1]),
    ("14 Цифрлық маркетинг / Цифровой маркетинг / Digital marketing 5", [3]),
    ("15 Деректер базасы / Базы данных / Databases 5", []),
    ("16 Корпоративные финансы / Corporate finance 6", [1]),
    ("27 Корпоративтік қаржы / Корпоративные финансы / Corporate finance 6", [2]),
]


def program(*, source="passport", outcomes=3, passport_outcomes=3, rows=ROWS) -> Program:
    passport = ProgramPassport(
        code="6B06199",
        year=2025,
        filename="p.pdf",
        is_current=True,
        imported_at=datetime.now(UTC),
        outcomes=[PassportOutcome(number=n, text={"en": f"LO {n}"}) for n in range(1, passport_outcomes + 1)],
        disciplines=[
            PassportDiscipline(position=i, text=t, outcome_numbers=o, page=4)
            for i, (t, o) in enumerate(rows, 1)
        ],
    )
    return Program(
        code="6B06199",
        outcomes_source=source,
        outcomes=[ProgramOutcome(number=n, text={"en": f"LO {n}"}) for n in range(1, outcomes + 1)],
        passports=[passport],
    )


def test_a_course_is_found_by_any_of_its_names_in_the_row():
    row = pm.assigned(program(), ["Искусственный интеллект"])
    assert (row.discipline, row.outcomes, row.year) == ("Искусственный интеллект", [2, 3], 2025)
    assert pm.assigned(program(), ["Syllabus", "Artificial Inteligence"]).outcomes == [2, 3]  # a typo
    assert "PLO2, PLO3" in pm.context_line(row)


def test_a_short_name_is_not_found_inside_a_longer_one():
    assert pm.assigned(program(), ["Маркетинг"]).outcomes == [1]
    assert pm.assigned(program(), ["Digital marketing"]).outcomes == [3]


def test_doubt_gives_no_row():
    assert pm.assigned(program(), ["Philosophy"]) is None
    assert (
        pm.assigned(program(), ["Базы данных"]) is None
    )  # a row with no marks was not read, it is not "none"
    # The same name in two rows with different marks: both are taken (one discipline over two pages).
    assert pm.assigned(program(), ["Corporate finance"]).outcomes == [1, 2]


def test_the_matrix_counts_only_while_the_numbers_are_the_passports():
    assert pm.assigned(program(source="site"), ["Artificial Intelligence"]) is None
    assert pm.assigned(program(outcomes=2), ["Artificial Intelligence"]) is None  # an outcome was deleted
    assert pm.assigned(program(), ["Artificial Intelligence"]) is not None


async def test_a_check_tells_the_criterion_which_outcomes_the_matrix_assigns(ref):
    course = ref["courses"]["ai"]
    async with pg.session_scope() as session:
        p = program()
        p.slug, p.name, p.degree_level = "6b06199", "Program 6B06199", "Bachelor"
        p.school_id = ref["schools"]["digital"].id
        passport = p.passports[0]  # Program.passports is view-only: the passport is saved on its own
        session.add(p)
        await session.flush()
        passport.program_id = p.id
        session.add(passport)
        session.add(CourseProgram(course_id=course.id, program_id=p.id, source=LinkSource.manual))

    content = ExtractedContent(raw_text="Course: Artificial Intelligence", paragraphs=[])
    got = await checks.program_context(course.id, content, record=False)
    assert [(r.program_code, r.outcomes) for r in got.matrix] == [("6B06199", [2, 3])]
    assert "is assigned PLO2, PLO3" in got.context[checks.PASSPORT]
