"""Learning plans (учебные планы): who may read, who may write, import, and matching a syllabus to a plan course.

Anyone signed in may read plans. Writing needs the Provost Office, an administrator, or the School
administrator of the plan's program (a plan of a program we do not have is the Provost Office's to change).
KOK reads plans and does not change them, although it manages every School elsewhere (auth/rbac.py).
"""

import uuid

import sqlalchemy as sa
from fastapi import APIRouter, HTTPException, Query, status

from app.auth.rbac import Principal, forbidden, manages_school
from app.deps import CurrentUser, DbSession
from app.documents import ExtractedDocument
from app.enums import Role
from app.models import (
    Course,
    PlanSource,
    PlanStatus,
    Program,
    StudyPlan,
    StudyPlanCourse,
    StudyPlanEvent,
    Syllabus,
    SyllabusPlanCourse,
    SyllabusVersion,
    User,
)
from app.schemas.plan_coverage import PlanCourseLinkIn, PlanCoverageOut
from app.schemas.study_plan import (
    CoursePlanMatchesOut,
    ImportReport,
    MatchIn,
    MatchOut,
    PlanCourseIn,
    PlanCourseMatch,
    PlanCourseOut,
    PlanEventOut,
    PlanIn,
    PlanOut,
    PlanPatch,
    PlanSummary,
)
from app.services import plan_coverage as coverage_service
from app.services import study_plans as sp
from app.services.program_import import normalize_code

router = APIRouter(tags=["study plans"])


def _can_write(principal: Principal, school_id: uuid.UUID | None) -> bool:
    """May change a plan of this School's program. Narrower than manages_school, which also lets KOK in."""
    if principal.has(Role.admin, Role.provost):
        return True
    return principal.has(Role.school_admin) and school_id is not None and school_id in principal.school_ids


async def _school_ids(session, plans: list[StudyPlan]) -> dict[uuid.UUID, uuid.UUID]:
    ids = {p.program_id for p in plans if p.program_id}
    if not ids:
        return {}
    rows = await session.execute(sa.select(Program.id, Program.school_id).where(Program.id.in_(ids)))
    return {pid: sid for pid, sid in rows.tuples()}


def _summary(
    plan: StudyPlan,
    principal: Principal,
    schools: dict,
    names: sp.ProgramNames,
    matched_courses: list[str] | None = None,
) -> dict:
    data = PlanSummary.model_validate(
        {
            **{
                k: getattr(plan, k)
                for k in PlanSummary.model_fields
                if k not in ("course_count", "can_edit", "matched_courses")
            },
            "program_name": names.of(plan),
            "matched_courses": matched_courses or [],
            "course_count": len(plan.courses),
            "can_edit": _can_write(principal, schools.get(plan.program_id)),
        }
    )
    return data.model_dump()


async def _out(session, plan: StudyPlan, principal: Principal) -> PlanOut:
    schools = await _school_ids(session, [plan])
    base = _summary(plan, principal, schools, await sp.ProgramNames.load(session))
    return PlanOut(
        **base,
        source_file=plan.source_file,
        platonus_curriculum_id=plan.platonus_curriculum_id,
        note=plan.note,
        courses=[PlanCourseOut.model_validate(c) for c in plan.courses],
    )


async def _plan(session, plan_id: uuid.UUID) -> StudyPlan:
    plan = await session.get(StudyPlan, plan_id)
    if plan is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Study plan not found")
    return plan


async def _ensure_can_edit(session, principal: Principal, plan: StudyPlan) -> None:
    schools = await _school_ids(session, [plan])
    if not _can_write(principal, schools.get(plan.program_id)):
        raise forbidden(
            "Only the Provost Office or the School administrator of this program can change a plan"
        )


async def _ensure_no_twin(session, plan: StudyPlan) -> None:
    if await sp.active_twin(session, plan.program_code, plan.intake_year, plan.variant, plan.id):
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            "This program already has an active plan for this intake year. "
            "Edit that one, archive it, or give this plan a variant of its own.",
        )


def _ensure_can_import(principal: Principal) -> None:
    if not principal.has(Role.admin, Role.provost):
        raise forbidden("Only the Provost Office or an administrator can import plans")


def _touch(plan: StudyPlan) -> None:
    plan.version += 1
    if plan.source == PlanSource.advisor:
        plan.edited = True  # a re-import will not overwrite what a person changed


