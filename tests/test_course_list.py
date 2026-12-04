"""The course list of a semester (services/course_list.py, /course-list)."""

from tests.conftest import create_syllabus

FALL = "Fall 2026"


def _school(data, name="School of Digital Technologies"):
    return next(s for s in data["schools"] if s["school_name"] == name)


def _program(school, name):
    return next(p for p in school["programs"] if p["name"] == name)


async def _list(client, ref, school="digital"):
    response = await client.get(
        "/course-list", params={"semester": FALL, "school_id": str(ref["schools"][school].id)}
    )
    assert response.status_code == 200, response.text
    return _school(response.json(), ref["schools"][school].name)


async def test_syllabi_first_the_list_assembles_itself_then_the_file_decides(ref, client_for):
    await create_syllabus(client_for(ref["users"]["shalkar"]), ref["courses"]["ai"].id)
    await create_syllabus(client_for(ref["users"]["lee"]), ref["courses"]["ml"].id)
    admin = client_for(ref["users"]["admin.digital"])

    school = await _list(admin, ref)
    cs = _program(school, "Computer Science")
    assert cs["loaded"] is False and school["loaded"] is False
    assert sorted(s["name"] for s in cs["found"]) == ["Artificial Intelligence", "Machine Learning"]
    assert (school["expected"], school["covered"], school["missing"]) == (
        2,
        2,
        0,
    )  # nothing missing that we know of

    body = {
        "semester": FALL,
        "school_id": str(ref["schools"]["digital"].id),
        "csv": "Программа;Код;Название;Кредиты;Retake\n"
        "Computer Science;AI 2101;Artificial Intelligence;5;\n"
        "Computer Science;DB 2102;Databases;5;да\n"
        "Finance;FN 1;Corporate Finance;5;\n"
        "Computer Science;DB 2102;Databases;5;\n",
    }
    preview = (await admin.post("/course-list/csv", json=body)).json()
    assert (preview["added"], preview["errors"]) == (2, 2)
    assert [r["error"] for r in preview["rows"] if r["action"] == "error"] == ["unknown program", "repeated"]
    assert (await _list(admin, ref))["programs"][0]["loaded"] is False  # a preview changes nothing

    assert (await admin.put("/course-list/csv", json=body)).status_code == 200
    school = await _list(admin, ref)
    cs = _program(school, "Computer Science")
    assert cs["loaded"] is True
    ai, db = sorted(cs["courses"], key=lambda c: c["code"])
    assert [s["how"] for s in ai["syllabi"]] == ["name"] and db["syllabi"] == [] and db["retake"] is True
    assert [s["name"] for s in school["not_in_list"]] == ["Machine Learning"]
    assert (cs["expected"], cs["covered"]) == (2, 1)
    # Information Systems has no list and no syllabi: it expects nothing yet.
    assert (school["expected"], school["covered"], school["missing"]) == (2, 1, 1)

    # The School says Machine Learning is the Databases course of the list (a wrong file name), and AI is not AI.
    ml = school["not_in_list"][0]["id"]
    ai_syllabus = ai["syllabi"][0]["id"]
    assert (
        await admin.put(f"/course-list/courses/{db['id']}/syllabi", json={"syllabus_id": ml})
    ).status_code == 204
    r = await admin.put(
        f"/course-list/courses/{ai['id']}/syllabi", json={"syllabus_id": ai_syllabus, "linked": False}
    )
    assert r.status_code == 204
    cs = _program(await _list(admin, ref), "Computer Science")
    ai, db = sorted(cs["courses"], key=lambda c: c["code"])
    assert ai["syllabi"] == [] and [s["how"] for s in db["syllabi"]] == ["linked"]
    await admin.delete(f"/course-list/courses/{ai['id']}/syllabi/{ai_syllabus}")
    cs = _program(await _list(admin, ref), "Computer Science")
    assert [s["how"] for s in sorted(cs["courses"], key=lambda c: c["code"])[0]["syllabi"]] == ["name"]

    # Loading the file again: a course left out is removed, an unchanged one keeps its links.
    body["csv"] = "program,code,title,credits,retake\nComputer Science,DB 2102,Databases,6,yes\n"
    preview = (await admin.put("/course-list/csv", json=body)).json()
    assert (preview["updated"], [r["title"] for r in preview["removed"]]) == (1, ["Artificial Intelligence"])
    school = await _list(admin, ref)
    [db] = _program(school, "Computer Science")["courses"]
    assert db["credits"] == 6 and [s["how"] for s in db["syllabi"]] == ["linked"]
    assert [s["name"] for s in school["not_in_list"]] == ["Artificial Intelligence"]


