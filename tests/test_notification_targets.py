"""A notification outlives what it is about: a syllabus or a check can be deleted after its notice. The bell says so,
and a check whose folder or file is gone does not break the list of the other checks."""

import uuid

import sqlalchemy as sa

from app.db import pg
from app.enums import CheckKind, SessionScope, SessionStatus
from app.models import CheckSession, Notification, Syllabus, UploadFolder
from tests.conftest import create_syllabus


async def _check(ref, scope: SessionScope, scope_ref: uuid.UUID | None) -> str:
    async with pg.session_scope() as session:
        cs = CheckSession(
            name=f"{scope} check",
            scope_type=scope,
            scope_ref=scope_ref,
            semester="Fall 2026",
            checks=list(CheckKind),
            status=SessionStatus.completed,
            created_by=ref["users"]["provost"].id,
        )
        session.add(cs)
        await session.flush()
        return str(cs.id)


async def _notice(user, payload: dict) -> None:
    async with pg.session_scope() as session:
        session.add(Notification(user_id=user.id, kind="test", title="Notice", payload=payload))


async def _bell(client) -> dict:
    [notice] = (await client.get("/notifications")).json()
    return notice


async def test_check_of_a_deleted_folder_or_file(ref, client_for):
    school_id = ref["schools"]["digital"].id
    async with pg.session_scope() as session:
        folder = UploadFolder(school_id=school_id, path="Going", semester="Fall 2026")
        session.add(folder)
        await session.flush()
        folder_id = folder.id
    kept = await _check(ref, SessionScope.school, school_id)
    of_folder = await _check(ref, SessionScope.folder, folder_id)
    of_file = await _check(ref, SessionScope.file, uuid.uuid4())
    admin, head = client_for(ref["users"]["admin.digital"]), client_for(ref["users"]["head.cs"])
    await _notice(ref["users"]["admin.digital"], {"session_id": of_folder})
    assert (await _bell(admin))["available"] is True

    async with pg.session_scope() as session:
        await session.execute(sa.delete(UploadFolder).where(UploadFolder.id == folder_id))

    for client in (admin, head):
        listed = await client.get("/sessions")
        assert listed.status_code == 200, listed.text
        assert [s["id"] for s in listed.json()] == [kept]
        for gone in (of_folder, of_file):
            answer = await client.get(f"/sessions/{gone}")
            assert (answer.status_code, answer.json()["detail"]) == (404, "Session not found")
    assert (await _bell(admin))["available"] is False
    # The Provost Office reads every check, also one whose folder is gone.
    provost = client_for(ref["users"]["provost"])
    assert (await provost.get(f"/sessions/{of_folder}")).status_code == 200


async def test_deleted_check(ref, client_for):
    admin = client_for(ref["users"]["admin.digital"])
    await _notice(ref["users"]["admin.digital"], {"session_id": str(uuid.uuid4())})
    assert (await _bell(admin))["available"] is False


async def test_university_check_leads_a_school_to_its_semester(ref, client_for):
    check = await _check(ref, SessionScope.university, None)
    for user in ("admin.digital", "provost"):
        await _notice(ref["users"][user], {"session_id": check})
    notice = await _bell(client_for(ref["users"]["admin.digital"]))
    assert notice["available"] is True and notice["payload"] == {"semester": "Fall 2026"}
    notice = await _bell(client_for(ref["users"]["provost"]))
    assert notice["available"] is True and notice["payload"] == {"session_id": check}


async def test_deleted_syllabus(ref, client_for):
    lead = client_for(ref["users"]["shalkar"])
    syllabus = await create_syllabus(lead, ref["courses"]["ai"].id)
    await _notice(ref["users"]["shalkar"], {"syllabus_id": syllabus["id"]})
    assert (await _bell(lead))["available"] is True
    async with pg.session_scope() as session:
        await session.execute(sa.delete(Syllabus).where(Syllabus.id == uuid.UUID(syllabus["id"])))
    assert (await _bell(lead))["available"] is False
