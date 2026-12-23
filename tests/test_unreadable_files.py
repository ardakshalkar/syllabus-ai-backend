"""A file the AI could not read waits for its School to replace it, not for another check."""

import sqlalchemy as sa

from app.db import pg
from app.enums import AiStatus
from app.models import Syllabus
from seed.samples import sample_syllabus
from tests.conftest import create_syllabus, upload


async def test_unreadable_file_is_not_offered_as_unchecked(ref, client_for):
    ai = await create_syllabus(client_for(ref["users"]["shalkar"]), ref["courses"]["ai"].id)
    ml = await create_syllabus(client_for(ref["users"]["lee"]), ref["courses"]["ml"].id)
    for syllabus, course in ((ai, "ai"), (ml, "ml")):
        client = client_for(ref["users"]["shalkar" if course == "ai" else "lee"])
        await upload(client, syllabus["id"], sample_syllabus(course, with_issues=True))

    async def state(syllabus: dict, status: AiStatus) -> None:
        async with pg.session_scope() as session:
            await session.execute(
                sa.update(Syllabus).where(Syllabus.id == syllabus["id"]).values(ai_status=status)
            )

    await state(ai, AiStatus.not_checked)
    await state(ml, AiStatus.cannot_check)
    provost = client_for(ref["users"]["provost"])
    school_id = str(ref["folders"]["digital"].school_id)

    async def row() -> dict:
        rows = (await provost.get("/collection", params={"semester": "Fall 2026"})).json()
        return next(r for r in rows if r["school_id"] == school_id)

    async def taken(**flags) -> int:
        body = {"name": "x", "scope_type": "school", "scope_ref": school_id, "semester": "Fall 2026", **flags}
        res = await provost.post("/sessions", json=body)
        assert res.status_code == 201, res.text
        return res.json()["progress"]["total"]

    before = await row()
    assert (before["remaining"], before["cannot_check"]) == (1, 1)
    assert await taken(only_unchecked=True) == 1  # the number offered is the number taken

    await state(ml, AiStatus.cannot_check)
    assert await taken() == 2  # a check of everything still tries it

    # The School replaced the file: it is waiting for the AI again.
    await upload(client_for(ref["users"]["lee"]), ml["id"], sample_syllabus("ml", with_issues=False))
    await state(ml, AiStatus.not_checked)
    assert (await row())["remaining"] == 1
