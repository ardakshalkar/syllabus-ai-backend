"""Which study plan courses of a semester have a syllabus (services/plan_coverage.py, GET /study-plans/coverage)."""

import uuid

from app.db import pg
from app.documents import ExtractedDocument
from app.models import Program
from app.services import study_plans as sp
from app.services.plan_coverage import academic_term, course_key
from seed.samples import sample_syllabus
from tests.conftest import create_syllabus, upload


def test_a_semester_is_a_term_of_an_academic_year():
    assert academic_term("Fall 2026") == (2026, 1)
    assert academic_term("Spring 2027") == (2026, 2)
    assert academic_term("Осень 2026") == (2026, 1)
    assert academic_term("Summer 2026") is None
    assert course_key("AI 2101", "Artificial Intelligence") == "c:ai2101"
    assert course_key(None, "Artificial  Intelligence") == "t:artificial intelligence"


def _c(code, title, year=2, term=1, group=None):
    return {
        "code": code,
        "title": title,
        "names": {"en": title},
        "credits": 5,
        "year": year,
        "term": term,
        "elective_group": group,
    }


def _plan(code, intake, courses, pid):
    return {"program_code": code, "intake_year": intake, "platonus_curriculum_id": pid, "courses": courses}


async def _setup(ref):
    async with pg.session_scope() as session:
        for code, school in (("6B06170", "digital"), ("6B06171", "digital"), ("6B04170", "economics")):
            session.add(
                Program(
                    slug=code.lower(),
                    code=code,
                    name=f"Program {code}",
                    school_id=ref["schools"][school].id,
                    degree_level="Bachelor",
                )
            )
    async with pg.session_scope() as session:
        await sp.import_export(
            session,
            {
                "plans": [
                    # Intake 2025 is in its second year in Fall 2026.
                    _plan(
                        "6B06170",
                        2025,
                        [
                            _c("AI 2101", "Artificial Intelligence"),
                            _c("DB 2102", "Databases"),
                            _c("ETH 2103", "Ethics", group="G1"),
                            _c("RE 2104", "Robot ethics", group="G1"),
                            _c("ML 2201", "Machine Learning", term=2),  # spring: not expected in the fall
                        ],
                        3001,
                    ),
                    _plan("6B06170", 2021, [_c("OLD 4101", "Old course", year=4)], 3002),  # graduated
                    _plan("6B04170", 2024, [_c("EC 3101", "Econometrics", year=3)], 3003),
                ]
            },
        )


def _program(data, school_name, code):
    school = next(s for s in data["schools"] if s["school_name"] == school_name)
    return school, next(p for p in school["programs"] if p["program_code"] == code)


async def test_the_provost_sees_every_school_and_what_is_missing(ref, client_for):
    await _setup(ref)
    await create_syllabus(
        client_for(ref["users"]["shalkar"]), ref["courses"]["ai"].id
    )  # "Artificial Intelligence"
    provost = client_for(ref["users"]["provost"])
    data = (await provost.get("/study-plans/coverage", params={"semester": "Fall 2026"})).json()
    assert data["supported"] and (data["academic_year"], data["term"]) == (2026, 1)
    assert data["first_year_missing"] is True

    school, program = _program(data, "School of Digital Technologies", "6B06170")
    [plan] = program["plans"]  # the 2021 plan has graduated
    assert (plan["intake_year"], plan["year"]) == (2025, 2)
    assert [s["code"] for s in plan["required"]] == ["AI 2101", "DB 2102"]
    ai = plan["required"][0]
    assert ai["syllabi"][0]["how"] == "name" and ai["syllabi"][0]["name"] == "Artificial Intelligence"
    assert plan["required"][1]["syllabi"] == []
    assert [o["code"] for o in plan["electives"][0]["options"]] == ["ETH 2103", "RE 2104"]
    assert (plan["expected"], plan["covered"]) == (3, 1)
    assert school["programs_without_plan"] == ["6B06171"]

    _, econ = _program(data, "School of Economics and Management", "6B04170")
    assert (econ["expected"], econ["covered"]) == (1, 0)
    assert (data["expected"], data["covered"]) == (4, 1)

    spring = (await provost.get("/study-plans/coverage", params={"semester": "Spring 2027"})).json()
    _, program = _program(spring, "School of Digital Technologies", "6B06170")
    assert [s["code"] for s in program["plans"][0]["required"]] == ["ML 2201"]
    summer = (await provost.get("/study-plans/coverage", params={"semester": "Summer 2026"})).json()
    assert summer["supported"] is False and summer["schools"] == []


