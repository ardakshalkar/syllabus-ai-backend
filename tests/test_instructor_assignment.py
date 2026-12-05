"""Who teaches a course of the semester's list: teachers by language stream, set by the administrator of the School
that teaches the course, saved to the same course in every program, loaded from a department's file; and a teacher
named there may submit the course's syllabus."""

import pytest
from fastapi import HTTPException

from app.services.course_list import clean_teachers, parse_load, stream_lang, teacher_list
from tests.conftest import create_syllabus

FALL = "Fall 2026"


# ---------------------------------------------------------------- without a database


def test_plain_addresses_keep_their_meaning_the_first_leads():
    assert clean_teachers(["A@narxoz.kz", "b@narxoz.kz"]) == [
        {"email": "a@narxoz.kz", "lang": None, "lead": True},
        {"email": "b@narxoz.kz", "lang": None, "lead": False},
    ]
    assert clean_teachers(None) is None and clean_teachers([]) == []


def test_streams_are_kept_leads_first_and_each_once():
    got = clean_teachers(
        [
            {"email": "b@narxoz.kz", "lang": "ru"},
            {"email": "a@narxoz.kz", "lang": "kk", "lead": True},
            {"email": "B@narxoz.kz", "lang": "ru"},
            {"email": "b@narxoz.kz", "lang": "en"},
        ]
    )
    assert got == [
        {"email": "a@narxoz.kz", "lang": "kk", "lead": True},
        {"email": "b@narxoz.kz", "lang": "ru", "lead": False},
        {"email": "b@narxoz.kz", "lang": "en", "lead": False},
    ]
    with pytest.raises(HTTPException):
        clean_teachers([{"email": "a@narxoz.kz", "lang": "de"}])
    with pytest.raises(HTTPException):
        clean_teachers([{"email": "not an address"}])


def test_the_old_stored_form_is_still_read():
    assert teacher_list(["a@narxoz.kz", "b@narxoz.kz"]) == [
        {"email": "a@narxoz.kz", "lang": None, "lead": True},
        {"email": "b@narxoz.kz", "lang": None, "lead": False},
    ]
    assert teacher_list(None) == []


def test_a_stream_language_is_read_from_common_words():
    assert stream_lang("Каз") == ("kk", True)
    assert stream_lang("русский") == ("ru", True)
    assert stream_lang("EN") == ("en", True)
    assert stream_lang("") == (None, True)
    assert stream_lang("немецкий") == (None, False)


def test_a_load_file_needs_a_teacher_and_a_course_column():
    rows, error = parse_load("код;преподаватель;язык\nAI 2101;a@narxoz.kz;рус\n")
    assert error is None and rows == [{"line": 2, "code": "AI 2101", "teacher": "a@narxoz.kz", "lang": "рус"}]
    assert parse_load("code;lang\nX;ru\n")[1]
    assert parse_load("")[1] == "The file is empty"


# ---------------------------------------------------------------- with the stack


def _course(data, school, program, title):
    s = next(x for x in data["schools"] if x["school_name"] == school)
    p = next(x for x in s["programs"] if x["name"] == program)
    return next(c for c in p["courses"] if c["title"] == title)


async def _add(client, program_id, title, **extra):
    response = await client.post(
        "/course-list/courses",
        json={"semester": FALL, "program_id": str(program_id), "title": title, **extra},
    )
    assert response.status_code == 201, response.text
    return response.json()


