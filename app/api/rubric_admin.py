"""The rubric editor (/admin/rubric, app/services/rubric_editor.py). Only the `admin` role: the rubric is the
same for every School, so a version activated here is what every new check in the university is judged against."""

import uuid
from typing import Annotated

from fastapi import APIRouter, Response, status

from app.auth.rbac import Principal
from app.deps import DbSession, require_role
from app.enums import Role
from app.schemas.rubric_admin import CriterionPatch, DraftIn, RubricAdminOut, RubricEditIn, RubricVersionOut
from app.services import rubric_editor

router = APIRouter(prefix="/admin/rubric", tags=["admin"])
Admin = Annotated[Principal, require_role(Role.admin)]


@router.get("/versions", response_model=list[RubricVersionOut])
async def list_versions(_: Admin, session: DbSession):
    return await rubric_editor.versions(session)


@router.get("/versions/{rubric_id}", response_model=RubricAdminOut)
async def get_version(rubric_id: uuid.UUID, _: Admin, session: DbSession):
    return await rubric_editor.detail(session, await rubric_editor.get(session, rubric_id))


@router.post("/drafts", response_model=RubricAdminOut, status_code=status.HTTP_201_CREATED)
async def create_draft(body: DraftIn, _: Admin, session: DbSession):
    draft = await rubric_editor.create_draft(session, body.code, body.from_id)
    out = await rubric_editor.detail(session, draft)
    await session.commit()
    return out


@router.put("/versions/{rubric_id}", response_model=RubricAdminOut)
async def save_draft(rubric_id: uuid.UUID, body: RubricEditIn, _: Admin, session: DbSession):
    saved = await rubric_editor.save_draft(session, await rubric_editor.get(session, rubric_id), body)
    out = await rubric_editor.detail(session, saved)
    await session.commit()
    return out


@router.delete("/versions/{rubric_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_draft(rubric_id: uuid.UUID, _: Admin, session: DbSession):
    await rubric_editor.delete_draft(session, await rubric_editor.get(session, rubric_id))
    await session.commit()
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.post("/versions/{rubric_id}/activate", response_model=RubricAdminOut)
async def activate(rubric_id: uuid.UUID, _: Admin, session: DbSession):
    active = await rubric_editor.activate(session, await rubric_editor.get(session, rubric_id))
    out = await rubric_editor.detail(session, active)
    await session.commit()
    return out


@router.patch("/criteria/{criterion_id}", response_model=RubricAdminOut)
async def patch_criterion(criterion_id: uuid.UUID, body: CriterionPatch, _: Admin, session: DbSession):
    rubric = await rubric_editor.patch_criterion(session, criterion_id, body)
    out = await rubric_editor.detail(session, rubric)
    await session.commit()
    return out
