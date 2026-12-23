"""Who is told when a School's semester changes hands: the Provost Office when the School's folders are ready, the
School when a check of its syllabi is finished. Both in the app only."""

import asyncio

import sqlalchemy as sa

from app.db import pg
from app.enums import AiStatus, FolderStatus
from app.models import Notification, Syllabus, UploadFolder
from seed.samples import sample_syllabus
from tests.conftest import create_syllabus, upload


async def _notices(kind: str) -> list[Notification]:
    async with pg.session_scope() as session:
        return list(await session.scalars(sa.select(Notification).where(Notification.kind == kind)))


async def _two_folders(ref, client_for, *, syllabi: bool = True) -> list[str]:
    """The Digital School's only two folders of the semester, linked and being filled; one holds a syllabus."""
    school_id = ref["folders"]["digital"].school_id
    if syllabi:
        await create_syllabus(client_for(ref["users"]["shalkar"]), ref["courses"]["ai"].id)
    async with pg.session_scope() as session:
        await session.execute(
            sa.update(UploadFolder)
            .where(UploadFolder.school_id == school_id)
            .values(semester="Spring 1999", status=FolderStatus.filling)
        )
        folders = [
            UploadFolder(
                school_id=school_id,
                path=f"Ready {n}",
                semester="Fall 2026",
                drive_folder_id=f"ready-folder-{n}",
                status=FolderStatus.filling,
            )
            for n in (1, 2)
        ]
        session.add_all(folders)
        await session.flush()
        await session.execute(
            sa.update(Syllabus)
            .where(Syllabus.course_id == ref["courses"]["ai"].id)
            .values(folder_id=folders[0].id, ai_status=AiStatus.not_checked)
        )
        return [str(f.id) for f in folders]


async def test_provost_is_told_once_when_the_whole_school_is_ready(ref, client_for):
    first, second = await _two_folders(ref, client_for)
    admin = client_for(ref["users"]["admin.digital"])
    ready = {"status": "Ready for review"}

    assert (await admin.patch(f"/folders/{first}", json=ready)).status_code == 200
    assert await _notices("school_ready") == []  # the other folder is still being filled

    assert (await admin.patch(f"/folders/{second}", json=ready)).status_code == 200
    [notice] = await _notices("school_ready")
    assert notice.user_id == ref["users"]["provost"].id
    assert notice.title.endswith("is ready for review: 1 syllabi")
    assert notice.payload["semester"] == "Fall 2026"
    assert notice.email_status is None

    # Said again, nothing changed: nobody is told again.
    assert (await admin.patch(f"/folders/{second}", json=ready)).status_code == 200
    assert len(await _notices("school_ready")) == 1


async def test_folders_marked_side_by_side_give_one_notice(ref, client_for):
    ids = await _two_folders(ref, client_for)
    admin = client_for(ref["users"]["admin.digital"])
    answers = await asyncio.gather(
        *(admin.patch(f"/folders/{i}", json={"status": "Ready for review"}) for i in ids)
    )
    assert [a.status_code for a in answers] == [200, 200]
    assert len(await _notices("school_ready")) == 1


async def test_nobody_is_told_of_empty_folders_or_by_themselves(ref, client_for):
    ids = await _two_folders(ref, client_for, syllabi=False)
    admin = client_for(ref["users"]["admin.digital"])
    for i in ids:
        await admin.patch(f"/folders/{i}", json={"status": "Ready for review"})
    assert await _notices("school_ready") == []


async def test_provost_marking_for_the_school_is_not_told(ref, client_for):
    provost = client_for(ref["users"]["provost"])
    for i in await _two_folders(ref, client_for):
        await provost.patch(f"/folders/{i}", json={"status": "Ready for review"})
    assert await _notices("school_ready") == []


async def test_school_is_told_in_the_app_when_its_check_is_done(ref, client_for):
    professor = client_for(ref["users"]["shalkar"])
    syllabus = await create_syllabus(professor, ref["courses"]["ai"].id)
    await upload(professor, syllabus["id"], sample_syllabus("ai", with_issues=True))
    provost = client_for(ref["users"]["provost"])
    created = await provost.post(
        "/sessions",
        json={
            "name": "Digital",
            "scope_type": "school",
            "scope_ref": str(ref["folders"]["digital"].school_id),
            "semester": "Fall 2026",
        },
    )
    assert created.status_code == 201, created.text
    by_user = {n.user_id: n for n in await _notices("session_completed")}
    assert by_user[ref["users"]["provost"].id].email_status is not None
    assert by_user[ref["users"]["admin.digital"].id].email_status is None
    assert len(by_user) == 2  # no other School