# ---------------------------------------------------------------- reading


@router.get("/study-plans", response_model=list[PlanSummary])
async def list_plans(
    principal: CurrentUser,
    session: DbSession,
    program_code: str | None = None,
    intake_year: int | None = None,
    plan_status: PlanStatus | None = Query(default=None, alias="status"),
    q: str | None = Query(
        default=None, description="part of a program code or name, or a course title or code"
    ),
):
    query = sa.select(StudyPlan).order_by(StudyPlan.program_code, StudyPlan.intake_year.desc())
    if program_code:
        query = query.where(StudyPlan.program_code == normalize_code(program_code))
    if intake_year:
        query = query.where(StudyPlan.intake_year == intake_year)
    if plan_status:
        query = query.where(StudyPlan.status == plan_status)
    plans = list((await session.scalars(query)).unique())
    names = await sp.ProgramNames.load(session)
    found = sp.search(plans, names, q) if q and q.strip() else [(p, []) for p in plans]
    schools = await _school_ids(session, plans)
    return [_summary(p, principal, schools, names, courses) for p, courses in found]


@router.post("/study-plans/match", response_model=MatchOut)
async def match_course(body: MatchIn, _: CurrentUser, session: DbSession):
    """Which plan course a code and/or title is, in every program's active plan (the best plan per program)."""
    index = await sp.PlanIndex.load(session)
    return await _match_out(session, index, body.code, body.title, body.credits)


async def _match_out(session, index, code, title, credits) -> dict:
    best = sp.programs_of(index.match(code=code, title=title, credits=credits))
    names = await sp.ProgramNames.load(session)
    out = []
    for m in sorted(best.values(), key=lambda m: (m.how != "code", m.plan.program_code)):
        out.append(
            PlanCourseMatch(
                program_code=m.plan.program_code,
                program_id=m.plan.program_id,
                program_name=names.of(m.plan),
                plan_id=m.plan.id,
                intake_year=m.plan.intake_year,
                how=m.how,
                credits_agree=m.credits_agree,
                plan_course=PlanCourseOut.model_validate(m.course),
            )
        )
    return {"code": code, "title": title, "credits": credits, "matches": out}


@router.get("/courses/{course_id}/plan-matches", response_model=CoursePlanMatchesOut)
async def course_plan_matches(course_id: uuid.UUID, principal: CurrentUser, session: DbSession):
    """The course's latest syllabus is read for its code, title and credits, and looked up in the plans."""
    course = await session.get(Course, course_id)
    if course is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Course not found")
    program = await session.get(Program, course.program_id)
    if not manages_school(principal, program.school_id if program else None):
        raise forbidden("Only the Provost Office, KOK, or the course's School administrator can see this")
    version = await session.scalar(
        sa.select(SyllabusVersion)
        .join(Syllabus, Syllabus.id == SyllabusVersion.syllabus_id)
        .where(Syllabus.course_id == course_id)
        .order_by(SyllabusVersion.created_at.desc())
        .limit(1)
    )
    document = (
        await ExtractedDocument.find_one(ExtractedDocument.version_id == version.id) if version else None
    )
    header = sp.syllabus_header(document.content.raw_text if document else None)
    index = await sp.PlanIndex.load(session)
    if header is None:
        return {
            "course_id": course_id,
            "code": None,
            "title": None,
            "credits": None,
            "matches": [],
            "header_found": False,
            "declared_program_codes": [],
        }
    out = await _match_out(session, index, header.code, header.title, header.credits)
    return {
        **out,
        "course_id": course_id,
        "header_found": True,
        "declared_program_codes": header.program_codes,
    }


# ---------------------------------------------------------------- which plan courses have a syllabus


@router.get("/study-plans/coverage", response_model=PlanCoverageOut)
async def plan_coverage(semester: str, principal: CurrentUser, session: DbSession):
    """The plan courses of this semester, by School and program, and which of them have a syllabus.
    The Provost Office, KOK and administrators see every School; a School administrator their School;
    a Head of Program their programs."""
    if not (principal.university_wide or principal.has(Role.school_admin, Role.program_head)):
        raise forbidden(
            "Only the Provost Office, KOK, a School administrator or a Head of Program can see this"
        )
    return await coverage_service.coverage(session, principal, semester)