async def test_the_teaching_school_assigns_once_for_every_program(ref, client_for):
    admin = client_for(ref["users"]["admin.digital"])
    head = client_for(ref["users"]["head.cs"])
    cs, is_ = ref["programs"]["cs"].id, ref["programs"]["is"].id
    in_cs = await _add(admin, cs, "Discrete Mathematics", code="MATH 1101")
    in_is = await _add(admin, is_, "Discrete Mathematics", code="MATH 1101")
    assert in_cs["can_assign"] and in_cs["teachers"] == []

    teachers = [
        {"email": "lee@demo.narxoz.kz", "lang": "en", "lead": True},
        {"email": "new.person@narxoz.kz", "lang": "ru"},
    ]
    done = await admin.patch(f"/course-list/courses/{in_cs['id']}", json={"teachers": teachers})
    assert done.status_code == 200, done.text
    assert [(t["email"], t["lang"], t["lead"]) for t in done.json()["teachers"]] == [
        ("lee@demo.narxoz.kz", "en", True),
        ("new.person@narxoz.kz", "ru", False),
    ]
    data = (await admin.get("/course-list", params={"semester": FALL})).json()
    other = _course(data, "School of Digital Technologies", "Information Systems", "Discrete Mathematics")
    assert other["id"] == in_is["id"] and [t["email"] for t in other["teachers"]] == [
        "lee@demo.narxoz.kz",
        "new.person@narxoz.kz",
    ]

    # A Head of Program changes the list, not who teaches.
    refused = await head.patch(f"/course-list/courses/{in_cs['id']}", json={"teachers": []})
    assert refused.status_code == 403
    assert (await head.patch(f"/course-list/courses/{in_cs['id']}", json={"credits": 5})).status_code == 200
    # The row form always sends the teachers' addresses: unchanged, they ask for no right and keep their streams.
    form = {
        "code": "MATH 1101",
        "title": "Discrete Mathematics",
        "credits": 6,
        "retake": False,
        "teachers": ["lee@demo.narxoz.kz", "new.person@narxoz.kz"],
    }
    saved = await head.patch(f"/course-list/courses/{in_cs['id']}", json=form)
    assert saved.status_code == 200, saved.text
    assert [(t["lang"], t["lead"]) for t in saved.json()["teachers"]] == [("en", True), ("ru", False)]
    # A new program's row with an empty teacher field takes the course's teachers.
    in_finance = await _add(
        client_for(ref["users"]["provost"]),
        ref["programs"]["finance"].id,
        "Discrete Mathematics",
        code="MATH 1101",
        teachers=[],
        teaching_school_id=str(ref["schools"]["digital"].id),
    )
    assert [t["email"] for t in in_finance["teachers"]] == ["lee@demo.narxoz.kz", "new.person@narxoz.kz"]

    # The teacher sees the course, marked as leading a stream.
    mine = (await client_for(ref["users"]["lee"]).get("/course-list/mine", params={"semester": FALL})).json()
    assert {(c["program_name"], c["leads"]) for c in mine} == {
        ("Computer Science", True),
        ("Information Systems", True),
        ("Finance", True),
    }


async def test_a_service_course_is_found_and_assigned_by_the_school_that_teaches_it(ref, client_for):
    admin = client_for(ref["users"]["admin.digital"])
    provost = client_for(ref["users"]["provost"])
    cs, finance = ref["programs"]["cs"].id, ref["programs"]["finance"].id
    await _add(admin, cs, "Python Programming", code="CSE 1001", credits=5)
    await admin.patch(
        f"/course-list/courses/{(await _course_id(admin, 'Python Programming'))}",
        json={"teachers": ["sadykov@demo.narxoz.kz"]},
    )

    hits = (
        await provost.get(
            "/course-list/search", params={"semester": FALL, "q": "pyth", "program_id": str(finance)}
        )
    ).json()
    assert len(hits) == 1 and hits[0]["teaching_school_name"] == "School of Digital Technologies"
    assert [t["email"] for t in hits[0]["teachers"]] == ["sadykov@demo.narxoz.kz"]

    # Added to Finance with the School that teaches it: the same course, its teachers come along.
    added = await _add(
        provost,
        finance,
        hits[0]["title"],
        code=hits[0]["code"],
        credits=hits[0]["credits"],
        teaching_school_id=hits[0]["teaching_school_id"],
    )
    assert [t["email"] for t in added["teachers"]] == ["sadykov@demo.narxoz.kz"]
    assert added["teaching_school_id"] == str(ref["schools"]["digital"].id)
    assert not added["can_assign"]  # the Provost Office does not assign teachers

    # The Digital School's administrator assigns it, though the row is in another School's program.
    moved = await admin.patch(
        f"/course-list/courses/{added['id']}", json={"teachers": ["lee@demo.narxoz.kz"]}
    )
    assert moved.status_code == 200, moved.text
    taught = (
        await admin.get(
            "/course-list/teaching",
            params={"semester": FALL, "school_id": str(ref["schools"]["digital"].id)},
        )
    ).json()
    python = next(c for c in taught["courses"] if c["title"] == "Python Programming")
    assert {p["name"] for p in python["programs"]} == {"Computer Science", "Finance"}
    assert [t["email"] for t in python["teachers"]] == ["lee@demo.narxoz.kz"]
    assert python["can_assign"] and taught["assigned"] == 1
    # Nothing else of the Finance row is the Digital School's to change.
    assert (await admin.patch(f"/course-list/courses/{added['id']}", json={"credits": 6})).status_code == 403


