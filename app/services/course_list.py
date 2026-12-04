"""The course list of a semester: which courses a School teaches, and which of them have a syllabus.

The School fills the list (on the screen, through a connected AI, from a file; a study plan only offers a draft).
Syllabi are matched to its courses, in this order of trust:
- a person's word (SemesterCourseLink): this syllabus is this course, or it is not;
- the course code in the syllabus's header table;
- the title in the header table, in any language the course has a name in;
- the syllabus's course name from Drive (the course folder, then the file name).
A syllabus of any School can fill a course: service courses are taught by another School than the program's.

Either order works. With no list yet, the list **assembles itself** from the syllabi found: each counts as an expected
course, and the School is shown as "list not loaded", so a School that brought four syllabi of forty does not read as
complete. Once a program has a list, only the list is expected; its syllabi that match none of its courses are shown as
"not in the list" for the School to link or add.
"""

from __future__ import annotations

import csv
import io
import re
import uuid
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import UTC, datetime

import sqlalchemy as sa
from fastapi import HTTPException, status
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth.rbac import Principal, forbidden, manages_school
from app.enums import FolderStatus
from app.models import (
    Course,
    CourseProgram,
    PlanStatus,
    Program,
    ProgramDiscipline,
    ProgramPassport,
    School,
    Semester,
    SemesterCourse,
    SemesterCourseLink,
    StudyPlan,
    Syllabus,
    SyllabusVersion,
    UploadFolder,
    User,
)
from app.schemas import course_list as out
from app.services.catalog_edit import record
from app.services.plan_coverage import YEARS, academic_term, course_key
from app.services.program_import import normalize_code
from app.services.program_links import normalize_name
from app.services.study_plans import code_key, syllabus_header

ENTITY = "semester-course"


# ---------------------------------------------------------------- who may do what


def can_edit(principal: Principal, program: Program) -> bool:
    """The School's administrator, the Head of the program, and the Provost Office, KOK and administrators."""
    return manages_school(principal, program.school_id) or program.id in principal.program_ids


async def visible_schools(session: AsyncSession, principal: Principal) -> set[uuid.UUID] | None:
    """The Schools whose lists this person may read; None for every School."""
    if principal.university_wide:
        return None
    ids = set(principal.school_ids)
    if principal.program_ids:
        ids |= set(
            await session.scalars(sa.select(Program.school_id).where(Program.id.in_(principal.program_ids)))
        )
    return ids


async def ensure_writable(session: AsyncSession, semester: str) -> None:
    """A closed semester's list is kept as it was; nothing changes it."""
    state = await session.scalar(sa.select(Semester.status).where(Semester.name == semester))
    if state == "closed":
        raise HTTPException(
            status.HTTP_409_CONFLICT, f"{semester} is closed; its course list cannot be changed"
        )


async def program_for_edit(session: AsyncSession, principal: Principal, program_id: uuid.UUID) -> Program:
    program = await session.get(Program, program_id)
    if program is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Program not found")
    if not can_edit(principal, program):
        raise forbidden(
            "Only the School administrator, the Head of the program, the Provost Office, KOK or an administrator "
            "can change this program's course list"
        )
    return program


async def course_for_edit(session: AsyncSession, principal: Principal, course_id: uuid.UUID):
    row = await session.get(SemesterCourse, course_id)
    if row is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Course of the list not found")
    return row, await program_for_edit(session, principal, row.program_id)


# ---------------------------------------------------------------- the syllabi of a semester


def _names(*names: str | None) -> set[str]:
    return {k for n in names if (k := normalize_name(n))}


def _row_names(row: SemesterCourse) -> set[str]:
    return _names(row.title, *(row.names or {}).values())


@dataclass
class Found:
    id: uuid.UUID
    name: str
    language: str | None
    school_id: uuid.UUID | None
    program_ids: list[uuid.UUID]  # its course's program and the programs it is linked to
    code: str = ""  # code key from the header table
    titles: set[str] = field(default_factory=set)  # from the header table
    drive: set[str] = field(default_factory=set)  # the Drive course folder and file name

    def entry(self, how: str = "found") -> out.ListSyllabus:
        return out.ListSyllabus(
            id=self.id, name=self.name, language=self.language, how=how, program_ids=self.program_ids
        )


