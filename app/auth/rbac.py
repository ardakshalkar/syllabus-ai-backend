"""Who may see and do what.

- admin: system administrator; everything the Provost Office sees and manages, plus users, roles and the catalog
  (the Admin screen, app/api/admin.py). Not an approval actor: moving syllabi through approval stays academic.
- provost, kok: everything, university-wide: see every syllabus and analytics, run checks and sessions anywhere.
- school_admin: the same within their School.
- program_head: syllabi of their program; moves Head of Program Review forward or back.
- professor: syllabi of courses they lead or teach on; only the course lead uploads, improves and pre-checks.
"""

import uuid
from dataclasses import dataclass, field

import sqlalchemy as sa
from fastapi import HTTPException, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.enums import IntakeMode, Role
from app.models import Course, Program, School, Syllabus, User, course_instructors


@dataclass
class Principal:
    user: User
    roles: set[Role] = field(default_factory=set)
    school_ids: set[uuid.UUID] = field(default_factory=set)
    program_ids: set[uuid.UUID] = field(default_factory=set)
    # Set when the caller is a connected app (OAuth): the scope of its token, already lowered to the user's roles.
    scope: str | None = None

    @classmethod
    def of(cls, user: User) -> "Principal":
        p = cls(user=user, roles={r.role for r in user.roles})
        for r in user.roles:
            if r.role == Role.school_admin and r.school_id:
                p.school_ids.add(r.school_id)
            if r.role == Role.program_head and r.program_id:
                p.program_ids.add(r.program_id)
        return p

    @property
    def id(self) -> uuid.UUID:
        return self.user.id

    @property
    def university_wide(self) -> bool:
        return bool(self.roles & {Role.admin, Role.provost, Role.kok})

    def has(self, *roles: Role) -> bool:
        return bool(self.roles & set(roles))


def forbidden(detail: str = "You do not have access to this resource") -> HTTPException:
    return HTTPException(status.HTTP_403_FORBIDDEN, detail)


def manages_school(principal: Principal, school_id: uuid.UUID | None) -> bool:
    """Admins, the Provost Office and KOK manage every School; a School administrator manages their own."""
    if principal.has(Role.admin, Role.provost, Role.kok):
        return True
    return principal.has(Role.school_admin) and school_id is not None and school_id in principal.school_ids


def ensure_manages_school(principal: Principal, school_id: uuid.UUID | None) -> None:
    if not manages_school(principal, school_id):
        raise forbidden(
            "Only the Provost Office, KOK, or a School administrator for their School can do this"
        )


# A Drive syllabus's author, found in the file (services/syllabus_authors.py), reaches it when matched by their
# address, or when an administrator chose them. A match by name alone waits for an administrator to confirm it.
AUTHOR_LINKS = ("email", "manual")


def is_matched_author(principal: Principal, syllabus: Syllabus) -> bool:
    return syllabus.professor_id == principal.id and syllabus.author_match in AUTHOR_LINKS


def syllabus_filter(principal: Principal) -> sa.ColumnElement[bool]:
    """WHERE clause limiting a query that joins Syllabus → Course → Program to what the principal may see."""
    if principal.university_wide:
        return sa.true()
    clauses: list[sa.ColumnElement[bool]] = [
        sa.and_(Syllabus.professor_id == principal.id, Syllabus.author_match.in_(AUTHOR_LINKS))
    ]
    if principal.school_ids:
        clauses.append(Program.school_id.in_(principal.school_ids))
    if principal.program_ids:
        clauses.append(Program.id.in_(principal.program_ids))
    if principal.has(Role.professor):
        taught = sa.select(course_instructors.c.course_id).where(course_instructors.c.user_id == principal.id)
        clauses.append(sa.or_(Course.lead_id == principal.id, Course.id.in_(taught)))
    return sa.or_(*clauses) if clauses else sa.false()


async def course_context(session: AsyncSession, course_id: uuid.UUID) -> tuple[Course, Program]:
    row = (
        await session.execute(
            sa.select(Course, Program)
            .join(Program, Program.id == Course.program_id)
            .where(Course.id == course_id)
        )
    ).one_or_none()
    if row is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Course not found")
    return row[0], row[1]


async def ensure_can_view(session: AsyncSession, principal: Principal, syllabus: Syllabus) -> None:
    visible = await session.scalar(
        sa.select(sa.literal(True))
        .select_from(Syllabus)
        .join(Course, Course.id == Syllabus.course_id)
        .join(Program, Program.id == Course.program_id)
        .where(Syllabus.id == syllabus.id, syllabus_filter(principal))
    )
    if not visible and not await names_as_teacher(session, principal, syllabus):
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Syllabus not found")


async def names_as_teacher(session: AsyncSession, principal: Principal, syllabus: Syllabus) -> bool:
    """Whether the semester's course list names this person as a teacher of the syllabus's course."""
    from app.services.course_list import listed_teachers

    email = (principal.user.email or "").casefold()
    return bool(email) and email in await listed_teachers(session, syllabus)


async def ensure_can_check(
    session: AsyncSession, principal: Principal, course_id: uuid.UUID, syllabus: Syllabus | None = None
) -> Course:
    """Who may start an AI check of a course's syllabus: its lead, its matched author, and whoever manages
    its School."""
    course, program = await course_context(session, course_id)
    author = syllabus is not None and is_matched_author(principal, syllabus)
    if course.lead_id != principal.id and not author and not manages_school(principal, program.school_id):
        raise forbidden("Only the course leader or the School's administrators can run a check")
    return course


INTAKE_REFUSED = {
    IntakeMode.upload: "This School collects its syllabi from Google Drive, so they are not uploaded here: "
    "put the file in the School's Drive folder.",
    IntakeMode.drive: "This School's professors upload their own syllabi, so Google Drive folders are not used.",
}


async def ensure_intake(session: AsyncSession, school_id: uuid.UUID, mode: IntakeMode) -> None:
    """A School takes syllabi one way at a time (School.intake_mode); the other way is refused with 409.
    `mode` is the way this request needs."""
    current = await session.scalar(sa.select(School.intake_mode).where(School.id == school_id))
    if current != mode.value:
        raise HTTPException(status.HTTP_409_CONFLICT, INTAKE_REFUSED[mode])


async def ensure_course_lead(session: AsyncSession, principal: Principal, course_id: uuid.UUID) -> Course:
    course, program = await course_context(session, course_id)
    if course.lead_id != principal.id:
        raise forbidden("Only the course leader can submit documents or run private checks for this course")
    await ensure_intake(session, program.school_id, IntakeMode.upload)
    return course
