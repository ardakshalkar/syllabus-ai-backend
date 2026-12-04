"""Opening a semester: draft / open / closed, copying the previous semester's course lists and folders, and the
optional teachers of a course of the list (who then see it in GET /course-list/mine)."""

from app.services.course_list import emails

FALL = "Fall 2026"


def test_teacher_addresses_are_read_from_a_cell_or_a_list():
    assert emails("A.Prof@narxoz.kz, b@narxoz.kz; a.prof@narxoz.kz") == (
        ["a.prof@narxoz.kz", "b@narxoz.kz"],
        [],
    )
    assert emails(["<c@narxoz.kz>", "d@narxoz.kz e@narxoz.kz"]) == (
        ["c@narxoz.kz", "d@narxoz.kz", "e@narxoz.kz"],
        [],
    )
    assert emails("кто-то x@y") == ([], ["кто-то", "x@y"])
    assert emails("") == ([], []) and emails(None) == ([], [])


async def _cs(client, ref):
    data = (await client.get("/course-list", params={"semester": FALL})).json()
    school = next(s for s in data["schools"] if s["school_name"] == ref["schools"]["digital"].name)
    return next(p for p in school["programs"] if p["name"] == "Computer Science")


async def test_a_draft_is_prepared_copied_into_then_opened(ref, client_for):
    provost = client_for(ref["users"]["provost"])
    admin = client_for(ref["users"]["admin.digital"])
    shalkar = client_for(ref["users"]["shalkar"])
    cs = await _cs(admin, ref)
    # The reference data has no semester rows; the semester copied from has to exist.
    assert (await provost.post("/semesters", json={"name": FALL})).status_code == 201

    added = await admin.post(
        "/course-list/courses",
        json={
            "semester": FALL,
            "program_id": cs["program_id"],
            "code": "AI 2101",
            "title": "Artificial Intelligence",
            "teachers": ["Shalkar@demo.narxoz.kz", "nobody.yet@narxoz.kz"],
        },
    )
    assert added.status_code == 201, added.text
    teachers = added.json()["teachers"]
    assert [t["email"] for t in teachers] == ["shalkar@demo.narxoz.kz", "nobody.yet@narxoz.kz"]
    assert teachers[0]["name"] and teachers[1]["name"] is None  # no account yet
    bad = await admin.post(
        "/course-list/courses",
        json={"semester": FALL, "program_id": cs["program_id"], "title": "X", "teachers": ["not an address"]},
    )
    assert bad.status_code == 422

    draft = await provost.post("/semesters", json={"name": "Spring 2027", "status": "draft"})
    assert draft.status_code == 201 and draft.json()["status"] == "draft"
    sid = draft.json()["id"]
    assert "Spring 2027" not in [s["name"] for s in (await admin.get("/semesters")).json()]
    refused = await provost.patch(f"/semesters/{sid}", json={"is_current": True})
    assert refused.status_code == 422  # a draft cannot be current
    assert (await admin.post(f"/semesters/{sid}/copy", json={"from_semester": FALL})).status_code == 403

    copied = await provost.post(f"/semesters/{sid}/copy", json={"from_semester": FALL})
    assert copied.status_code == 200 and copied.json() == {"courses": 1}
    again = await provost.post(f"/semesters/{sid}/copy", json={"from_semester": FALL})
    assert again.json() == {"courses": 0}
    # Drive folders are never carried over: the School adds this semester's folder itself.
    folders = await provost.get("/collection", params={"semester": "Spring 2027"})
    assert all(not row["folders"] for row in folders.json())

    mine = await shalkar.get("/course-list/mine", params={"semester": "Spring 2027"})
    assert mine.status_code == 200 and mine.json() == []  # not confirmed yet
    confirmed = await admin.post(
        "/course-list/confirm", json={"semester": "Spring 2027", "program_id": cs["program_id"]}
    )
    assert confirmed.json() == {"confirmed": 1}
    mine = (await shalkar.get("/course-list/mine", params={"semester": "Spring 2027"})).json()
    assert [(c["title"], c["leads"]) for c in mine] == [("Artificial Intelligence", True)]

    opened = await provost.patch(f"/semesters/{sid}", json={"status": "open", "is_current": True})
    assert opened.status_code == 200 and opened.json()["opened_at"]
    back = await provost.patch(f"/semesters/{sid}", json={"status": "draft"})
    assert back.status_code == 422

    assert (await provost.patch(f"/semesters/{sid}", json={"status": "closed"})).status_code == 200
    late = await admin.post(
        "/course-list/courses",
        json={"semester": "Spring 2027", "program_id": cs["program_id"], "title": "Late"},
    )
    assert late.status_code == 409


async def test_readiness_lists_schools_and_programs_nobody_answers_for(ref, client_for):
    provost = client_for(ref["users"]["provost"])
    assert (await client_for(ref["users"]["kok"]).get("/semesters/readiness")).status_code == 403
    items = (await provost.get("/semesters/readiness")).json()["items"]
    assert all(i["kind"] in ("school_without_admin", "program_without_head") for i in items)
    assert ref["schools"]["digital"].name not in [
        i["school_name"] for i in items if i["kind"] == "school_without_admin"
    ]