async def _course_id(client, title):
    data = (await client.get("/course-list", params={"semester": FALL})).json()
    for s in data["schools"]:
        for p in s["programs"]:
            for c in p["courses"]:
                if c["title"] == title:
                    return c["id"]
    raise AssertionError(title)


async def test_a_department_load_file_sets_the_teachers_of_its_courses(ref, client_for):
    admin = client_for(ref["users"]["admin.digital"])
    cs = ref["programs"]["cs"].id
    await _add(admin, cs, "Databases", code="CSE 2201")
    await _add(admin, cs, "Networks", code="CSE 2301", teachers=["shalkar@demo.narxoz.kz"])
    body = {
        "semester": FALL,
        "school_id": str(ref["schools"]["digital"].id),
        "csv": "код;название;преподаватель;язык;ведущий\n"
        "CSE 2201;Databases;lee@demo.narxoz.kz;каз;да\n"
        "CSE 2201;Databases;sadykov@demo.narxoz.kz;рус;\n"
        "CSE 9999;Nowhere;lee@demo.narxoz.kz;ru;\n"
        ";Databases;not-an-address;ru;\n",
    }
    preview = await admin.post("/course-list/teaching-load", json=body)
    assert preview.status_code == 200, preview.text
    p = preview.json()
    assert (p["updated"], p["same"], p["errors"]) == (1, 0, 2)
    assert [r["error"] for r in p["rows"]] == [None, None, "not in the list", "teacher"]
    assert [(t["email"], t["lang"], t["lead"]) for t in p["courses"][0]["after"]] == [
        ("lee@demo.narxoz.kz", "kk", True),
        ("sadykov@demo.narxoz.kz", "ru", False),
    ]
    assert (
        await client_for(ref["users"]["head.cs"]).post("/course-list/teaching-load", json=body)
    ).status_code == 403

    assert (await admin.put("/course-list/teaching-load", json=body)).status_code == 200
    data = (await admin.get("/course-list", params={"semester": FALL})).json()
    dbs = _course(data, "School of Digital Technologies", "Computer Science", "Databases")
    nets = _course(data, "School of Digital Technologies", "Computer Science", "Networks")
    assert [t["email"] for t in dbs["teachers"]] == ["lee@demo.narxoz.kz", "sadykov@demo.narxoz.kz"]
    assert [t["email"] for t in nets["teachers"]] == ["shalkar@demo.narxoz.kz"]  # not in the file: kept

    platonus = await admin.post("/course-list/teaching-load/platonus", params={"semester": FALL})
    assert platonus.status_code == 403


async def test_a_teacher_named_in_the_list_submits_the_syllabus(ref, client_for):
    from app.auth.rbac import Principal
    from app.db import pg
    from app.models import Syllabus
    from app.services.approval import _actor_kind

    shalkar, lee = ref["users"]["shalkar"], ref["users"]["lee"]
    created = await create_syllabus(client_for(shalkar), ref["courses"]["ai"].id)

    async def kinds(user):
        async with pg.session_scope() as session:
            syllabus = await session.get(Syllabus, created["id"])
            return await _actor_kind(session, Principal.of(await session.merge(user)), syllabus)

    assert "lead" in await kinds(shalkar)  # nobody named in the list: the course's lead
    admin = client_for(ref["users"]["admin.digital"])
    await _add(admin, ref["programs"]["cs"].id, "Artificial Intelligence", teachers=["lee@demo.narxoz.kz"])
    assert "lead" in await kinds(lee)
    assert "lead" not in await kinds(shalkar)
