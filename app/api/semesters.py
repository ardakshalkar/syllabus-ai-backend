"""Semesters: everyone reads the list; the Provost Office and the system administrator keep it.

Opening a semester: the Provost Office (or an administrator) adds it, as a draft or open at once, and may copy the
previous semester's course lists (with teachers, each to be confirmed by its School) and the names of its Drive
folders into it.
A draft is seen only by those who keep semesters; a closed semester's course list can no longer be changed.
"""

import uuid
from datetime import UTC, datetime

import sqlalchemy as sa
from fastapi import APIRouter, HTTPException, Response, status

from app.auth.rbac import Principal, forbidden, syllabus_filter
from app.deps import CurrentUser, DbSession
from app.enums import AiStatus, Role
from app.models import CheckSession, Course, Program, RoleAssignment, School, Semester, Syllabus, UploadFolder
from app.schemas.semester import (
    CopyIn,
    CopyOut,
    ReadinessItem,
    ReadinessOut,
    SemesterIn,
    SemesterOut,
    SemesterPatch,
)
from app.services import course_list
from app.services.syllabus_counts import counted

router = APIRouter(tags=["semesters"])


def _ensure_keeps_semesters(principal: Principal) -> None:
    if not principal.has(Role.provost, Role.admin):
        raise forbidden("Only the Provost Office or a system administrator manages semesters")


async def _in_use(session: DbSession) -> dict[str, int]:
    """How many syllabi, Drive folders and checking sessions name each semester."""
    used = sa.union_all(
        sa.select(Syllabus.semester.label("name")),
        sa.select(UploadFolder.semester.label("name")),
        sa.select(CheckSession.semester.label("name")),
    ).subquery()
    rows = await session.execute(sa.select(used.c.name, sa.func.count()).group_by(used.c.name))
    return {name: n for name, n in rows.all()}


async def _check_progress(session: DbSession, principal: Principal) -> dict[str, tuple[int, int]]:
    """Per semester, of the syllabi this person sees: those the AI checks, and how many it has finished."""
    done = sa.func.count().filter(Syllabus.ai_status.in_([AiStatus.checked, AiStatus.needs_revision]))
    rows = await session.execute(
        sa.select(Syllabus.semester, sa.func.count(), done)
        .join(Course, Course.id == Syllabus.course_id)
        .join(Program, Program.id == Course.program_id)
        .where(counted(), syllabus_filter(principal))
        .group_by(Syllabus.semester)
    )
    return {name: (total, checked) for name, total, checked in rows.all()}


def _out(semester: Semester, used: dict[str, int], progress: dict[str, tuple[int, int]]) -> SemesterOut:
    out = SemesterOut.model_validate(semester)
    out.in_use = used.get(semester.name, 0)
    out.syllabi_total, out.syllabi_checked = progress.get(semester.name, (0, 0))
    return out


async def _make_current(session: DbSession, semester: Semester) -> None:
    await session.execute(sa.update(Semester).where(Semester.id != semester.id).values(is_current=False))
    semester.is_current = True


@router.get("/semesters", response_model=list[SemesterOut])
async def list_semesters(principal: CurrentUser, session: DbSession) -> list[SemesterOut]:
    """Latest first by start date; undated semesters after, the current one first among them. Drafts only for
    those who keep semesters."""
    query = sa.select(Semester).order_by(
        Semester.starts_on.desc().nulls_last(), Semester.is_current.desc(), Semester.name
    )
    if not principal.has(Role.provost, Role.admin):
        query = query.where(Semester.status != "draft")
    rows = (await session.scalars(query)).all()
    used = await _in_use(session)
    progress = await _check_progress(session, principal)
    return [_out(s, used, progress) for s in rows]


@router.post("/semesters", response_model=SemesterOut, status_code=status.HTTP_201_CREATED)
async def create_semester(body: SemesterIn, principal: CurrentUser, session: DbSession) -> SemesterOut:
    _ensure_keeps_semesters(principal)
    if await session.scalar(sa.select(Semester.id).where(sa.func.lower(Semester.name) == body.name.lower())):
        raise HTTPException(status.HTTP_409_CONFLICT, f"The semester {body.name} already exists")
    semester = Semester(
        name=body.name,
        starts_on=body.starts_on,
        ends_on=body.ends_on,
        status=body.status,
        opened_at=datetime.now(UTC) if body.status == "open" else None,
    )
    session.add(semester)
    await session.flush()
    if body.is_current:
        await _make_current(session, semester)
    await session.commit()
    return _out(semester, await _in_use(session), await _check_progress(session, principal))


