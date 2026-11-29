"""The course list of a semester (services/course_list.py): read it, change it, load it from a file or a study plan,
and link syllabi to its courses.

Reading: whoever can see the School's collection (the Provost Office, KOK, administrators, the School's administrator,
a Head of Program for the Schools of their programs). Changing: the School's administrator, the Head of the program,
the Provost Office, KOK and administrators. Every change is logged as a catalog event (entity `semester-course`).
"""

import uuid
from typing import Annotated

from fastapi import APIRouter, Header, HTTPException, Query, Response, status

from app.deps import CurrentUser, DbSession
from app.models import School
from app.schemas import course_list as s
from app.services import course_list as svc
from app.services.catalog_edit import channel_of

router = APIRouter(tags=["course list"])
XClient = Annotated[str | None, Header()]


def _source(channel: str) -> str:
    return channel if channel in ("web", "mcp") else "api"


@router.get("/course-list", response_model=s.CourseListOut)
async def get_course_list(
    principal: CurrentUser,
    session: DbSession,
    semester: str = Query(min_length=1, max_length=40),
    school_id: uuid.UUID | None = None,
):
    """By School and program: the courses of the semester's list, which have a syllabus, and the syllabi in no list.
    A program with no list yet stands for the syllabi found (`loaded` false)."""
    return await svc.build(session, principal, semester, school_id)


@router.post("/course-list/courses", response_model=s.ListCourse, status_code=status.HTTP_201_CREATED)
async def add_course(body: s.CourseIn, principal: CurrentUser, session: DbSession, x_client: XClient = None):
    """Add a course to a program's list; a course with the same code (or title, when it has no code) is updated."""
    program = await svc.program_for_edit(session, principal, body.program_id)
    channel = channel_of(x_client)
    row, _ = await svc.upsert(
        session,
        program,
        body.semester,
        code=body.code,
        title=body.title,
        names=body.names,
        credits=body.credits,
        retake=body.retake,
        source=_source(channel),
        user_id=principal.id,
        channel=channel,
    )
    await session.commit()
    return s.ListCourse.model_validate({**row.__dict__, "names": row.names or {}})


@router.post("/course-list/courses/bulk", response_model=dict)
async def add_courses(body: s.RowsIn, principal: CurrentUser, session: DbSession, x_client: XClient = None):
    """Add several courses at once, e.g. the ones picked from a study plan's draft. Nothing is removed."""
    channel = channel_of(x_client)
    counts = {"add": 0, "update": 0, "same": 0}
    programs = {}
    for r in body.rows:
        if r.program_id not in programs:
            programs[r.program_id] = await svc.program_for_edit(session, principal, r.program_id)
        _, action = await svc.upsert(
            session,
            programs[r.program_id],
            body.semester,
            code=r.code,
            title=r.title,
            names=r.names,
            credits=r.credits,
            retake=r.retake,
            source=body.source if body.source == "plan" else _source(channel),
            user_id=principal.id,
            channel=channel,
        )
        counts[action] += 1
    await session.commit()
    return {"added": counts["add"], "updated": counts["update"], "same": counts["same"]}


@router.patch("/course-list/courses/{course_id}", response_model=s.ListCourse)
async def update_course(
    course_id: uuid.UUID,
    body: s.CoursePatch,
    principal: CurrentUser,
    session: DbSession,
    x_client: XClient = None,
):
    """Change a course of the list: its code, title, credits, or the retake mark."""
    row, program = await svc.course_for_edit(session, principal, course_id)
    await svc.patch(session, row, program, body, user_id=principal.id, channel=channel_of(x_client))
    await session.commit()
    await session.refresh(row)
    return s.ListCourse.model_validate({**row.__dict__, "names": row.names or {}})


@router.delete("/course-list/courses/{course_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_course(
    course_id: uuid.UUID, principal: CurrentUser, session: DbSession, x_client: XClient = None
):
    """Remove a course from the list. Its syllabi stay; they show as not in the list."""
    row, program = await svc.course_for_edit(session, principal, course_id)
    await svc.remove(session, row, program, user_id=principal.id, channel=channel_of(x_client))
    await session.commit()
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.put("/course-list/courses/{course_id}/syllabi", status_code=status.HTTP_204_NO_CONTENT)
async def link_syllabus(
    course_id: uuid.UUID, body: s.LinkIn, principal: CurrentUser, session: DbSession, x_client: XClient = None
):
    """Say that a syllabus is this course (`linked` true), or that it is not, whatever its name says."""
    row, program = await svc.course_for_edit(session, principal, course_id)
    await svc.link(
        session,
        row,
        program,
        body.syllabus_id,
        body.linked,
        user_id=principal.id,
        channel=channel_of(x_client),
    )
    await session.commit()
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.delete(
    "/course-list/courses/{course_id}/syllabi/{syllabus_id}", status_code=status.HTTP_204_NO_CONTENT
)
async def forget_link(
    course_id: uuid.UUID,
    syllabus_id: uuid.UUID,
    principal: CurrentUser,
    session: DbSession,
    x_client: XClient = None,
):
    """Forget what a person said about this syllabus and course: the code and title decide again."""
    row, program = await svc.course_for_edit(session, principal, course_id)
    await svc.link(
        session, row, program, syllabus_id, None, user_id=principal.id, channel=channel_of(x_client)
    )
    await session.commit()
    return Response(status_code=status.HTTP_204_NO_CONTENT)


async def _school(session, school_id: uuid.UUID) -> None:
    if await session.get(School, school_id) is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "School not found")


@router.post("/course-list/csv", response_model=s.FilePreview)
async def preview_file(body: s.FileIn, principal: CurrentUser, session: DbSession):
    """What loading the file would add, change and remove. Nothing is changed."""
    await _school(session, body.school_id)
    preview, _ = await svc.file_preview(session, principal, body.school_id, body.semester, body.csv)
    return preview


@router.put("/course-list/csv", response_model=s.FilePreview)
async def apply_file(body: s.FileIn, principal: CurrentUser, session: DbSession, x_client: XClient = None):
    """Load the file: for every program in it, the file becomes its list. Rows with errors are skipped."""
    await _school(session, body.school_id)
    preview = await svc.file_apply(
        session, principal, body.school_id, body.semester, body.csv, channel=channel_of(x_client)
    )
    await session.commit()
    return preview


@router.get("/course-list/plan-draft", response_model=s.PlanDraft)
async def plan_draft(
    principal: CurrentUser,
    session: DbSession,
    program_id: uuid.UUID,
    semester: str = Query(min_length=1, max_length=40),
):
    """The program's courses of this semester in its active study plans, to pick from. Nothing is changed."""
    program = await svc.program_for_edit(session, principal, program_id)
    return await svc.plan_draft(session, program, semester)