async def _found(session: AsyncSession, semester: str, *, headers: bool = True) -> list[Found]:
    """`headers`: read each syllabus's header table (from Mongo); not needed while the semester has no list."""
    from beanie.operators import In

    from app.documents import ExtractedDocument

    rows = (
        await session.execute(
            sa.select(
                Syllabus.id,
                Syllabus.language,
                Course.id,
                Course.name,
                Course.discipline,
                Program.id,
                Program.school_id,
                SyllabusVersion.id,
            )
            .join(Course, Course.id == Syllabus.course_id)
            .join(Program, Program.id == Course.program_id)
            .outerjoin(
                SyllabusVersion,
                sa.and_(
                    SyllabusVersion.syllabus_id == Syllabus.id,
                    SyllabusVersion.version == Syllabus.current_version,
                ),
            )
            .where(
                Syllabus.semester == semester,
                Syllabus.drive_missing_at.is_(None),
                Syllabus.inclusion != "excluded",
            )
            .order_by(Course.name)
        )
    ).all()
    course_ids = list({r[2] for r in rows})
    linked: dict[uuid.UUID, list[uuid.UUID]] = defaultdict(list)
    if course_ids:
        for cid, pid in (
            await session.execute(
                sa.select(CourseProgram.course_id, CourseProgram.program_id)
                .where(CourseProgram.course_id.in_(course_ids))
                .distinct()
            )
        ).tuples():
            linked[cid].append(pid)
    versions = [r[7] for r in rows if r[7]] if headers else []
    docs = (
        await ExtractedDocument.find(In(ExtractedDocument.version_id, versions)).to_list() if versions else []
    )
    text = {d.version_id: d.content.raw_text for d in docs}

    result = []
    for sid, language, cid, name, discipline, pid, school_id, vid in rows:
        programs = list(dict.fromkeys([pid, *linked.get(cid, [])]))  # a placeholder is never shown
        f = Found(sid, name, language, school_id, programs)
        file_part = name.split(" · ", 1)[1] if " · " in name else name
        f.drive = _names(discipline, file_part, name)
        if header := syllabus_header(text.get(vid)) if vid else None:
            f.code = code_key(header.code)
            f.titles = _names(header.title)
        result.append(f)
    return result


def _how(row: SemesterCourse, names: set[str], f: Found) -> str | None:
    if row.code and f.code and code_key(row.code) == f.code:
        return "code"
    if names & f.titles:
        return "title"
    if names & f.drive:
        return "name"
    return None


# ---------------------------------------------------------------- teachers

_EMAIL = re.compile(r"^[^@\s,;]+@[^@\s,;]+\.[^@\s,;]+$")


def emails(values: list[str] | str | None) -> tuple[list[str], list[str]]:
    """The addresses in `values` (a list, or one cell with several separated by spaces, commas or semicolons),
    lowercased, each once, in order; and the pieces that are not an address."""
    if values is None:
        return [], []
    pieces = (
        re.split(r"[\s,;]+", values)
        if isinstance(values, str)
        else [p for v in values for p in re.split(r"[\s,;]+", v or "")]
    )
    good: list[str] = []
    bad: list[str] = []
    for piece in pieces:
        piece = piece.strip().strip("<>").casefold()
        if not piece:
            continue
        if _EMAIL.match(piece):
            if piece not in good:
                good.append(piece)
        else:
            bad.append(piece)
    return good, bad


def clean_teachers(values: list[str] | None) -> list[str] | None:
    """For an API body: None stays None (leave them as they are); an address that is not one is a 422."""
    if values is None:
        return None
    good, bad = emails(values)
    if bad:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, f"Not an email address: {bad[0]}")
    return good


async def _names_of(session: AsyncSession, addresses: set[str]) -> dict[str, str]:
    """The account name for each address that has an account."""
    if not addresses:
        return {}
    rows = await session.execute(
        sa.select(sa.func.lower(User.email), User.name).where(sa.func.lower(User.email).in_(addresses))
    )
    return {email: name for email, name in rows.tuples()}


def _teachers(row: SemesterCourse, names: dict[str, str]) -> list[out.ListTeacher]:
    return [out.ListTeacher(email=e, name=names.get(e)) for e in row.teachers or []]


async def _adders(session: AsyncSession, rows: list[SemesterCourse]) -> dict[uuid.UUID, out.ListTeacher]:
    """The person who added each course, by account id."""
    ids = {r.created_by for r in rows if r.created_by}
    if not ids:
        return {}
    found = await session.execute(sa.select(User.id, User.email, User.name).where(User.id.in_(ids)))
    return {uid: out.ListTeacher(email=email, name=name) for uid, email, name in found.tuples()}


def course_out(
    row: SemesterCourse,
    names: dict[str, str],
    syllabi: list[out.ListSyllabus] | None = None,
    adders: dict[uuid.UUID, out.ListTeacher] | None = None,
):
    return out.ListCourse(
        id=row.id,
        program_id=row.program_id,
        code=row.code,
        title=row.title,
        names=row.names or {},
        credits=row.credits,
        retake=row.retake,
        source=row.source,
        teachers=_teachers(row, names),
        confirmed=row.confirmed,
        added_by=(adders or {}).get(row.created_by) if row.created_by else None,
        added_at=row.__dict__.get("created_at"),  # not loaded on a row just added: no lazy load here
        syllabi=syllabi or [],
    )


async def course_out_one(session: AsyncSession, row: SemesterCourse) -> out.ListCourse:
    return course_out(
        row, await _names_of(session, set(row.teachers or [])), adders=await _adders(session, [row])
    )


async def teaches_listed(session: AsyncSession, email: str) -> bool:
    """Whether some course list names this address as a teacher (so its owner may get an account on sign-in)."""
    email = email.casefold()
    found = await session.scalar(
        sa.select(SemesterCourse.id).where(sa.cast(SemesterCourse.teachers, JSONB).contains([email])).limit(1)
    )
    return found is not None


# ---------------------------------------------------------------- the list


def _shown_programs(programs: list[Program], with_rows: set[uuid.UUID]) -> list[Program]:
    """A School's real programs (those with a code); its placeholder program only when it has nothing else."""
    if not any(p.code for p in programs):
        return sorted(programs, key=lambda p: p.name)
    real = [p for p in programs if p.code or p.id in with_rows]
    return sorted(real, key=lambda p: (p.code or "", p.name))


