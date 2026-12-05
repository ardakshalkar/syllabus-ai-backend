"""The course list of a semester (services/course_list.py): read it, change it, load it from a file or a study plan,
and link syllabi to its courses.

Reading: whoever can see the School's collection (the Provost Office, KOK, administrators, the School's administrator,
a Head of Program for the Schools of their programs). Changing: the School's administrator, the Head of the program,
the Provost Office, KOK and administrators. Every change is logged as a catalog event (entity `semester-course`).

Who teaches a course (its `teachers`, by language stream) is set only by the administrator of the School that teaches
it (`teaching_school_id`, else the program's School) and administrators; the same course in several programs is saved
together. A teacher named there may submit the course's syllabus.
"""

import uuid
from typing import Annotated

from fastapi import APIRouter, Header, HTTPException, Query, Response, status

from app.auth.rbac import forbidden
from app.deps import CurrentUser, DbSession
from app.enums import Role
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
    await svc.ensure_writable(session, body.semester)
    channel = channel_of(x_client)
    teachers = svc.clean_teachers(body.teachers) or None  # an empty field names nobody
    if teachers is not None:
        svc.ensure_can_assign(principal, body.teaching_school_id or program.school_id)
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
        teachers=teachers,
        teaching_school_id=body.teaching_school_id,
    )
    await session.commit()
    return await svc.course_out_one(session, row, principal)


