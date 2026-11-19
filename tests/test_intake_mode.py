"""A School takes syllabi one way at a time: collected from Drive, or uploaded by its professors, who then add
their own courses. The other way is refused (409)."""

from seed.samples import sample_syllabus
from tests.conftest import create_syllabus, upload


async def _set_mode(ref, client_for, school: str, mode: str, who: str = "admin.digital"):
    admin = client_for(ref["users"][who])
    return await admin.put(f"/schools/{ref['schools'][school].id}/intake-mode", json={"intake_mode": mode})


async def test_the_demo_school_takes_uploads_and_is_listed_so(ref, client_for):
    schools = (await client_for(ref["users"]["shalkar"]).get("/schools")).json()
    assert {s["intake_mode"] for s in schools} == {"upload"}


async def test_a_school_that_collects_from_drive_refuses_uploads(ref, client_for):
    assert (await _set_mode(ref, client_for, "digital", "drive")).status_code == 200
    lead = client_for(ref["users"]["shalkar"])
    body = {"course_id": str(ref["courses"]["ai"].id), "semester": "Fall 2026"}
    refused = await lead.post("/syllabi", json=body)
    assert refused.status_code == 409 and "Google Drive" in refused.text
    precheck = await lead.post(
        "/precheck",
        data={"course_id": str(ref["courses"]["ai"].id)},
        files={
            "file": (
                "s.docx",
                sample_syllabus("Artificial Intelligence", with_issues=False),
                "application/octet-stream",
            )
        },
    )
    assert precheck.status_code == 409


async def test_a_school_whose_professors_upload_refuses_drive_folders(ref, client_for):
    admin = client_for(ref["users"]["admin.digital"])
    school = ref["schools"]["digital"]
    new = await admin.post(
        f"/schools/{school.id}/folders",
        json={"path": "Extra", "semester": "Fall 2026", "drive_folder_id": "x"},
    )
    assert new.status_code == 409 and "upload their own" in new.text
    read = await admin.post(f"/folders/{ref['folders']['digital'].id}/read")
    assert read.status_code == 409


async def test_only_the_schools_managers_switch_the_mode(ref, client_for):
    assert (await _set_mode(ref, client_for, "digital", "drive", "shalkar")).status_code == 403
    assert (await _set_mode(ref, client_for, "digital", "drive", "head.cs")).status_code == 403
    assert (await _set_mode(ref, client_for, "digital", "drive", "provost")).status_code == 200
    assert (await _set_mode(ref, client_for, "digital", "upload")).status_code == 200


async def test_syllabi_already_collected_stay_when_the_mode_changes(ref, client_for):
    lead = client_for(ref["users"]["shalkar"])
    syllabus = await create_syllabus(lead, ref["courses"]["ai"].id)
    await _set_mode(ref, client_for, "digital", "drive")
    assert (await lead.get(f"/syllabi/{syllabus['id']}")).status_code == 200


async def test_a_professor_adds_their_course_and_uploads_for_it(ref, client_for):
    me = ref["users"]["shalkar"]
    lead = client_for(me)
    school = ref["schools"]["digital"]
    body = {"school_id": str(school.id), "name": "Quantum Computing", "credits": 5}
    made = await lead.post("/my-courses", json=body)
    assert made.status_code == 201, made.text
    course = made.json()
    assert course["lead_id"] == str(me.id) and course["slug"].startswith("digital-quantum-computing-")

    again = await lead.post("/my-courses", json={**body, "name": "  quantum   computing "})
    assert again.status_code == 200 and again.json()["id"] == course["id"]

    syllabus = await create_syllabus(lead, course["id"])
    await upload(lead, syllabus["id"], sample_syllabus("Quantum Computing", with_issues=False))
    assert course["id"] in (await lead.get("/me")).json()["led_course_ids"]


async def test_a_professor_may_pick_one_of_the_schools_programs(ref, client_for):
    lead = client_for(ref["users"]["shalkar"])
    programs = (await lead.get("/programs")).json()
    school = ref["schools"]["digital"]
    mine = next(p for p in programs if p["school_id"] == str(school.id))
    other = next(p for p in programs if p["school_id"] != str(school.id))
    body = {"school_id": str(school.id), "name": "Topology", "credits": 3}
    ok = await lead.post("/my-courses", json={**body, "program_id": mine["id"]})
    assert ok.status_code == 201 and ok.json()["program_id"] == mine["id"]
    assert (await lead.post("/my-courses", json={**body, "program_id": other["id"]})).status_code == 404