async def build(
    session: AsyncSession,
    principal: Principal,
    semester: str,
    school_id: uuid.UUID | None = None,
    *,
    schools: list[School] | None = None,
) -> out.CourseListOut:
    """`schools`: the caller already decided which Schools this person may see (the Collection page)."""
    if schools is None:
        visible = await visible_schools(session, principal)
        schools_q = sa.select(School).order_by(School.name)
        if school_id:
            if visible is not None and school_id not in visible:
                raise forbidden("You can see the course list of your own School only")
            schools_q = schools_q.where(School.id == school_id)
        elif visible is not None:
            schools_q = schools_q.where(School.id.in_(visible))
        schools = list(await session.scalars(schools_q))
    result = out.CourseListOut(semester=semester)
    if not schools:
        return result

    programs_by_school: dict[uuid.UUID, list[Program]] = defaultdict(list)
    for p in await session.scalars(sa.select(Program).where(Program.school_id.in_([s.id for s in schools]))):
        programs_by_school[p.school_id].append(p)

    # Every row of the semester: a syllabus of a shown School may fill a course of any School's list.
    rows = list(
        await session.scalars(
            sa.select(SemesterCourse)
            .where(SemesterCourse.semester == semester)
            .order_by(SemesterCourse.retake, SemesterCourse.code.nulls_last(), SemesterCourse.title)
        )
    )
    links: dict[tuple[uuid.UUID, uuid.UUID], bool] = {}
    if rows:
        for cid, sid, linked in (
            await session.execute(
                sa.select(
                    SemesterCourseLink.semester_course_id,
                    SemesterCourseLink.syllabus_id,
                    SemesterCourseLink.linked,
                ).where(SemesterCourseLink.semester_course_id.in_([r.id for r in rows]))
            )
        ).tuples():
            links[(cid, sid)] = linked
    found = await _found(session, semester, headers=bool(rows))
    teacher_names = await _names_of(session, {e for r in rows for e in r.teachers or []})
    adders = await _adders(session, rows)

    matched: dict[uuid.UUID, list[out.ListSyllabus]] = defaultdict(list)  # row id -> its syllabi
    used: set[uuid.UUID] = set()
    for row in rows:
        names = _row_names(row)
        for f in found:
            word = links.get((row.id, f.id))
            how = "linked" if word else None if word is False else _how(row, names, f)
            if how:
                matched[row.id].append(f.entry(how))
                used.add(f.id)
    # A syllabus a person linked but that is no longer found (moved to another semester) is simply not shown.

    rows_by_program: dict[uuid.UUID, list[SemesterCourse]] = defaultdict(list)
    for row in rows:
        rows_by_program[row.program_id].append(row)

    sources = await draft_sources(session, [p for ps in programs_by_school.values() for p in ps])
    for school in schools:
        shown = _shown_programs(programs_by_school.get(school.id, []), set(rows_by_program))
        has_list = any(rows_by_program.get(p.id) for p in shown)
        s = out.ListSchool(
            school_id=school.id,
            school_name=school.name,
            can_edit=manages_school(principal, school.id)
            or any(p.id in principal.program_ids for p in shown),
        )
        listed = {}
        for p in shown:
            prog_rows = rows_by_program.get(p.id, [])
            listed[p.id] = out.ListProgram(
                program_id=p.id,
                code=p.code,
                name=p.name,
                loaded=bool(prog_rows),
                can_edit=can_edit(principal, p),
                draft=sources.get(p.id),
                courses=[course_out(r, teacher_names, matched.get(r.id, []), adders) for r in prog_rows],
            )
        for f in found:
            if f.school_id != school.id or f.id in used:
                continue
            own = [pid for pid in f.program_ids if pid in listed]
            if any(listed[pid].loaded for pid in own):
                s.not_in_list.append(f.entry())
            elif own:
                listed[own[0]].found.append(f.entry())
            elif has_list:
                s.not_in_list.append(f.entry())
            else:
                s.found.append(f.entry())
        for prog in listed.values():
            if prog.loaded:
                prog.expected = len(prog.courses)
                prog.covered = sum(1 for c in prog.courses if c.syllabi)
            else:
                prog.expected = prog.covered = len(prog.found)
        s.programs = list(listed.values())
        s.programs_loaded = sum(1 for p in s.programs if p.loaded)
        s.loaded = bool(s.programs) and s.programs_loaded == len(s.programs)
        s.expected = sum(p.expected for p in s.programs) + len(s.found)
        s.covered = sum(p.covered for p in s.programs) + len(s.found)
        s.missing = s.expected - s.covered
        result.schools.append(s)
    result.expected = sum(s.expected for s in result.schools)
    result.covered = sum(s.covered for s in result.schools)
    result.missing = result.expected - result.covered
    return result


# ---------------------------------------------------------------- changing the list


def _clean(text: str | None) -> str | None:
    text = re.sub(r"\s+", " ", text or "").strip()
    return text or None


def _describe(row: SemesterCourse) -> str:
    return " ".join(x for x in (row.code, row.title) if x) + (" (retake)" if row.retake else "")