@router.patch("/semesters/{semester_id}", response_model=SemesterOut)
async def update_semester(
    semester_id: uuid.UUID, body: SemesterPatch, principal: CurrentUser, session: DbSession
) -> SemesterOut:
    _ensure_keeps_semesters(principal)
    semester = await session.get(Semester, semester_id)
    if semester is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Semester not found")
    fields = body.model_fields_set
    if "starts_on" in fields:
        semester.starts_on = body.starts_on
    if "ends_on" in fields:
        semester.ends_on = body.ends_on
    if semester.starts_on and semester.ends_on and semester.ends_on < semester.starts_on:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, "The semester must end after it starts")
    if body.status and body.status != semester.status:
        if body.status == "draft" and semester.status != "draft":
            raise HTTPException(
                status.HTTP_422_UNPROCESSABLE_ENTITY, "An opened semester cannot go back to draft"
            )
        if body.status == "open" and semester.opened_at is None:
            semester.opened_at = datetime.now(UTC)
        semester.status = body.status
    if body.is_current and semester.status == "draft":
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_ENTITY, "A draft semester cannot be the current one; open it first"
        )
    if body.is_current:
        await _make_current(session, semester)
    elif body.is_current is False and semester.is_current:
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_ENTITY,
            "A semester stops being current only when another one is made current",
        )
    await session.commit()
    return _out(semester, await _in_use(session), await _check_progress(session, principal))


@router.delete("/semesters/{semester_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_semester(semester_id: uuid.UUID, principal: CurrentUser, session: DbSession) -> Response:
    """Only a semester nothing names yet, such as one added by mistake, and never the current one."""
    _ensure_keeps_semesters(principal)
    semester = await session.get(Semester, semester_id)
    if semester is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Semester not found")
    if semester.is_current:
        raise HTTPException(status.HTTP_409_CONFLICT, "The current semester cannot be deleted")
    if (await _in_use(session)).get(semester.name):
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            f"{semester.name} already has syllabi, folders or sessions, so it cannot be deleted",
        )
    await session.delete(semester)
    await session.commit()
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.post("/semesters/{semester_id}/copy", response_model=CopyOut)
async def copy_into_semester(
    semester_id: uuid.UUID, body: CopyIn, principal: CurrentUser, session: DbSession
) -> CopyOut:
    """Copy an earlier semester's course lists (with teachers, unconfirmed). Drive folders are not copied: each
    semester a School adds its new folder.
    What this semester already has is kept, so running it twice adds nothing the second time."""
    _ensure_keeps_semesters(principal)
    semester = await session.get(Semester, semester_id)
    if semester is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Semester not found")
    if semester.status == "closed":
        raise HTTPException(status.HTTP_409_CONFLICT, f"{semester.name} is closed")
    source = await session.scalar(sa.select(Semester.name).where(Semester.name == body.from_semester))
    if source is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, f"No semester named {body.from_semester}")
    if source == semester.name:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, "Copy from another semester")
    courses = await course_list.copy_forward(session, source, semester.name, user_id=principal.id)
    await session.commit()
    return CopyOut(courses=courses)


@router.get("/semesters/readiness", response_model=ReadinessOut)
async def readiness(principal: CurrentUser, session: DbSession) -> ReadinessOut:
    """Before opening a semester: Schools with nobody to administer them and programs without a Head. Only warnings.
    A School's placeholder program (no code) is not counted."""
    _ensure_keeps_semesters(principal)
    schools = {s.id: s for s in await session.scalars(sa.select(School).order_by(School.name))}
    admins = set(
        await session.scalars(
            sa.select(RoleAssignment.school_id).where(
                RoleAssignment.role == Role.school_admin, RoleAssignment.school_id.is_not(None)
            )
        )
    )
    heads = set(
        await session.scalars(
            sa.select(RoleAssignment.program_id).where(
                RoleAssignment.role == Role.program_head, RoleAssignment.program_id.is_not(None)
            )
        )
    )
    out = ReadinessOut()
    for school in schools.values():
        if school.id not in admins:
            out.items.append(
                ReadinessItem(kind="school_without_admin", school_id=school.id, school_name=school.name)
            )
    for program in await session.scalars(
        sa.select(Program).where(Program.code.is_not(None)).order_by(Program.code)
    ):
        if program.id not in heads and program.school_id in schools:
            out.items.append(
                ReadinessItem(
                    kind="program_without_head",
                    school_id=program.school_id,
                    school_name=schools[program.school_id].name,
                    program_id=program.id,
                    program_name=f"{program.code} {program.name}",
                )
            )
    return out