async def test_adding_a_course_follows_the_role_and_the_schools_mode(ref, client_for):
    school = ref["schools"]["digital"]
    body = {"school_id": str(school.id), "name": "Topology", "credits": 3}
    assert (await client_for(ref["users"]["admin.digital"]).post("/my-courses", json=body)).status_code == 403
    await _set_mode(ref, client_for, "digital", "drive")
    refused = await client_for(ref["users"]["shalkar"]).post("/my-courses", json=body)
    assert refused.status_code == 409 and "Google Drive" in refused.text


async def _author_of(ref, who: str, match: str | None):
    """Make `who` the person a Drive syllabus's lecturer row was matched to, as services/syllabus_authors does."""
    import sqlalchemy as sa

    from app.db import pg
    from app.models import Syllabus

    async with pg.session_scope() as session:
        await session.execute(
            sa.update(Syllabus).values(professor_id=ref["users"][who].id, author_match=match)
        )


async def test_the_matched_author_reaches_the_review_and_may_recheck(ref, client_for):
    lead = client_for(ref["users"]["shalkar"])
    syllabus = await create_syllabus(lead, ref["courses"]["ai"].id)
    uploaded = await upload(
        lead, syllabus["id"], sample_syllabus("Artificial Intelligence", with_issues=True)
    )
    author = client_for(ref["users"]["karimova"])
    assert (await author.get(f"/syllabi/{syllabus['id']}")).status_code == 404  # not theirs yet

    await _author_of(ref, "karimova", "email")
    seen = await author.get(f"/syllabi/{syllabus['id']}")
    assert seen.status_code == 200 and seen.json()["can_check"] and not seen.json()["is_course_lead"]
    assert ref["courses"]["ai"].id.hex in {
        c.replace("-", "") for c in (await author.get("/me")).json()["taught_course_ids"]
    }
    again = await author.post(f"/versions/{uploaded['version']['id']}/runs")
    assert again.status_code == 201, again.text


async def test_a_match_by_name_alone_gives_no_access_until_confirmed(ref, client_for):
    lead = client_for(ref["users"]["shalkar"])
    syllabus = await create_syllabus(lead, ref["courses"]["ai"].id)
    await _author_of(ref, "karimova", "name")
    author = client_for(ref["users"]["karimova"])
    assert (await author.get(f"/syllabi/{syllabus['id']}")).status_code == 404
    await _author_of(ref, "karimova", "manual")  # an administrator confirmed it
    assert (await author.get(f"/syllabi/{syllabus['id']}")).status_code == 200


async def test_a_school_administrator_leaves_a_syllabus_out_and_puts_it_back(ref, client_for):
    lead = client_for(ref["users"]["shalkar"])
    admin = client_for(ref["users"]["admin.digital"])
    syllabus = await create_syllabus(lead, ref["courses"]["ai"].id)
    uploaded = await upload(
        lead, syllabus["id"], sample_syllabus("Artificial Intelligence", with_issues=False)
    )
    url = f"/syllabi/{syllabus['id']}/exclusion"

    assert (await lead.put(url, json={"excluded": True})).status_code == 403  # only the School's managers
    left = await admin.put(url, json={"excluded": True, "reason": "Not for this semester"})
    assert left.status_code == 200 and left.json()["excluded"] and left.json()["exclusion_reason"]

    ids = lambda page: {s["id"] for s in page.json()["items"]}  # noqa: E731
    assert syllabus["id"] not in ids(await admin.get("/syllabi", params={"semester": syllabus["semester"]}))
    both = await admin.get("/syllabi", params={"semester": syllabus["semester"], "include_excluded": True})
    assert syllabus["id"] in ids(both)

    assert (await lead.post(f"/versions/{uploaded['version']['id']}/runs")).status_code == 409
    again = await lead.post(f"/syllabi/{syllabus['id']}/versions", files={"file": ("s.docx", b"x", "a/b")})
    assert again.status_code == 409

    back = await admin.put(url, json={"excluded": False})
    assert back.status_code == 200 and not back.json()["excluded"]
    assert syllabus["id"] in ids(await admin.get("/syllabi", params={"semester": syllabus["semester"]}))