async def test_list_first_then_syllabi_count_what_is_missing(ref, client_for):
    head = client_for(ref["users"]["head.cs"])
    cs_id = str(ref["programs"]["cs"].id)
    for code, title in (
        ("AI 2101", "Artificial Intelligence"),
        ("ML 3101", "Machine Learning"),
        (None, "Ethics"),
    ):
        r = await head.post(
            "/course-list/courses", json={"semester": FALL, "program_id": cs_id, "code": code, "title": title}
        )
        assert r.status_code == 201, r.text
    school = await _list(head, ref)
    assert (school["expected"], school["covered"], school["missing"]) == (3, 0, 3)

    await create_syllabus(client_for(ref["users"]["shalkar"]), ref["courses"]["ai"].id)
    school = await _list(head, ref)
    assert (school["expected"], school["covered"], school["missing"]) == (3, 1, 2)

    # Retake is only a mark; the same code again updates the course instead of adding one.
    ml = next(c for c in _program(school, "Computer Science")["courses"] if c["code"] == "ML 3101")
    r = await head.patch(f"/course-list/courses/{ml['id']}", json={"retake": True})
    assert r.json()["retake"] is True
    r = await head.post(
        "/course-list/courses", json={"semester": FALL, "program_id": cs_id, "code": "ml-3101", "title": "ML"}
    )
    assert r.status_code == 201 and r.json()["id"] == ml["id"]
    assert len(_program(await _list(head, ref), "Computer Science")["courses"]) == 3

    # Several at once, e.g. picked from a study plan's draft.
    r = await head.post(
        "/course-list/courses/bulk",
        json={
            "semester": FALL,
            "source": "plan",
            "rows": [{"program_id": cs_id, "code": "DB 1", "title": "Databases"}],
        },
    )
    assert r.json() == {"added": 1, "updated": 0, "same": 0}

    assert (await head.delete(f"/course-list/courses/{ml['id']}")).status_code == 204
    assert len(_program(await _list(head, ref), "Computer Science")["courses"]) == 3


async def test_who_may_read_and_change_the_list(ref, client_for):
    finance = str(ref["programs"]["finance"].id)
    add = {"semester": FALL, "program_id": finance, "title": "Corporate Finance"}
    assert (
        await client_for(ref["users"]["head.cs"]).post("/course-list/courses", json=add)
    ).status_code == 403
    assert (
        await client_for(ref["users"]["admin.digital"]).post("/course-list/courses", json=add)
    ).status_code == 403
    assert (
        await client_for(ref["users"]["shalkar"]).post("/course-list/courses", json=add)
    ).status_code == 403
    assert (
        await client_for(ref["users"]["provost"]).post("/course-list/courses", json=add)
    ).status_code == 201

    admin = client_for(ref["users"]["admin.digital"])
    economics = {"semester": FALL, "school_id": str(ref["schools"]["economics"].id)}
    assert (await admin.get("/course-list", params=economics)).status_code == 403
    mine = (await admin.get("/course-list", params={"semester": FALL})).json()
    assert [s["school_name"] for s in mine["schools"]] == ["School of Digital Technologies"]
    everything = (
        await client_for(ref["users"]["provost"]).get("/course-list", params={"semester": FALL})
    ).json()
    assert len(everything["schools"]) == 3 and everything["expected"] == 1
    nothing = (
        await client_for(ref["users"]["shalkar"]).get("/course-list", params={"semester": FALL})
    ).json()
    assert nothing["schools"] == []