async def upsert(
    session: AsyncSession,
    program: Program,
    semester: str,
    *,
    code: str | None,
    title: str,
    names: dict | None,
    credits: float | None,
    retake: bool,
    source: str,
    user_id: uuid.UUID,
    channel: str,
    teachers: list[str] | None = None,
) -> tuple[SemesterCourse, str]:
    """Add a course to the program's list, or update the one with the same code (or title). Returns (row, action).
    `teachers` None leaves a course's teachers as they are. A person's change also confirms a copied course."""
    code, title = _clean(code), _clean(title) or ""
    key = course_key(code, title)
    row = await session.scalar(
        sa.select(SemesterCourse).where(
            SemesterCourse.semester == semester,
            SemesterCourse.program_id == program.id,
            SemesterCourse.course_key == key,
        )
    )
    if row is None:
        row = SemesterCourse(
            semester=semester,
            program_id=program.id,
            course_key=key,
            code=code,
            title=title,
            names=names or None,
            credits=credits,
            retake=retake,
            source=source,
            teachers=teachers or [],
            confirmed=True,
            created_by=user_id,
        )
        session.add(row)
        await session.flush()
        record(
            session,
            user_id=user_id,
            channel=channel,
            program=program,
            entity=ENTITY,
            action="create",
            summary=f"{semester}: added {_describe(row)}",
        )
        return row, "add"
    changes = {}
    fields: list[tuple[str, object]] = [
        ("code", code),
        ("title", title),
        ("credits", credits),
        ("retake", retake),
    ]
    if teachers is not None:
        fields.append(("teachers", teachers))
    for attr, value in fields:
        if getattr(row, attr) != value:
            changes[attr] = [getattr(row, attr), value]
            setattr(row, attr, value)
    if names and row.names != names:
        row.names = names
    if not changes:
        return row, "same"
    row.confirmed = True
    row.updated_at = datetime.now(UTC)
    record(
        session,
        user_id=user_id,
        channel=channel,
        program=program,
        entity=ENTITY,
        action="edit",
        summary=f"{semester}: changed {_describe(row)}",
        changes=changes,
    )
    return row, "update"


async def patch(
    session: AsyncSession, row: SemesterCourse, program: Program, body, *, user_id: uuid.UUID, channel: str
) -> SemesterCourse:
    data = body.model_dump(exclude_unset=True)
    confirm = data.pop("confirmed", None)
    if "teachers" in data:
        data["teachers"] = clean_teachers(data["teachers"]) or []
    changes = {}
    for attr, value in data.items():
        if attr in ("code", "title"):
            value = _clean(value)
            if attr == "title" and not value:
                continue
        if getattr(row, attr) != value:
            changes[attr] = [getattr(row, attr), value]
            setattr(row, attr, value)
    # Editing a copied course confirms it; `confirmed` sets it either way.
    confirmed = confirm if confirm is not None else (True if changes else row.confirmed)
    if confirmed != row.confirmed:
        changes["confirmed"] = [row.confirmed, confirmed]
        row.confirmed = confirmed
    if not changes:
        return row
    key = course_key(row.code, row.title)
    if key != row.course_key:
        clash = await session.scalar(
            sa.select(SemesterCourse.id).where(
                SemesterCourse.semester == row.semester,
                SemesterCourse.program_id == row.program_id,
                SemesterCourse.course_key == key,
                SemesterCourse.id != row.id,
            )
        )
        if clash:
            raise HTTPException(status.HTTP_409_CONFLICT, "This program's list already has that course")
        row.course_key = key
    row.updated_at = datetime.now(UTC)
    record(
        session,
        user_id=user_id,
        channel=channel,
        program=program,
        entity=ENTITY,
        action="edit",
        summary=f"{row.semester}: changed {_describe(row)}",
        changes=changes,
    )
    return row


async def remove(
    session: AsyncSession, row: SemesterCourse, program: Program, *, user_id: uuid.UUID, channel: str
) -> None:
    record(
        session,
        user_id=user_id,
        channel=channel,
        program=program,
        entity=ENTITY,
        action="delete",
        summary=f"{row.semester}: removed {_describe(row)}",
    )
    await session.delete(row)


async def confirm(
    session: AsyncSession,
    principal: Principal,
    semester: str,
    *,
    program_id: uuid.UUID | None,
    school_id: uuid.UUID | None,
    channel: str,
) -> int:
    """Confirm the courses copied from the previous semester: of one program, or of every program of a School this
    person may change. Returns how many were confirmed."""
    if program_id:
        programs = [await program_for_edit(session, principal, program_id)]
    elif school_id:
        programs = [
            p
            for p in await session.scalars(sa.select(Program).where(Program.school_id == school_id))
            if can_edit(principal, p)
        ]
        if not programs:
            raise forbidden("You cannot change this School's course list")
    else:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "Name a program or a School")
    total = 0
    for program in programs:
        rows = list(
            await session.scalars(
                sa.select(SemesterCourse).where(
                    SemesterCourse.semester == semester,
                    SemesterCourse.program_id == program.id,
                    SemesterCourse.confirmed.is_(False),
                )
            )
        )
        for row in rows:
            row.confirmed = True
            row.updated_at = datetime.now(UTC)
        if rows:
            total += len(rows)
            record(
                session,
                user_id=principal.id,
                channel=channel,
                program=program,
                entity=ENTITY,
                action="edit",
                summary=f"{semester}: confirmed {len(rows)} courses copied from the previous semester",
            )
    return total