@router.post("/course-list/courses/bulk", response_model=dict)
async def add_courses(body: s.RowsIn, principal: CurrentUser, session: DbSession, x_client: XClient = None):
    """Add several courses at once, e.g. the ones picked from a study plan's draft. Nothing is removed."""
    await svc.ensure_writable(session, body.semester)
    channel = channel_of(x_client)
    counts = {"add": 0, "update": 0, "same": 0}
    programs = {}
    for r in body.rows:
        if r.program_id not in programs:
            programs[r.program_id] = await svc.program_for_edit(session, principal, r.program_id)
        teachers = svc.clean_teachers(r.teachers) or None
        if teachers is not None:
            svc.ensure_can_assign(principal, programs[r.program_id].school_id)
        _, action = await svc.upsert(
            session,
            programs[r.program_id],
            body.semester,
            code=r.code,
            title=r.title,
            names=r.names,
            credits=r.credits,
            retake=r.retake,
            source=body.source if body.source in ("plan", "passport") else _source(channel),
            user_id=principal.id,
            channel=channel,
            teachers=teachers,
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
    """Change a course of the list: its code, title, credits, retake mark, the School that teaches it, its
    teachers (saved to every program's row of the course; the teaching School's administrator only), or confirm a
    copied one. Any change also confirms a course copied from the previous semester."""
    row = await session.get(svc.SemesterCourse, course_id)
    if row is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Course of the list not found")
    program = await session.get(svc.Program, row.program_id)
    # The teaching School's administrator may set the teachers of a row in another School's program.
    only_teachers = body.model_fields_set <= {"teachers"}
    if not (only_teachers and svc.can_assign(principal, svc.teaching_school(row, program))):
        row, program = await svc.course_for_edit(session, principal, course_id)
    await svc.ensure_writable(session, row.semester)
    await svc.patch(session, row, program, body, principal=principal, channel=channel_of(x_client))
    await session.commit()
    await session.refresh(row)
    return await svc.course_out_one(session, row, principal)


@router.delete("/course-list/courses/{course_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_course(
    course_id: uuid.UUID, principal: CurrentUser, session: DbSession, x_client: XClient = None
):
    """Remove a course from the list. Its syllabi stay; they show as not in the list."""
    row, program = await svc.course_for_edit(session, principal, course_id)
    await svc.ensure_writable(session, row.semester)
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
    await svc.ensure_writable(session, body.semester)
    preview = await svc.file_apply(
        session, principal, body.school_id, body.semester, body.csv, channel=channel_of(x_client)
    )
    await session.commit()
    return preview


@router.post("/course-list/confirm", response_model=dict)
async def confirm_courses(
    body: s.ConfirmIn, principal: CurrentUser, session: DbSession, x_client: XClient = None
):
    """Confirm the courses copied from the previous semester, of one program or of a whole School."""
    await svc.ensure_writable(session, body.semester)
    n = await svc.confirm(
        session,
        principal,
        body.semester,
        program_id=body.program_id,
        school_id=body.school_id,
        channel=channel_of(x_client),
    )
    await session.commit()
    return {"confirmed": n}


@router.get("/course-list/mine", response_model=list[s.MyCourse])
async def my_courses(
    principal: CurrentUser, session: DbSession, semester: str = Query(min_length=1, max_length=40)
):
    """The confirmed courses of the semester's list that name the caller as a teacher, with their syllabi and the
    School's Drive folders. Naming a teacher is optional, so this is often empty; it grants nothing."""
    return await svc.mine(session, principal, semester)


@router.get("/course-list/plan-draft", response_model=s.PlanDraft)
async def plan_draft(
    principal: CurrentUser,
    session: DbSession,
    program_id: uuid.UUID,
    semester: str = Query(min_length=1, max_length=40),
    all_terms: bool = Query(False, description="every course of the plans, not only this semester's"),
):
    """The program's courses of this semester in its active study plans, to pick from. Nothing is changed."""
    program = await svc.program_for_edit(session, principal, program_id)
    return await svc.plan_draft(session, program, semester, all_terms=all_terms)


@router.get("/course-list/search", response_model=list[s.SearchHit])
async def search_courses(
    principal: CurrentUser,
    session: DbSession,
    semester: str = Query(min_length=1, max_length=40),
    q: str = Query(min_length=2, max_length=100),
    program_id: uuid.UUID | None = Query(
        None, description="the program to add to: its own courses are left out"
    ),
):
    """Courses other programs list this semester whose code or name holds `q`, one per course, with the School that
    teaches it and its teachers: to add the same course to one more program. With `program_id`: for someone who
    may change that program's list."""
    if program_id:
        await svc.program_for_edit(session, principal, program_id)
    elif not (principal.university_wide or principal.school_ids or principal.program_ids):
        raise forbidden("Only whoever changes a course list can search the lists")
    return await svc.search(session, semester, q, program_id=program_id)


@router.get("/course-list/teaching", response_model=s.TeachingOut)
async def teaching_courses(
    principal: CurrentUser,
    session: DbSession,
    school_id: uuid.UUID,
    semester: str = Query(min_length=1, max_length=40),
):
    """The courses a School teaches this semester, one per course however many programs list it, with their
    teachers (nobody assigned first): the page where the School's administrator assigns them."""
    await _school(session, school_id)
    return await svc.teaching(session, principal, semester, school_id)


@router.post("/course-list/teaching-load", response_model=s.LoadPreview)
async def preview_load(body: s.LoadIn, principal: CurrentUser, session: DbSession):
    """What loading a department's teaching load would change. Nothing is changed."""
    await _school(session, body.school_id)
    preview, _ = await svc.load_preview(session, principal, body.school_id, body.semester, body.csv)
    return preview


@router.put("/course-list/teaching-load", response_model=s.LoadPreview)
async def apply_load(body: s.LoadIn, principal: CurrentUser, session: DbSession, x_client: XClient = None):
    """Load a department's teaching load: each course in the file gets the teachers of its rows. Rows with errors
    are skipped; courses not in the file keep their teachers."""
    await _school(session, body.school_id)
    await svc.ensure_writable(session, body.semester)
    preview = await svc.load_apply(
        session, principal, body.school_id, body.semester, body.csv, channel=channel_of(x_client)
    )
    await session.commit()
    return preview


@router.post("/course-list/teaching-load/platonus", status_code=status.HTTP_501_NOT_IMPLEMENTED)
async def load_from_platonus(principal: CurrentUser, semester: str = Query(min_length=1, max_length=40)):
    """Load the teaching load from Platonus (administrators only). Not connected yet: it changes nothing."""
    if not principal.has(Role.admin):
        raise forbidden("Only an administrator can load the teaching load from Platonus")
    raise HTTPException(status.HTTP_501_NOT_IMPLEMENTED, "Loading from Platonus is not connected yet")
