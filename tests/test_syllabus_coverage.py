"""Which listed courses of a program have a syllabus, and what happens when a course has several files."""

from datetime import UTC, datetime

import sqlalchemy as sa

from app.db import pg
from app.enums import AiStatus, Role, SessionScope, VersionSource
from app.models import (
    CheckSession,
    Course,
    CourseProgram,
    LinkSource,
    Program,
    ProgramDiscipline,
    ProgramOutcome,
    RoleAssignment,
    School,
    Semester,
    Syllabus,
    SyllabusVersion,
    UploadFolder,
    User,
)
from app.services import sessions, syllabus_coverage

SEMESTER = "Fall 2026"


async def _setup(ref) -> dict:
    """A program listing Civil law, Tax law and Roman law; two files for Civil law (the second one newer), one for
    Tax law and a stray file that matches nothing."""
    school = ref["schools"]["digital"]
    out: dict = {}
    async with pg.session_scope() as session:
        program = Program(
            slug="law-1",
            code="6B03101",
            name="Law",
            school_id=school.id,
            degree_level="Bachelor",
            titles={"en": "Law"},
            outcomes=[ProgramOutcome(number=1, text={"en": "Knows law."})],
            disciplines=[
                ProgramDiscipline(number=i, name={"en": n})
                for i, n in enumerate(["Civil law", "Tax law", "Roman law"], 1)
            ],
        )
        session.add(program)
        await session.flush()
        out["program"] = program.id
        placeholder = ref["programs"]["cs"].id
        files = [
            ("civil-old", "Civil law", "Civil law · old.pdf", datetime(2026, 8, 1, tzinfo=UTC)),
            ("civil-new", "Civil law", "Civil law · new.pdf", datetime(2026, 9, 1, tzinfo=UTC)),
            ("tax", "Tax law", "Tax law", datetime(2026, 8, 5, tzinfo=UTC)),
            (
                "stray",
                "Underwater basket weaving",
                "Underwater basket weaving",
                datetime(2026, 8, 6, tzinfo=UTC),
            ),
        ]
        for slug, discipline, name, modified in files:
            course = Course(slug=slug, name=name, program_id=placeholder, credits=3, discipline=discipline)
            session.add(course)
            await session.flush()
            session.add(CourseProgram(course_id=course.id, program_id=program.id, source=LinkSource.folder))
            syllabus = Syllabus(course_id=course.id, language="en", semester=SEMESTER, current_version=1)
            session.add(syllabus)
            await session.flush()
            session.add(
                SyllabusVersion(
                    syllabus_id=syllabus.id,
                    version=1,
                    filename=f"{name}.pdf",
                    content_type="application/pdf",
                    size=1,
                    source=VersionSource.drive,
                    drive_modified_at=modified,
                )
            )
            out[slug] = syllabus.id
    return out


def _state(view: dict) -> dict[str, str]:
    return {c["name"]["en"]: c["state"] for c in view["courses"]}


async def test_found_missing_and_several(ref, client_for):
    ids = await _setup(ref)
    kok = client_for(ref["users"]["kok"])

    # Before anything settles the duplicates: both Civil law files count, so the course is "multiple".
    view = (
        await kok.get(f"/programs/{ids['program']}/syllabus-coverage", params={"semester": SEMESTER})
    ).json()
    assert _state(view) == {"Civil law": "multiple", "Tax law": "found", "Roman law": "none"}
    assert [e["course_name"] for e in view["extra"]] == ["Underwater basket weaving"]

    async with pg.session_scope() as session:
        assert await syllabus_coverage.resolve(session, SEMESTER) == 1  # the older Civil law file waits
        assert await syllabus_coverage.resolve(session, SEMESTER) == 0  # and nothing more to do

    view = (
        await kok.get(f"/programs/{ids['program']}/syllabus-coverage", params={"semester": SEMESTER})
    ).json()
    civil = next(c for c in view["courses"] if c["name"]["en"] == "Civil law")
    assert {e["course_name"]: e["inclusion"] for e in civil["syllabi"]} == {
        "Civil law · new.pdf": "active",
        "Civil law · old.pdf": "pending",
    }
    assert view["counts"] == {"found": 1, "none": 1, "multiple": 1}

    summary = (
        await kok.get(
            f"/schools/{ref['schools']['digital'].id}/syllabus-coverage", params={"semester": SEMESTER}
        )
    ).json()
    row = next(p for p in summary["programs"] if p["code"] == "6B03101")
    assert (row["listed"], row["found"], row["none"], row["multiple"], row["extra"]) == (3, 1, 1, 1, 1)