async def mine(session: AsyncSession, principal: Principal, semester: str) -> list[out.MyCourse]:
    """The confirmed courses of the semester's list that name this person as a teacher, with their syllabi.

    Only for reading: what a professor may do with a course still comes from Course and the roles."""
    email = (principal.user.email or "").casefold()
    if not email:
        return []
    rows = list(
        await session.scalars(
            sa.select(SemesterCourse)
            .where(
                SemesterCourse.semester == semester,
                SemesterCourse.confirmed.is_(True),
                sa.cast(SemesterCourse.teachers, JSONB).contains([email]),
            )
            .order_by(SemesterCourse.title)
        )
    )
    if not rows:
        return []
    programs = {
        p.id: p
        for p in await session.scalars(sa.select(Program).where(Program.id.in_({r.program_id for r in rows})))
    }
    schools = {
        s.id: s
        for s in await session.scalars(
            sa.select(School).where(School.id.in_({p.school_id for p in programs.values()}))
        )
    }
    folders: dict[uuid.UUID, list[out.MyFolder]] = defaultdict(list)
    for folder in await session.scalars(
        sa.select(UploadFolder)
        .where(UploadFolder.semester == semester, UploadFolder.school_id.in_(schools))
        .order_by(UploadFolder.path)
    ):
        link_ = (
            f"https://drive.google.com/drive/folders/{folder.drive_folder_id}"
            if folder.drive_folder_id
            else None
        )
        folders[folder.school_id].append(out.MyFolder(path=folder.path, link=link_))

    found = await _found(session, semester)
    names = await _names_of(session, {e for r in rows for e in r.teachers or []})
    links: dict[tuple[uuid.UUID, uuid.UUID], bool] = {
        (cid, sid): linked
        for cid, sid, linked in (
            await session.execute(
                sa.select(
                    SemesterCourseLink.semester_course_id,
                    SemesterCourseLink.syllabus_id,
                    SemesterCourseLink.linked,
                ).where(SemesterCourseLink.semester_course_id.in_([r.id for r in rows]))
            )
        ).tuples()
    }
    result = []
    for row in rows:
        program = programs[row.program_id]
        school = schools[program.school_id]
        row_names = _row_names(row)
        syllabi = []
        for f in found:
            word = links.get((row.id, f.id))
            how = "linked" if word else None if word is False else _how(row, row_names, f)
            if how:
                syllabi.append(f.entry(how))
        result.append(
            out.MyCourse(
                id=row.id,
                semester=semester,
                code=row.code,
                title=row.title,
                program_id=program.id,
                program_name=program.name,
                school_id=school.id,
                school_name=school.name,
                intake_mode=school.intake_mode or "drive",
                leads=bool(row.teachers) and row.teachers[0] == email,
                teachers=_teachers(row, names),
                syllabi=syllabi,
                folders=folders.get(school.id, []),
            )
        )
    return result


async def copy_forward(
    session: AsyncSession, source: str, target: str, *, courses: bool, folders: bool, user_id: uuid.UUID
) -> tuple[int, int]:
    """Copy the course lists (with their teachers, to be confirmed) and, if asked, the Drive folders (their names, not
    their links) of the `source` semester into `target`. What `target` already has is kept, so running it again adds
    nothing. Links between syllabi and courses belong to one semester and are never copied. Returns (courses, folders)."""
    n_courses = n_folders = 0
    if courses:
        have = set(
            (
                await session.execute(
                    sa.select(SemesterCourse.program_id, SemesterCourse.course_key).where(
                        SemesterCourse.semester == target
                    )
                )
            ).tuples()
        )
        for r in await session.scalars(sa.select(SemesterCourse).where(SemesterCourse.semester == source)):
            if (r.program_id, r.course_key) in have:
                continue
            session.add(
                SemesterCourse(
                    semester=target,
                    program_id=r.program_id,
                    course_key=r.course_key,
                    code=r.code,
                    title=r.title,
                    names=r.names,
                    credits=r.credits,
                    retake=r.retake,
                    teachers=list(r.teachers or []),
                    confirmed=False,
                    source="copy",
                    created_by=user_id,
                )
            )
            n_courses += 1
    if folders:
        have_f = set(
            (
                await session.execute(
                    sa.select(UploadFolder.school_id, UploadFolder.path).where(
                        UploadFolder.semester == target
                    )
                )
            ).tuples()
        )
        for f in await session.scalars(sa.select(UploadFolder).where(UploadFolder.semester == source)):
            path = f.path.replace(source, target)
            if (f.school_id, path) in have_f:
                continue
            # The name only, never the Drive link: the old folder holds last semester's files, which a sync would
            # read into this semester. The School pastes the new folder's link.
            session.add(
                UploadFolder(
                    school_id=f.school_id,
                    path=path,
                    semester=target,
                    drive_folder_id=None,
                    status=FolderStatus.not_started,
                )
            )
            n_folders += 1
    await session.flush()
    return n_courses, n_folders