async def test_a_study_plan_offers_a_draft(ref, client_for):
    import sqlalchemy as sa

    from app.db import pg
    from app.models import Program
    from tests.test_plan_coverage import _setup

    await _setup(ref)
    async with pg.session_scope() as session:
        program_id = await session.scalar(sa.select(Program.id).where(Program.code == "6B06170"))
    admin = client_for(ref["users"]["admin.digital"])
    await admin.post(
        "/course-list/courses",
        json={"semester": FALL, "program_id": str(program_id), "code": "AI 2101", "title": "AI"},
    )
    draft = (
        await admin.get("/course-list/plan-draft", params={"semester": FALL, "program_id": str(program_id)})
    ).json()
    assert draft["supported"] and draft["first_year_missing"]
    assert [(c["code"], c["elective_group"], c["in_list"]) for c in draft["courses"]] == [
        ("AI 2101", None, True),
        ("DB 2102", None, False),
        ("ETH 2103", "G1", False),
        ("RE 2104", "G1", False),
    ]
    # A semester whose name says neither fall nor spring offers every course of the plans, by year and term.
    summer = (
        await admin.get(
            "/course-list/plan-draft", params={"semester": "Summer 2026", "program_id": str(program_id)}
        )
    ).json()
    assert summer["supported"] and summer["all_terms"]
    courses = [(c["code"], c["year"], c["term"]) for c in summer["courses"]]
    assert ("ML 2201", 2, 2) in courses and ("DB 2102", 2, 1) in courses
    assert courses == sorted(courses, key=lambda c: (c[1], c[2]))


async def test_the_collection_page_counts_from_the_list(ref, client_for):
    await create_syllabus(client_for(ref["users"]["shalkar"]), ref["courses"]["ai"].id)
    provost = client_for(ref["users"]["provost"])

    def digital(rows):
        return next(r for r in rows if r["school_name"] == "School of Digital Technologies")

    row = digital((await provost.get("/collection", params={"semester": FALL})).json())
    assert (row["expected"], row["missing"], row["list_loaded"]) == (
        1,
        0,
        False,
    )  # the found syllabus stands for it

    cs_id = str(ref["programs"]["cs"].id)
    for title in ("Artificial Intelligence", "Databases"):
        await provost.post(
            "/course-list/courses", json={"semester": FALL, "program_id": cs_id, "title": title}
        )
    row = digital((await provost.get("/collection", params={"semester": FALL})).json())
    assert (row["expected"], row["missing"], row["list_programs_loaded"], row["list_programs"]) == (
        2,
        1,
        1,
        2,
    )
    # A professor reads their School's row as before, now with the counts.
    mine = (await client_for(ref["users"]["shalkar"]).get("/collection", params={"semester": FALL})).json()
    assert digital(mine)["missing"] == 1


async def test_with_no_study_plan_the_passport_offers_its_disciplines(ref, client_for):
    from datetime import UTC, datetime

    import sqlalchemy as sa

    from app.db import pg
    from app.models import PassportDiscipline, Program, ProgramDiscipline, ProgramPassport

    async with pg.session_scope() as session:
        program = await session.scalar(
            sa.select(Program)
            .where(Program.school_id == ref["schools"]["digital"].id)
            .order_by(Program.name)
            .limit(1)
        )
        site = ProgramDiscipline(
            program_id=program.id, number=1, name={"ru": "Менеджмент", "en": "Management"}
        )
        session.add(site)
        await session.flush()
        rows = [
            ("1 Менеджмент/ Менеджмент/ Management 2", site.id),  # matched: the site's names, not the scan's
            (
                "1 Fылыми-педагогикалык блок/ Научно-педагогический блок/ Scientific and pedagogical block",
                None,
            ),
            (
                '"Стратегиялык баскару" мамандануы/Трек "Стратегическое управление"/"Strategic Management" track',
                None,
            ),
            ("7 Бизнес-зерттеу/Бизнес-исследование/Busincss research 3", None),
            ("8 Бизнес-зерттеу/ Бизнес-исследование/ Business research 3", None),  # the same discipline again
        ]
        session.add(
            ProgramPassport(
                code=program.code or "7M00001",
                year=2025,
                program_id=program.id,
                filename="p.pdf",
                is_current=True,
                imported_at=datetime.now(UTC),
                disciplines=[
                    PassportDiscipline(
                        position=i, text=t, program_discipline_id=d, outcome_numbers=[1], page=4
                    )
                    for i, (t, d) in enumerate(rows, 1)
                ],
            )
        )
        program_id = program.id

    admin = client_for(ref["users"]["admin.digital"])
    school = await _list(admin, ref)
    assert next(p for p in school["programs"] if p["program_id"] == str(program_id))["draft"] == "passport"

    await admin.post(
        "/course-list/courses", json={"semester": FALL, "program_id": str(program_id), "title": "Менеджмент"}
    )
    draft = (
        await admin.get("/course-list/plan-draft", params={"semester": FALL, "program_id": str(program_id)})
    ).json()
    assert (draft["source"], draft["passport_year"]) == ("passport", 2025)
    assert [(c["title"], c["names"].get("en"), c["year"], c["in_list"]) for c in draft["courses"]] == [
        ("Менеджмент", "Management", None, True),
        ("Бизнес-исследование", "Busincss research", None, False),
    ]
    # A passport has no terms, so it is offered whatever the semester is called.
    summer = await admin.get(
        "/course-list/plan-draft", params={"semester": "Summer 2026", "program_id": str(program_id)}
    )
    assert summer.json()["source"] == "passport"

    added = await admin.post(
        "/course-list/courses/bulk",
        json={
            "semester": FALL,
            "source": "passport",
            "rows": [
                {
                    "program_id": str(program_id),
                    "title": "Бизнес-исследование",
                    "names": draft["courses"][1]["names"],
                }
            ],
        },
    )
    assert added.status_code == 200, added.text
    school = await _list(admin, ref)
    listed = next(p for p in school["programs"] if p["program_id"] == str(program_id))
    assert {c["title"]: c["source"] for c in listed["courses"]}["Бизнес-исследование"] == "passport"
    added = next(c for c in listed["courses"] if c["title"] == "Бизнес-исследование")
    assert added["added_by"]["email"] == ref["users"]["admin.digital"].email and added["added_at"]