async def test_a_school_sees_its_own_programs_and_a_professor_nothing(ref, client_for):
    await _setup(ref)
    admin = client_for(ref["users"]["admin.digital"])
    data = (await admin.get("/study-plans/coverage", params={"semester": "Fall 2026"})).json()
    assert [s["school_name"] for s in data["schools"]] == ["School of Digital Technologies"]
    head = client_for(ref["users"]["head.cs"])
    assert (await head.get("/study-plans/coverage", params={"semester": "Fall 2026"})).status_code == 200
    professor = client_for(ref["users"]["shalkar"])
    assert (await professor.get("/study-plans/coverage", params={"semester": "Fall 2026"})).status_code == 403


async def test_the_school_says_which_course_a_syllabus_is(ref, client_for):
    await _setup(ref)
    ml = await create_syllabus(client_for(ref["users"]["lee"]), ref["courses"]["ml"].id)  # not "Databases"
    admin = client_for(ref["users"]["admin.digital"])
    key = course_key("DB 2102", "Databases")
    body = {"syllabus_id": ml["id"], "course_key": key}

    professor = client_for(ref["users"]["lee"])
    assert (await professor.post("/study-plans/coverage/links", json=body)).status_code == 403
    unknown = {"syllabus_id": ml["id"], "course_key": "c:nosuch1"}
    assert (await admin.post("/study-plans/coverage/links", json=unknown)).status_code == 422
    assert (await admin.post("/study-plans/coverage/links", json=body)).status_code == 204
    assert (await admin.post("/study-plans/coverage/links", json=body)).status_code == 204  # twice is fine

    data = (await admin.get("/study-plans/coverage", params={"semester": "Fall 2026"})).json()
    _, program = _program(data, "School of Digital Technologies", "6B06170")
    db = program["plans"][0]["required"][1]
    assert db["syllabi"] == [{"id": ml["id"], "name": "Machine Learning", "how": "school"}]

    gone = await admin.delete("/study-plans/coverage/links", params=body)
    assert gone.status_code == 204
    data = (await admin.get("/study-plans/coverage", params={"semester": "Fall 2026"})).json()
    _, program = _program(data, "School of Digital Technologies", "6B06170")
    assert program["plans"][0]["required"][1]["syllabi"] == []


async def test_the_header_of_a_syllabus_finds_its_plan_course(ref, client_for):
    await _setup(ref)
    lead = client_for(ref["users"]["lee"])
    syllabus = await create_syllabus(lead, ref["courses"]["ml"].id)
    uploaded = await upload(lead, syllabus["id"], sample_syllabus("Machine Learning", with_issues=False))
    doc = await ExtractedDocument.find_one(
        ExtractedDocument.version_id == uuid.UUID(uploaded["version"]["id"])
    )
    doc.content.raw_text = (
        "| Programme | Course code and title | Semester | Credits |\n| --- | --- | --- | --- |\n"
        "| 6B06170 | ETH 2103 Ethics | Fall | 5 |\n"
    )
    await doc.save()
    data = (
        await client_for(ref["users"]["provost"]).get(
            "/study-plans/coverage", params={"semester": "Fall 2026"}
        )
    ).json()
    _, program = _program(data, "School of Digital Technologies", "6B06170")
    [group] = program["plans"][0]["electives"]
    assert group["options"][0]["syllabi"][0]["how"] == "header"
    assert program["plans"][0]["covered"] == 1  # the list of electives is filled by one of its courses