async def link(
    session: AsyncSession,
    row: SemesterCourse,
    program: Program,
    syllabus_id: uuid.UUID,
    linked: bool | None,
    *,
    user_id: uuid.UUID,
    channel: str,
) -> None:
    """A person's word that a syllabus is (or is not) this course; None forgets it, and matching decides again."""
    syllabus = await session.get(Syllabus, syllabus_id)
    if syllabus is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Syllabus not found")
    if syllabus.semester != row.semester:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "The syllabus is of another semester")
    current = await session.get(SemesterCourseLink, (row.id, syllabus_id))
    if linked is None:
        if current is not None:
            await session.delete(current)
    elif current is None:
        session.add(
            SemesterCourseLink(
                semester_course_id=row.id, syllabus_id=syllabus_id, linked=linked, user_id=user_id
            )
        )
    else:
        current.linked, current.user_id = linked, user_id
    word = {True: "linked a syllabus to", False: "said a syllabus is not", None: "undid a link to"}[linked]
    record(
        session,
        user_id=user_id,
        channel=channel,
        program=program,
        entity=ENTITY,
        action="link" if linked else "unlink",
        summary=f"{row.semester}: {word} {_describe(row)}",
        changes={"syllabus_id": str(syllabus_id)},
    )


# ---------------------------------------------------------------- a file


_COLUMNS = {
    "program": {
        "program",
        "программа",
        "оп",
        "op",
        "бағдарлама",
        "білім беру бағдарламасы",
        "образовательная программа",
    },
    "code": {"code", "код", "course code", "код дисциплины", "пән коды"},
    "title": {
        "title",
        "name",
        "course",
        "название",
        "наименование",
        "дисциплина",
        "атауы",
        "пән",
        "пән атауы",
    },
    "credits": {"credits", "credit", "кредиты", "кредит", "ects"},
    "retake": {"retake", "ретейк", "повтор", "повторный", "қайта"},
    "teacher": {
        "teacher",
        "teachers",
        "lecturer",
        "instructor",
        "email",
        "e-mail",
        "преподаватель",
        "преподаватели",
        "лектор",
        "оқытушы",
        "оқытушылар",
    },
}
_YES = {"1", "yes", "y", "true", "да", "д", "иә", "+", "x", "х", "retake", "ретейк"}


def _column(name: str) -> str | None:
    key = re.sub(r"\s+", " ", name.strip().strip("﻿").casefold())
    return next((col for col, names in _COLUMNS.items() if key in names), None)


def parse(text: str) -> tuple[list[dict], str | None]:
    """The rows of a CSV or tab-separated file as dicts with `line`; or an error about the whole file."""
    text = text.lstrip("﻿")
    first = text.split("\n", 1)[0]
    delimiter = max(("\t", ";", ","), key=first.count)
    reader = csv.reader(io.StringIO(text), delimiter=delimiter)
    try:
        header = next(reader)
    except StopIteration:
        return [], "The file is empty"
    columns = [_column(h) for h in header]
    if "title" not in columns:
        return [], "The first row must name the columns, with at least a title (название) column"
    rows = []
    for number, cells in enumerate(reader, start=2):
        if not any(c.strip() for c in cells):
            continue
        row = {"line": number}
        for col, cell in zip(columns, cells, strict=False):
            if col:
                row[col] = cell.strip()
        rows.append(row)
    return rows, None


def _credits(text: str | None) -> tuple[float | None, bool]:
    if not text:
        return None, True
    try:
        value = float(text.replace(",", "."))
    except ValueError:
        return None, False
    return value, 0 <= value <= 60


async def file_preview(
    session: AsyncSession, principal: Principal, school_id: uuid.UUID, semester: str, text: str
) -> tuple[out.FilePreview, dict]:
    """What loading the file would do; also the planned changes, for apply."""
    rows, error = parse(text)
    if error:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, error)
    programs = list(await session.scalars(sa.select(Program).where(Program.school_id == school_id)))
    by_code = {normalize_code(p.code): p for p in programs if p.code}
    by_name = {normalize_name(p.name): p for p in programs}
    real = [p for p in programs if p.code] or programs
    preview = out.FilePreview()
    plan: dict = {"rows": [], "remove": []}
    existing: dict[uuid.UUID, dict[str, SemesterCourse]] = {}
    seen: set[tuple[uuid.UUID, str]] = set()
    for raw in rows:
        name = raw.get("program", "")
        item = out.FileRow(
            line=raw["line"],
            program=name,
            code=_clean(raw.get("code")),
            title=_clean(raw.get("title")),
            action="error",
        )
        item.retake = (raw.get("retake") or "").strip().casefold() in _YES
        item.credits, ok = _credits(raw.get("credits"))
        bad_teacher: list[str] = []
        if "teacher" in raw:  # the file has the column; an empty cell means nobody is named
            item.teachers, bad_teacher = emails(raw["teacher"])
        program = (
            by_code.get(normalize_code(name)) or by_name.get(normalize_name(name))
            if name
            else (real[0] if len(real) == 1 else None)
        )
        if program is None:
            item.error = "unknown program" if name else "no program"
        elif not item.title:
            item.error = "no title"
        elif not ok:
            item.error = "credits"
        elif bad_teacher:
            item.error = "teacher"
        elif not can_edit(principal, program):
            item.error = "not your program"
        if item.error:
            preview.rows.append(item)
            preview.errors += 1
            continue
        item.program_id = program.id
        if program.id not in existing:
            existing[program.id] = {
                r.course_key: r
                for r in await session.scalars(
                    sa.select(SemesterCourse).where(
                        SemesterCourse.semester == semester, SemesterCourse.program_id == program.id
                    )
                )
            }
        key = course_key(item.code, item.title)
        if (program.id, key) in seen:
            item.error = "repeated"
            preview.rows.append(item)
            preview.errors += 1
            continue
        seen.add((program.id, key))
        current = existing[program.id].get(key)
        if current is None:
            item.action = "add"
            preview.added += 1
        elif (
            current.confirmed
            and (current.code, current.title, current.credits, current.retake)
            == (
                item.code,
                item.title,
                item.credits,
                item.retake,
            )
            and (item.teachers is None or item.teachers == (current.teachers or []))
        ):
            item.action = "same"
            preview.same += 1
        else:
            item.action = "update"
            preview.updated += 1
        preview.rows.append(item)
        plan["rows"].append((program, item))
    for pid, current in existing.items():
        for key, row in current.items():
            if (pid, key) not in seen:
                preview.removed.append(
                    out.FileRemoved(id=row.id, program_id=pid, code=row.code, title=row.title)
                )
                plan["remove"].append(row)
    return preview, plan