async def test_electives_a_plan_gives_no_term_are_offered_apart(ref, client_for):
    import sqlalchemy as sa

    from app.db import pg
    from app.models import Program
    from app.services import study_plans as sp
    from tests.test_plan_coverage import _c, _plan, _setup

    await _setup(ref)
    async with pg.session_scope() as session:
        # Intake 2024 is in its third year; its electives are a pool with no year or term, as the advisor kept them.
        await sp.import_export(
            session,
            {
                "plans": [
                    _plan(
                        "6B06170",
                        2024,
                        [
                            _c("NET 3101", "Networks", year=3),
                            _c("LAW 9001", "IT law", year=None, term=None, group="AUTO_ELECT_MAJOR"),
                            _c("DB 2102", "Databases", year=None, term=None, group="AUTO_ELECT_MAJOR"),
                            _c("XX 9002", "Not an elective", year=None, term=None),
                        ],
                        3010,
                    )
                ]
            },
        )
        program_id = await session.scalar(sa.select(Program.id).where(Program.code == "6B06170"))
    admin = client_for(ref["users"]["admin.digital"])
    draft = (
        await admin.get("/course-list/plan-draft", params={"semester": FALL, "program_id": str(program_id)})
    ).json()
    rows = [(c["code"], c["year"], c["intake_year"]) for c in draft["courses"]]
    # The semester's courses first; then the pooled elective, with its plan's intake and no year. Databases is
    # already offered for the semester, and a course with no term and no group is not an elective: neither repeats.
    assert rows[-1] == ("LAW 9001", None, 2024)
    assert ("NET 3101", 3, 2024) in rows
    assert [r[0] for r in rows].count("DB 2102") == 1 and "XX 9002" not in [r[0] for r in rows]
    summer = (
        await admin.get(
            "/course-list/plan-draft", params={"semester": "Summer 2026", "program_id": str(program_id)}
        )
    ).json()
    assert summer["courses"][-1]["code"] == "LAW 9001" and summer["courses"][-1]["year"] is None
    # Asked for every term in a fall semester: all of them, the fall's marked as this semester's.
    wide = (
        await admin.get(
            "/course-list/plan-draft",
            params={"semester": FALL, "program_id": str(program_id), "all_terms": "true"},
        )
    ).json()
    marks = {c["code"]: c["this_term"] for c in wide["courses"]}
    assert wide["all_terms"] and marks["NET 3101"] and marks["DB 2102"] and not marks["ML 2201"]
    assert not marks["LAW 9001"]