async def _syllabus_school(session, syllabus_id: uuid.UUID) -> uuid.UUID | None:
    row = await session.execute(
        sa.select(Syllabus.id, Program.school_id)
        .join(Course, Course.id == Syllabus.course_id)
        .join(Program, Program.id == Course.program_id)
        .where(Syllabus.id == syllabus_id)
    )
    found = row.first()
    if found is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Syllabus not found")
    return found[1]


@router.post("/study-plans/coverage/links", status_code=status.HTTP_204_NO_CONTENT)
async def link_syllabus_to_plan_course(body: PlanCourseLinkIn, principal: CurrentUser, session: DbSession):
    """Say that a syllabus is this plan course, when neither its header nor its name shows it."""
    if not manages_school(principal, await _syllabus_school(session, body.syllabus_id)):
        raise forbidden("Only the Provost Office, KOK, or the syllabus's School administrator can do this")
    courses = await session.scalars(
        sa.select(StudyPlanCourse)
        .join(StudyPlan, StudyPlan.id == StudyPlanCourse.plan_id)
        .where(StudyPlan.status == PlanStatus.active)
    )
    if not any(coverage_service.plan_course_key(c) == body.course_key for c in courses):
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "No active plan has this course")
    if await session.get(SyllabusPlanCourse, (body.syllabus_id, body.course_key)) is None:
        session.add(
            SyllabusPlanCourse(syllabus_id=body.syllabus_id, course_key=body.course_key, user_id=principal.id)
        )
    await session.commit()


@router.delete("/study-plans/coverage/links", status_code=status.HTTP_204_NO_CONTENT)
async def unlink_syllabus_from_plan_course(
    syllabus_id: uuid.UUID, course_key: str, principal: CurrentUser, session: DbSession
):
    if not manages_school(principal, await _syllabus_school(session, syllabus_id)):
        raise forbidden("Only the Provost Office, KOK, or the syllabus's School administrator can do this")
    await session.execute(
        sa.delete(SyllabusPlanCourse).where(
            SyllabusPlanCourse.syllabus_id == syllabus_id, SyllabusPlanCourse.course_key == course_key
        )
    )
    await session.commit()


@router.get("/study-plans/{plan_id}", response_model=PlanOut)
async def get_plan(plan_id: uuid.UUID, principal: CurrentUser, session: DbSession):
    return await _out(session, await _plan(session, plan_id), principal)


@router.get("/study-plans/{plan_id}/events", response_model=list[PlanEventOut])
async def plan_events(plan_id: uuid.UUID, _: CurrentUser, session: DbSession):
    await _plan(session, plan_id)
    rows = await session.execute(
        sa.select(StudyPlanEvent, User.email)
        .join(User, User.id == StudyPlanEvent.user_id, isouter=True)
        .where(StudyPlanEvent.plan_id == plan_id)
        .order_by(StudyPlanEvent.created_at.desc())
    )
    return [
        PlanEventOut(id=e.id, action=e.action, summary=e.summary, user_email=email, created_at=e.created_at)
        for e, email in rows.tuples()
    ]


# ---------------------------------------------------------------- writing


@router.post("/study-plans/import", response_model=ImportReport)
async def import_plans(body: dict, principal: CurrentUser, session: DbSession, dry_run: bool = False):
    """Load the advisor's export file (scripts/export_study_plans.py). Idempotent; `dry_run` only counts."""
    _ensure_can_import(principal)
    if not isinstance(body.get("plans"), list):
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_CONTENT, 'Expected {"plans": [...]} as in the export file'
        )
    report = await sp.import_export(session, body, user_id=principal.id, dry_run=dry_run)
    if not dry_run and (report["created"] or report["updated"] or report["archived_copies"]):
        await sp.relink_courses(session)
    await session.commit()
    return report


async def _relink_if_active(session, plan: StudyPlan) -> None:
    """Courses' plan programs follow the active plans (services/study_plans.relink_courses)."""
    if plan.status == PlanStatus.active:
        await session.flush()
        await sp.relink_courses(session)