async def file_apply(
    session: AsyncSession,
    principal: Principal,
    school_id: uuid.UUID,
    semester: str,
    text: str,
    *,
    channel: str,
) -> out.FilePreview:
    preview, plan = await file_preview(session, principal, school_id, semester, text)
    programs = {}
    for program, item in plan["rows"]:
        programs[program.id] = program
        if item.action != "same":
            await upsert(
                session,
                program,
                semester,
                code=item.code,
                title=item.title or "",
                names=None,
                credits=item.credits,
                retake=item.retake,
                source="file",
                teachers=item.teachers,
                user_id=principal.id,
                channel=channel,
            )
    for row in plan["remove"]:
        await remove(session, row, programs[row.program_id], user_id=principal.id, channel=channel)
    return preview


# ---------------------------------------------------------------- a draft from the study plans


async def draft_sources(session: AsyncSession, programs: list[Program]) -> dict[uuid.UUID, str]:
    """For each program, where `plan_draft` takes its courses from: "plan", "passport", or nothing (left out)."""
    planned = (
        (
            await session.execute(
                sa.select(StudyPlan.program_id, StudyPlan.program_code).where(
                    StudyPlan.status == PlanStatus.active, StudyPlan.intake_year.is_not(None)
                )
            )
        )
        .tuples()
        .all()
    )
    passports = (
        (
            await session.execute(
                sa.select(ProgramPassport.program_id, ProgramPassport.code).where(ProgramPassport.is_current)
            )
        )
        .tuples()
        .all()
    )

    def index(pairs) -> tuple[set, set]:
        return {pid for pid, _ in pairs if pid}, {normalize_code(code) for _, code in pairs if code}

    plan_ids, plan_codes = index(planned)
    passport_ids, passport_codes = index(passports)
    sources = {}
    for p in programs:
        code = normalize_code(p.code) if p.code else None
        if p.id in plan_ids or (code and code in plan_codes):
            sources[p.id] = "plan"
        elif p.id in passport_ids or (code and code in passport_codes):
            sources[p.id] = "passport"
    return sources


async def _have(session: AsyncSession, program: Program, semester: str) -> set[str]:
    return set(
        await session.scalars(
            sa.select(SemesterCourse.course_key).where(
                SemesterCourse.semester == semester, SemesterCourse.program_id == program.id
            )
        )
    )


# A matrix row that heads a group of disciplines rather than naming one ("Трек ...", "Научно-педагогический блок").
_GROUP_ROW = re.compile(r"^(трек|track)\b|\b(блок|block|модуль|module|компонент|component)\b", re.IGNORECASE)
_EDGE_NUMBERS = re.compile(r"^[\W\d_]*\d+\s+|\s+\d+\W*$")
_QUOTES = ' "\u201d\u201c\u00ab\u00bb'


def _passport_names(text: str) -> dict[str, str]:
    """kk/ru/en names from a matrix row's text, "6 Кукыктык.../ Методология правового анализа/ Legal Analysis 5":
    the row number before and the credits after are dropped. Only for a row the site's disciplines do not match."""
    parts = [p.strip(_QUOTES) for p in text.split("/")]
    if len(parts) >= 3:
        names = {"kk": parts[0], "ru": parts[1], "en": "/".join(parts[2:])}
    else:
        names = {"ru": " / ".join(parts)}
    return {k: _EDGE_NUMBERS.sub("", v).strip(_QUOTES) for k, v in names.items() if v}