async def test_the_school_decides_and_a_decision_stays(ref, client_for):
    ids = await _setup(ref)
    admin = client_for(ref["users"]["admin.digital"])
    async with pg.session_scope() as session:
        await syllabus_coverage.resolve(session, SEMESTER)

    # Count the older file too: Civil law now has two counted files, still "multiple" until someone picks one.
    added = await admin.put(f"/syllabi/{ids['civil-old']}/inclusion", json={"inclusion": "active"})
    assert added.status_code == 200 and added.json()["decided"] is True
    async with pg.session_scope() as session:
        await syllabus_coverage.resolve(session, SEMESTER)  # does not undo the School's answer
        old = await session.get(Syllabus, ids["civil-old"])
        assert old.inclusion == "active" and old.inclusion_decided_by is not None

    # Make the older one primary: the newer goes back to waiting.
    await admin.put(
        f"/syllabi/{ids['civil-old']}/inclusion", json={"inclusion": "active", "make_primary": True}
    )
    async with pg.session_scope() as session:
        states = {s: (await session.get(Syllabus, ids[s])).inclusion for s in ("civil-old", "civil-new")}
    assert states == {"civil-old": "active", "civil-new": "pending"}

    # Leave a file out for good.
    await admin.put(f"/syllabi/{ids['civil-new']}/inclusion", json={"inclusion": "excluded"})
    async with pg.session_scope() as session:
        await syllabus_coverage.resolve(session, SEMESTER)
        assert (await session.get(Syllabus, ids["civil-new"])).inclusion == "excluded"

    assert (
        await admin.put(f"/syllabi/{ids['tax']}/inclusion", json={"inclusion": "maybe"})
    ).status_code == 422


async def test_every_screen_counts_the_same_syllabi(ref, client_for):
    """Found is the files in use, on every screen; what is checked leaves out the ones waiting for the School."""
    ids = await _setup(ref)
    digital = ref["schools"]["digital"]
    async with pg.session_scope() as session:
        await syllabus_coverage.resolve(session, SEMESTER)  # civil-old waits
        folder = UploadFolder(school_id=digital.id, path="Digital / Fall", semester=SEMESTER)
        session.add(folder)
        session.add(Semester(name=SEMESTER))
        await session.flush()
        for slug in ("civil-old", "civil-new", "tax", "stray"):
            (await session.get(Syllabus, ids[slug])).folder_id = folder.id
        tax = await session.get(Syllabus, ids["tax"])
        tax.ai_status, tax.issues = AiStatus.checked, 0
        # Two more that no number is about: one left Drive, one was left out.
        placeholder = ref["programs"]["cs"].id
        for slug, gone in (
            ("moved", {"drive_missing_at": datetime.now(UTC)}),
            ("out", {"excluded_at": datetime.now(UTC)}),
        ):
            course = Course(slug=slug, name=slug, program_id=placeholder, credits=3)
            session.add(course)
            await session.flush()
            session.add(
                Syllabus(
                    course_id=course.id,
                    language="en",
                    semester=SEMESTER,
                    current_version=1,
                    folder_id=folder.id,
                    ai_status=AiStatus.checked,
                    issues=1,
                    **gone,
                )
            )

    params = {"semester": SEMESTER}
    for who in ("provost", "admin.digital"):
        client = client_for(ref["users"][who])
        rows = (await client.get("/collection", params=params)).json()
        school = next(r for r in rows if r["school_id"] == str(digital.id))
        assert [school[k] for k in ("found", "waiting", "checked", "remaining")] == [4, 1, 1, 2], who
        row = next(f for f in school["folders"] if f["path"] == "Digital / Fall")
        assert [row[k] for k in ("found", "waiting", "checked", "with_findings", "held")] == [4, 1, 1, 0, 6]

        everything = (await client.get("/syllabi", params=params)).json()
        assert everything["total"] == 4
        assert sorted(s["inclusion"] for s in everything["items"]) == ["active"] * 3 + ["pending"]
        to_check = (await client.get("/syllabi", params={**params, "counted": True})).json()
        assert to_check["total"] == 3

        totals = (await client.get("/analysis", params=params)).json()["totals"]
        assert [totals[k] for k in ("found", "waiting", "checked")] == [3, 1, 1]
        overview = (await client.get("/overview", params=params)).json()
        mine = next(r for r in overview if r["school_id"] == str(digital.id))
        assert [mine[k] for k in ("found", "waiting", "checked")] == [4, 1, 1]
        course_list = (await client.get("/course-list", params=params)).json()["schools"]
        listed = next(s for s in course_list if s["school_id"] == str(digital.id))
        names = {s["id"] for s in listed["found"]} | {s["id"] for p in listed["programs"] for s in p["found"]}
        assert len(names) == 4

        picker = next(s for s in (await client.get("/semesters")).json() if s["name"] == SEMESTER)
        assert (picker["syllabi_total"], picker["syllabi_checked"]) == (3, 1)

    # A file set aside for another one leaves the counts, and is still there for whoever opens its course.
    async with pg.session_scope() as session:
        old = await session.get(Syllabus, ids["civil-old"])
        old.inclusion = "excluded"
        course_id = str(old.course_id)
    provost = client_for(ref["users"]["provost"])
    assert (await provost.get("/syllabi", params=params)).json()["total"] == 3
    assert (await provost.get("/syllabi", params={**params, "course_id": course_id})).json()["total"] == 1

    # What a check of the School takes is what the button beside it says.
    async with pg.session_scope() as session:
        probe = CheckSession(
            scope_type=SessionScope.school,
            scope_ref=digital.id,
            semester=SEMESTER,
            only_unchecked=True,
            only_checked=False,
        )
        assert len(await sessions._resolve_versions(session, probe)) == 2

    # Another School's administrator sees their own numbers in the semester picker, not the university's.
    async with pg.session_scope() as session:
        school = School(slug="other-school", name="Other School")
        person = User(email="other.admin@example.test", name="Other Admin")
        session.add_all([school, person])
        await session.flush()
        session.add(RoleAssignment(user_id=person.id, role=Role.school_admin, school_id=school.id))
    other = client_for(person)
    picker = next(s for s in (await other.get("/semesters")).json() if s["name"] == SEMESTER)
    assert (picker["syllabi_total"], picker["syllabi_checked"]) == (0, 0)