@router.post("/study-plans", response_model=PlanOut, status_code=status.HTTP_201_CREATED)
async def create_plan(body: PlanIn, principal: CurrentUser, session: DbSession):
    if body.source == PlanSource.advisor:
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_CONTENT, 'source "advisor" is only for the importer'
        )
    code = normalize_code(body.program_code)
    program_id = await sp.program_id_for(session, code)
    school_id = (
        await session.scalar(sa.select(Program.school_id).where(Program.id == program_id))
        if program_id
        else None
    )
    if not _can_write(principal, school_id):
        raise forbidden("Only the Provost Office or the School administrator of this program can add a plan")
    plan = StudyPlan(
        program_code=code,
        program_id=program_id,
        program_name=body.program_name,
        intake_year=body.intake_year,
        variant=body.variant,
        total_credits=body.total_credits,
        note=body.note,
        status=body.status,
        source=body.source,
    )
    if plan.status == PlanStatus.active:
        await _ensure_no_twin(session, plan)
    await sp.set_courses(session, plan, [c.model_dump() for c in body.courses])
    await sp.log(session, plan, principal.id, "create", f"{len(plan.courses)} courses, {plan.status.value}")
    await _relink_if_active(session, plan)
    await session.commit()
    await session.refresh(plan)
    return await _out(session, plan, principal)


@router.patch("/study-plans/{plan_id}", response_model=PlanOut)
async def patch_plan(plan_id: uuid.UUID, body: PlanPatch, principal: CurrentUser, session: DbSession):
    plan = await _plan(session, plan_id)
    await _ensure_can_edit(session, principal, plan)
    changes = body.model_dump(exclude_unset=True)
    before = (plan.intake_year, plan.variant)
    for key, value in changes.items():
        setattr(plan, key, value)
    if plan.status == PlanStatus.active and before != (plan.intake_year, plan.variant):
        await _ensure_no_twin(session, plan)
    _touch(plan)
    await sp.log(session, plan, principal.id, "edit", ", ".join(changes) or "nothing")
    await session.commit()
    await session.refresh(plan)
    return await _out(session, plan, principal)


@router.put("/study-plans/{plan_id}/courses", response_model=PlanOut)
async def replace_courses(
    plan_id: uuid.UUID, body: list[PlanCourseIn], principal: CurrentUser, session: DbSession
):
    """Replace every course of the plan (what the plan editor saves, or an API client's full update)."""
    plan = await _plan(session, plan_id)
    await _ensure_can_edit(session, principal, plan)
    if len(body) > 400:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "At most 400 courses in a plan")
    before = len(plan.courses)
    await sp.set_courses(session, plan, [c.model_dump() for c in body])
    _touch(plan)
    await sp.log(session, plan, principal.id, "courses", f"{before} -> {len(body)} courses")
    await _relink_if_active(session, plan)
    await session.commit()
    await session.refresh(plan)
    return await _out(session, plan, principal)


@router.post("/study-plans/{plan_id}/activate", response_model=PlanOut)
async def activate_plan(plan_id: uuid.UUID, principal: CurrentUser, session: DbSession):
    """Approve a draft: from now on syllabi are matched against it."""
    return await _set_status(session, principal, plan_id, PlanStatus.active, "activate")


@router.post("/study-plans/{plan_id}/archive", response_model=PlanOut)
async def archive_plan(plan_id: uuid.UUID, principal: CurrentUser, session: DbSession):
    return await _set_status(session, principal, plan_id, PlanStatus.archived, "archive")


async def _set_status(
    session, principal: Principal, plan_id: uuid.UUID, new: PlanStatus, action: str
) -> PlanOut:
    plan = await _plan(session, plan_id)
    await _ensure_can_edit(session, principal, plan)
    before = plan.status
    if new == PlanStatus.active and before != new:
        await _ensure_no_twin(session, plan)
    plan.status = new
    _touch(plan)
    await sp.log(session, plan, principal.id, action, "")
    if PlanStatus.active in (before, new):
        await session.flush()
        await sp.relink_courses(session)
    await session.commit()
    await session.refresh(plan)
    return await _out(session, plan, principal)


@router.delete("/study-plans/{plan_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_plan(plan_id: uuid.UUID, principal: CurrentUser, session: DbSession):
    """Only a draft can be deleted; an active plan is archived instead, so its history stays."""
    plan = await _plan(session, plan_id)
    await _ensure_can_edit(session, principal, plan)
    if plan.status != PlanStatus.draft:
        raise HTTPException(status.HTTP_409_CONFLICT, "Only a draft can be deleted; archive the plan instead")
    await session.delete(plan)
    await session.commit()