async def _passport_draft(session: AsyncSession, program: Program, semester: str) -> out.PlanDraft | None:
    """All the disciplines of the program's current passport, for a program with no study plan. A passport has no
    years or terms, so nothing marks which are taught this semester."""
    conditions = [ProgramPassport.program_id == program.id]
    if program.code:
        conditions.append(ProgramPassport.code == normalize_code(program.code))
    passport = await session.scalar(
        sa.select(ProgramPassport)
        .where(ProgramPassport.is_current, sa.or_(*conditions))
        .order_by((ProgramPassport.program_id == program.id).desc(), ProgramPassport.year.desc())
        .limit(1)
    )
    if passport is None:
        return None
    # A row matched to the site's discipline takes its names from there: the row's own text is a scan's, with OCR noise.
    ids = [d.program_discipline_id for d in passport.disciplines if d.program_discipline_id]
    site = {
        d.id: d
        for d in await session.scalars(sa.select(ProgramDiscipline).where(ProgramDiscipline.id.in_(ids)))
    }
    have = await _have(session, program, semester)
    draft = out.PlanDraft(
        program_id=program.id,
        semester=semester,
        supported=True,
        source="passport",
        passport_year=passport.year,
    )
    seen: set[str] = set()
    for row in passport.disciplines:
        matched = site.get(row.program_discipline_id) if row.program_discipline_id else None
        names = {k: v.strip() for k, v in (matched.name or {}).items() if v and v.strip()} if matched else {}
        if not names:
            names = _passport_names(row.text)
            if any(_GROUP_ROW.search(v) for v in names.values()):
                continue
        title = names.get("ru") or next(iter(names.values()), "")
        if len(title) < 3:
            continue
        key = course_key(None, title)
        if key in seen:
            continue
        seen.add(key)
        draft.courses.append(
            out.PlanDraftCourse(code=None, title=title, names=names, credits=None, in_list=key in have)
        )
    return draft


async def _all_terms_draft(
    session: AsyncSession,
    program: Program,
    semester: str,
    plans: list[StudyPlan],
    term_of: tuple[int, int] | None = None,
) -> out.PlanDraft:
    """Every course of the program's study plans, by year and term, for a semester whose name does not tell which
    term it is (a test semester, a summer one), or when the School asks for them all. A course in several plans is
    offered once, as the latest plan has it. With a known term, the courses of this semester are marked."""
    have = await _have(session, program, semester)
    draft = out.PlanDraft(program_id=program.id, semester=semester, supported=True, all_terms=True)
    seen: dict[str, out.PlanDraftCourse] = {}
    for plan in sorted(plans, key=lambda p: -(p.intake_year or 0)):
        now = (term_of[0] - (plan.intake_year or 0) + 1, term_of[1]) if term_of else None
        for c in plan.courses:
            if c.year is None and not c.elective_group:
                continue
            key = course_key(c.code, c.title)
            this_term = now == (c.year, c.term)
            # The latest plan's version, unless an older plan has the course in this very semester: that one is
            # shown, so a course taught now is marked even when a later intake moved it to another term.
            if key in seen and not (this_term and not seen[key].this_term):
                continue
            seen[key] = out.PlanDraftCourse(
                code=c.code,
                title=c.title or c.code or "",
                names=c.names or {},
                credits=c.credits,
                elective_group=c.elective_group,
                intake_year=plan.intake_year,
                year=c.year,
                term=c.term,
                this_term=this_term,
                in_list=key in have,
            )
    draft.courses = list(seen.values())
    draft.courses.sort(key=lambda c: (c.year is None, c.year or 0, c.term or 0, c.elective_group or ""))
    return draft


async def plan_draft(
    session: AsyncSession, program: Program, semester: str, *, all_terms: bool = False
) -> out.PlanDraft:
    """The program's courses of this semester in its active study plans; with no study plan, its passport's."""
    draft = out.PlanDraft(program_id=program.id, semester=semester, supported=False)
    term_of = academic_term(semester)
    conditions = [StudyPlan.program_id == program.id]
    if program.code:
        conditions.append(StudyPlan.program_code == normalize_code(program.code))
    plans = list(
        (
            await session.scalars(
                sa.select(StudyPlan).where(
                    StudyPlan.status == PlanStatus.active,
                    StudyPlan.intake_year.is_not(None),
                    sa.or_(*conditions),
                )
            )
        ).unique()
    )
    if not plans and (passport := await _passport_draft(session, program, semester)):
        return passport
    if term_of is None:
        return await _all_terms_draft(session, program, semester, plans) if plans else draft
    if all_terms and plans:
        return await _all_terms_draft(session, program, semester, plans, term_of)
    draft.supported = True
    start, term = term_of
    draft.first_year_missing = bool(plans) and not any(p.intake_year == start for p in plans)
    have = await _have(session, program, semester)
    seen: set[str] = set()
    pooled_seen: set[str] = set()
    undated: list[out.PlanDraftCourse] = []
    for plan in sorted(plans, key=lambda p: -(p.intake_year or 0)):
        year = start - (plan.intake_year or 0) + 1
        if not 1 <= year <= YEARS:
            continue
        for c in plan.courses:
            # An elective the plan lists with no year or term may be one of this semester's: offered, not ticked.
            pooled = c.year is None and bool(c.elective_group)
            if not pooled and (c.year != year or c.term != term):
                continue
            key = course_key(c.code, c.title)
            if key in (pooled_seen if pooled else seen):
                continue
            (pooled_seen if pooled else seen).add(key)
            (undated if pooled else draft.courses).append(
                out.PlanDraftCourse(
                    code=c.code,
                    title=c.title or c.code or "",
                    names=c.names or {},
                    credits=c.credits,
                    elective_group=c.elective_group,
                    intake_year=plan.intake_year or 0,
                    year=None if pooled else year,
                    this_term=not pooled,
                    in_list=key in have,
                )
            )
    # A course already offered for the semester is not offered again among them.
    draft.courses += [u for u in undated if course_key(u.code, u.title) not in seen]
    return draft