async def test_a_file_left_out_does_not_keep_the_other_one_waiting(ref, client_for):
    ids = await _setup(ref)
    admin = client_for(ref["users"]["admin.digital"])
    async with pg.session_scope() as session:
        await syllabus_coverage.resolve(session, SEMESTER)

    async def states() -> dict[str, str]:
        async with pg.session_scope() as session:
            return {k: (await session.get(Syllabus, ids[k])).inclusion for k in ("civil-old", "civil-new")}

    async def civil_law() -> tuple[str, list[str]]:
        url = f"/programs/{ids['program']}/syllabus-coverage"
        view = (await admin.get(url, params={"semester": SEMESTER})).json()
        course = next(c for c in view["courses"] if c["name"]["en"] == "Civil law")
        return course["state"], [s["syllabus_id"] for s in course["syllabi"]]

    assert await states() == {"civil-old": "pending", "civil-new": "active"}

    # The newest file is left out: the other one counts at once, and is the only one the course shows.
    url = f"/syllabi/{ids['civil-new']}/exclusion"
    assert (await admin.put(url, json={"excluded": True, "reason": "a draft"})).status_code == 200
    assert (await states())["civil-old"] == "active"
    assert await civil_law() == ("found", [str(ids["civil-old"])])
    async with pg.session_scope() as session:
        assert await syllabus_coverage.resolve(session, SEMESTER) == 0  # reading the folder again keeps it so

    # Put back, it is the newest again and the other one waits.
    assert (await admin.put(url, json={"excluded": False})).status_code == 200
    assert await states() == {"civil-old": "pending", "civil-new": "active"}
    assert (await civil_law())[0] == "multiple"


async def test_a_program_finds_its_syllabi_read_from_drive(ref, client_for):
    """They are filed under the School's placeholder program; which programs they are for is told by their links."""
    ids = await _setup(ref)
    digital = ref["schools"]["digital"]
    async with pg.session_scope() as session:
        other = Program(
            slug="law-2", code="6B03102", name="Tax", school_id=digital.id, degree_level="Bachelor"
        )
        session.add(other)
        await session.flush()
        tax = await session.get(Syllabus, ids["tax"])
        # The School moved Tax law to the other program: its word wins over the folder.
        session.add(CourseProgram(course_id=tax.course_id, program_id=other.id, source=LinkSource.manual))
        stray = await session.get(Syllabus, ids["stray"])
        await session.execute(sa.delete(CourseProgram).where(CourseProgram.course_id == stray.course_id))
        other_id = other.id

    async def check_takes(program_id) -> int:
        async with pg.session_scope() as session:
            probe = CheckSession(
                scope_type=SessionScope.program,
                scope_ref=program_id,
                semester=SEMESTER,
                only_unchecked=False,
                only_checked=False,
            )
            return len(await sessions._resolve_versions(session, probe))

    for who in ("provost", "admin.digital"):
        client = client_for(ref["users"][who])
        params = {"semester": SEMESTER}
        law = (await client.get("/syllabi", params={**params, "program_id": str(ids["program"])})).json()
        assert {s["id"] for s in law["items"]} == {str(ids["civil-old"]), str(ids["civil-new"])}
        moved = (await client.get("/syllabi", params={**params, "program_id": str(other_id)})).json()
        assert [s["id"] for s in moved["items"]] == [str(ids["tax"])] and moved["total"] == 1

        rows = {s["id"]: s for s in (await client.get("/syllabi", params=params)).json()["items"]}
        codes = {k: [p["code"] for p in rows[str(ids[k])]["programs"]] for k in ("civil-new", "tax", "stray")}
        assert codes == {"civil-new": ["6B03101"], "tax": ["6B03102"], "stray": []}
        detail = (await client.get(f"/syllabi/{ids['tax']}")).json()
        assert [p["code"] for p in detail["programs"]] == ["6B03102"]

    # A check of the program takes what the list shows.
    assert await check_takes(ids["program"]) == 2
    assert await check_takes(other_id) == 1
