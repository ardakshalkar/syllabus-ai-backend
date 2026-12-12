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
from typing import Any

import sqlalchemy as sa
from fastapi import HTTPException, status
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import raiseload

from app.auth.rbac import Principal, forbidden, manages_school
from app.enums import Role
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


# The header table is a syllabus's first table, within its first couple of thousand characters in every
# syllabus seen; more than that is never read, so the semester's whole documents are not fetched for it.
HEADER_TEXT_CHARS = 8000


async def _header_text(version_ids: list[uuid.UUID]) -> dict[uuid.UUID, str]:
    """The beginning of each version's extracted text, where `syllabus_header` looks.

    The course list and the Syllabus collection screen read this for every syllabus of the semester, so
    loading whole extracted documents (sections, outcomes, weeks: ~65 KB each) made them slow to open."""
    from app.documents import ExtractedDocument

    if not version_ids:
        return {}
    pipeline: list[dict[str, Any]] = [
        {"$match": {"version_id": {"$in": version_ids}}},
        {
            "$project": {
                "_id": 0,
                "version_id": 1,
                "text": {"$substrCP": [{"$ifNull": ["$content.raw_text", ""]}, 0, HEADER_TEXT_CHARS]},
            }
        },
    ]
    collection = ExtractedDocument.get_pymongo_collection()
    return {d["version_id"]: d["text"] async for d in await collection.aggregate(pipeline)}


async def _found(
    session: AsyncSession, semester: str, *, headers: bool = True, syllabus_ids: list[uuid.UUID] | None = None
) -> list[Found]:
    """`headers`: read each syllabus's header table (from Mongo); not needed while the semester has no list.
    `syllabus_ids`: only these syllabi."""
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
                *([Syllabus.id.in_(syllabus_ids)] if syllabus_ids is not None else []),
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
    text = await _header_text(versions)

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


_LANGS = ("kk", "ru", "en")


def as_teachers(addresses: list[str], lang: str | None = None, *, lead_first: bool = True) -> list[dict]:
    """Stored teachers from plain addresses: the first leads (when `lead_first`)."""
    return [{"email": e, "lang": lang, "lead": lead_first and i == 0} for i, e in enumerate(addresses)]


def teacher_list(value) -> list[dict]:
    """A row's stored teachers, leads first; also reads the old form (a list of addresses, the first leading)."""
    items = list(value or [])
    if items and isinstance(items[0], str):
        return as_teachers(items)
    return sorted((dict(t) for t in items if t.get("email")), key=lambda t: not t.get("lead"))


def teacher_emails(value) -> list[str]:
    return list(dict.fromkeys(t["email"] for t in teacher_list(value)))


def clean_teachers(values) -> list[dict] | None:
    """For an API body: addresses (the first leads) or {email, lang, lead}. None stays None (leave them as they
    are); an address that is not one, or a language other than kk/ru/en, is a 422. The same address may teach two
    streams; each (address, stream) is kept once."""
    if values is None:
        return None
    if all(isinstance(v, str) for v in values):
        good, bad = emails(values)
        if bad:
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, f"Not an email address: {bad[0]}")
        return as_teachers(good)
    result: list[dict] = []
    seen: set[tuple[str, str | None]] = set()
    for v in values:
        raw = {"email": v} if isinstance(v, str) else (v if isinstance(v, dict) else v.model_dump())
        good, bad = emails(raw.get("email"))
        if bad or len(good) != 1:
            raise HTTPException(
                status.HTTP_422_UNPROCESSABLE_CONTENT, f"Not an email address: {raw.get('email')}"
            )
        lang = raw.get("lang") or None
        if lang is not None and lang not in _LANGS:
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, f"Not a stream language: {lang}")
        if (good[0], lang) in seen:
            continue
        seen.add((good[0], lang))
        result.append({"email": good[0], "lang": lang, "lead": bool(raw.get("lead"))})
    return sorted(result, key=lambda t: not t["lead"])


def teachers_change(values, stored) -> list[dict] | None:
    """The teachers to save from an API body, or None when they are what is stored (so a form that always sends
    them changes nothing, and asks for no right to assign). Plain addresses that are the stored ones keep their
    streams and leads."""
    if values is None:
        return None
    new = clean_teachers(values) or []
    if all(isinstance(v, str) for v in values) and [t["email"] for t in new] == teacher_emails(stored):
        return None
    return None if new == teacher_list(stored) else new


def can_assign(principal: Principal, school_id: uuid.UUID | None) -> bool:
    """Teachers are assigned by the administrator of the School that teaches the course (and administrators)."""
    if principal.has(Role.admin):
        return True
    return principal.has(Role.school_admin) and school_id is not None and school_id in principal.school_ids


def ensure_can_assign(principal: Principal, school_id: uuid.UUID | None) -> None:
    if not can_assign(principal, school_id):
        raise forbidden(
            "Only the administrator of the School that teaches the course can assign its teachers"
        )


def teaching_school(row: SemesterCourse, program: Program) -> uuid.UUID:
    return row.teaching_school_id or program.school_id


async def group_rows(session: AsyncSession, row: SemesterCourse, program: Program) -> list[SemesterCourse]:
    """The rows of the same course in every program of the semester: same key, same teaching School."""
    school = teaching_school(row, program)
    return list(
        await session.scalars(
            sa.select(SemesterCourse)
            .join(Program, Program.id == SemesterCourse.program_id)
            .where(
                SemesterCourse.semester == row.semester,
                SemesterCourse.course_key == row.course_key,
                sa.func.coalesce(SemesterCourse.teaching_school_id, Program.school_id) == school,
            )
        )
    )


async def set_teachers(
    session: AsyncSession,
    row: SemesterCourse,
    program: Program,
    teachers: list[dict],
    *,
    user_id: uuid.UUID,
    channel: str,
) -> int:
    """Save the teachers of a course to all its rows (one per program). The caller checked `can_assign`. A change
    confirms `row` (not the other programs' rows). Returns how many rows changed."""
    changed = 0
    programs = {program.id: program}
    for r in await group_rows(session, row, program):
        if teacher_list(r.teachers) == teachers:
            continue
        before = teacher_emails(r.teachers)
        r.teachers = teachers
        if r.id == row.id:  # another program's copied row stays for its School to confirm
            r.confirmed = True
        r.updated_at = datetime.now(UTC)
        changed += 1
        if r.program_id not in programs:
            programs[r.program_id] = await session.get(Program, r.program_id)
        record(
            session,
            user_id=user_id,
            channel=channel,
            program=programs[r.program_id],
            entity=ENTITY,
            action="edit",
            summary=f"{r.semester}: changed the teachers of {_describe(r)}",
            changes={"teachers": [before, [t["email"] for t in teachers]]},
        )
    return changed


async def _names_of(session: AsyncSession, addresses: set[str]) -> dict[str, str]:
    """The account name for each address that has an account."""
    if not addresses:
        return {}
    rows = await session.execute(
        sa.select(sa.func.lower(User.email), User.name).where(sa.func.lower(User.email).in_(addresses))
    )
    return {email: name for email, name in rows.tuples()}


def _teachers(value, names: dict[str, str]) -> list[out.ListTeacher]:
    return [
        out.ListTeacher(
            email=t["email"], name=names.get(t["email"]), lang=t.get("lang"), lead=bool(t.get("lead"))
        )
        for t in teacher_list(value)
    ]


def _all_emails(rows) -> set[str]:
    return {e for r in rows for e in teacher_emails(r.teachers)}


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
    *,
    assign: bool = False,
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
        teachers=_teachers(row.teachers, names),
        teaching_school_id=row.teaching_school_id,
        can_assign=assign,
        confirmed=row.confirmed,
        added_by=(adders or {}).get(row.created_by) if row.created_by else None,
        added_at=row.__dict__.get("created_at"),  # not loaded on a row just added: no lazy load here
        syllabi=syllabi or [],
    )


async def course_out_one(
    session: AsyncSession, row: SemesterCourse, principal: Principal | None = None
) -> out.ListCourse:
    program = await session.get(Program, row.program_id)
    return course_out(
        row,
        await _names_of(session, _all_emails([row])),
        adders=await _adders(session, [row]),
        assign=bool(principal and program and can_assign(principal, teaching_school(row, program))),
    )


async def teaches_listed(session: AsyncSession, email: str) -> bool:
    """Whether some course list names this address as a teacher (so its owner may get an account on sign-in)."""
    email = email.casefold()
    found = await session.scalar(
        sa.select(SemesterCourse.id)
        .where(sa.cast(SemesterCourse.teachers, JSONB).contains([{"email": email}]))
        .limit(1)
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
    # Only the programs' own columns: their outcomes, disciplines and passports load eagerly by default,
    # thousands of rows a list never shows, and they made the Syllabus collection screen slow to open.
    for p in await session.scalars(
        sa.select(Program)
        .where(Program.school_id.in_([s.id for s in schools]))
        .options(raiseload(Program.outcomes), raiseload(Program.disciplines), raiseload(Program.passports))
    ):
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
    teacher_names = await _names_of(session, _all_emails(rows))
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
                courses=[
                    course_out(
                        r,
                        teacher_names,
                        matched.get(r.id, []),
                        adders,
                        assign=can_assign(principal, r.teaching_school_id or p.school_id),
                    )
                    for r in prog_rows
                ],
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
    teachers: list[dict] | None = None,
    teaching_school_id: uuid.UUID | None = None,
) -> tuple[SemesterCourse, str]:
    """Add a course to the program's list, or update the one with the same code (or title). Returns (row, action).
    `teachers` None leaves a course's teachers as they are; the caller checked who may set them. A new course that
    another program already lists (same key, same teaching School) takes that course's teachers. A person's change
    also confirms a copied course."""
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
            teaching_school_id=(
                teaching_school_id if teaching_school_id and teaching_school_id != program.school_id else None
            ),
            confirmed=True,
            created_by=user_id,
        )
        session.add(row)
        await session.flush()
        if teachers:
            await set_teachers(session, row, program, teachers, user_id=user_id, channel=channel)
        else:
            siblings = [r for r in await group_rows(session, row, program) if r.id != row.id and r.teachers]
            if siblings:
                row.teachers = teacher_list(siblings[0].teachers)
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
    for attr, value in fields:
        if getattr(row, attr) != value:
            changes[attr] = [getattr(row, attr), value]
            setattr(row, attr, value)
    if names and row.names != names:
        row.names = names
    if teachers is not None and teacher_list(row.teachers) != teachers:
        await set_teachers(session, row, program, teachers, user_id=user_id, channel=channel)
        if not changes:
            return row, "update"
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
    session: AsyncSession,
    row: SemesterCourse,
    program: Program,
    body,
    *,
    principal: Principal,
    channel: str,
) -> SemesterCourse:
    """`teachers` are saved to every program's row of the course, by the teaching School's administrator only."""
    user_id = principal.id
    data = body.model_dump(exclude_unset=True)
    confirm = data.pop("confirmed", None)
    teachers = teachers_change(body.teachers, row.teachers) if "teachers" in data else None
    data.pop("teachers", None)
    if teachers is not None:
        ensure_can_assign(principal, teaching_school(row, program))
    if "teaching_school_id" in data and data["teaching_school_id"] == program.school_id:
        data["teaching_school_id"] = None
    changes = {}
    for attr, value in data.items():
        if attr in ("code", "title"):
            value = _clean(value)
            if attr == "title" and not value:
                continue
        if getattr(row, attr) != value:
            old = getattr(row, attr)
            changes[attr] = [str(old), str(value)] if attr == "teaching_school_id" else [old, value]
            setattr(row, attr, value)
    if teachers is not None:
        await set_teachers(session, row, program, teachers, user_id=user_id, channel=channel)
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
                sa.cast(SemesterCourse.teachers, JSONB).contains([{"email": email}]),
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
    names = await _names_of(session, _all_emails(rows))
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
                leads=any(t["email"] == email and t.get("lead") for t in teacher_list(row.teachers)),
                teachers=_teachers(row.teachers, names),
                syllabi=syllabi,
                folders=folders.get(school.id, []),
            )
        )
    return result


async def copy_forward(session: AsyncSession, source: str, target: str, *, user_id: uuid.UUID) -> int:
    """Copy the course lists (with their teachers, to be confirmed) of the `source` semester into `target`. What
    `target` already has is kept, so running it again adds nothing. Links between syllabi and courses belong to one
    semester and are never copied. Drive folders are not copied either: each semester a School adds its new folder,
    and a copied name without a link only looked like a broken folder. Returns the number of courses copied."""
    n_courses = 0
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
                teachers=teacher_list(r.teachers),
                teaching_school_id=r.teaching_school_id,
                confirmed=False,
                source="copy",
                created_by=user_id,
            )
        )
        n_courses += 1
    await session.flush()
    return n_courses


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
        school = (current.teaching_school_id if current else None) or program.school_id
        if item.teachers is not None and not can_assign(principal, school):
            item.teachers = None
            item.warning = "teachers ignored"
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
            and (item.teachers is None or item.teachers == teacher_emails(current.teachers))
        ):
            item.action = "same"
            preview.same += 1
        else:
            item.action = "update"
            preview.updated += 1
        preview.rows.append(item)
        # The same addresses as now: keep their streams and leads as they are.
        keep = current is not None and item.teachers == teacher_emails(current.teachers)
        plan["rows"].append((program, item, keep))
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
    for program, item, keep in plan["rows"]:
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
                teachers=as_teachers(item.teachers) if item.teachers is not None and not keep else None,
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


# ---------------------------------------------------------------- who teaches: search, the teaching School, a load file


def _program_ref(p: Program, schools: dict[uuid.UUID, School]) -> out.CourseProgramRef:
    school = schools.get(p.school_id)
    return out.CourseProgramRef(
        program_id=p.id,
        code=p.code,
        name=p.name,
        school_id=p.school_id,
        school_name=school.name if school else "",
    )


async def _context(session: AsyncSession, rows: list[SemesterCourse]):
    """The programs of these rows, and every School they or their teaching Schools belong to."""
    programs = {
        p.id: p
        for p in await session.scalars(sa.select(Program).where(Program.id.in_({r.program_id for r in rows})))
    }
    school_ids = {p.school_id for p in programs.values()} | {
        r.teaching_school_id for r in rows if r.teaching_school_id
    }
    schools = {s.id: s for s in await session.scalars(sa.select(School).where(School.id.in_(school_ids)))}
    return programs, schools


def _grouped(rows: list[SemesterCourse], programs: dict[uuid.UUID, Program]):
    """Rows by course: (key, teaching School) -> its rows, in the order first seen."""
    groups: dict[tuple[str, uuid.UUID], list[SemesterCourse]] = {}
    for r in rows:
        groups.setdefault((r.course_key, teaching_school(r, programs[r.program_id])), []).append(r)
    return groups


async def search(
    session: AsyncSession, semester: str, q: str, *, program_id: uuid.UUID | None = None, limit: int = 20
) -> list[out.SearchHit]:
    """Courses other programs list this semester whose code or a name holds `q`, one hit per course (key and
    teaching School), to add to `program_id` with the same code, title and teaching School. A course the program
    already lists is left out."""
    q = re.sub(r"\s+", " ", q).strip()
    if len(q) < 2:
        return []
    like = f"%{q}%"
    query = (
        sa.select(SemesterCourse)
        .where(
            SemesterCourse.semester == semester,
            sa.or_(
                SemesterCourse.code.ilike(like),
                SemesterCourse.title.ilike(like),
                sa.cast(SemesterCourse.names, sa.Text).ilike(like),
            ),
        )
        .order_by(SemesterCourse.code.nulls_last(), SemesterCourse.title)
        .limit(500)
    )
    if program_id:
        have = set(
            await session.scalars(
                sa.select(SemesterCourse.course_key).where(
                    SemesterCourse.semester == semester, SemesterCourse.program_id == program_id
                )
            )
        )
        query = query.where(SemesterCourse.program_id != program_id)
    else:
        have = set()
    rows = [r for r in await session.scalars(query) if r.course_key not in have]
    if not rows:
        return []
    programs, schools = await _context(session, rows)
    names = await _names_of(session, _all_emails(rows))
    hits = []
    for (_, school_id), group in list(_grouped(rows, programs).items())[:limit]:
        first = next((r for r in group if r.teachers), group[0])
        hits.append(
            out.SearchHit(
                code=first.code,
                title=first.title,
                names=first.names or {},
                credits=first.credits,
                teaching_school_id=school_id,
                teaching_school_name=schools[school_id].name if school_id in schools else "",
                programs=[_program_ref(programs[r.program_id], schools) for r in group],
                teachers=_teachers(first.teachers, names),
            )
        )
    return hits


def _matches(
    rows, found: list[Found], links: dict[tuple[uuid.UUID, uuid.UUID], bool]
) -> dict[uuid.UUID, set]:
    """Row id -> the ids of the syllabi that are its course (a person's word first, then code, title, name)."""
    result: dict[uuid.UUID, set] = defaultdict(set)
    for row in rows:
        names = _row_names(row)
        for f in found:
            word = links.get((row.id, f.id))
            if word or (word is not False and _how(row, names, f)):
                result[row.id].add(f.id)
    return result


async def _links(session: AsyncSession, row_ids: list[uuid.UUID]) -> dict[tuple[uuid.UUID, uuid.UUID], bool]:
    if not row_ids:
        return {}
    found = await session.execute(
        sa.select(
            SemesterCourseLink.semester_course_id,
            SemesterCourseLink.syllabus_id,
            SemesterCourseLink.linked,
        ).where(SemesterCourseLink.semester_course_id.in_(row_ids))
    )
    return {(cid, sid): linked for cid, sid, linked in found.tuples()}


async def _taught_rows(session: AsyncSession, semester: str, school_id: uuid.UUID) -> list[SemesterCourse]:
    return list(
        await session.scalars(
            sa.select(SemesterCourse)
            .join(Program, Program.id == SemesterCourse.program_id)
            .where(
                SemesterCourse.semester == semester,
                sa.func.coalesce(SemesterCourse.teaching_school_id, Program.school_id) == school_id,
            )
            .order_by(SemesterCourse.retake, SemesterCourse.code.nulls_last(), SemesterCourse.title)
        )
    )


async def teaching(
    session: AsyncSession, principal: Principal, semester: str, school_id: uuid.UUID
) -> out.TeachingOut:
    """The courses a School teaches this semester, one per course however many programs (of any School) list it,
    with their teachers: where the School's administrator assigns them. Courses with nobody come first."""
    visible = await visible_schools(session, principal)
    if visible is not None and school_id not in visible:
        raise forbidden("You can see the courses of your own School only")
    result = out.TeachingOut(semester=semester, school_id=school_id)
    rows = await _taught_rows(session, semester, school_id)
    if not rows:
        return result
    programs, schools = await _context(session, rows)
    names = await _names_of(session, _all_emails(rows))
    matched = _matches(rows, await _found(session, semester), await _links(session, [r.id for r in rows]))
    assign = can_assign(principal, school_id)
    for group in _grouped(rows, programs).values():
        first = next((r for r in group if r.teachers), group[0])
        result.courses.append(
            out.TeachingCourse(
                course_ids=[r.id for r in group],
                code=first.code,
                title=first.title,
                credits=first.credits,
                programs=[_program_ref(programs[r.program_id], schools) for r in group],
                teachers=_teachers(first.teachers, names),
                confirmed=all(r.confirmed for r in group),
                syllabi=len(set().union(*(matched.get(r.id, set()) for r in group))),
                can_assign=assign,
            )
        )
    result.courses.sort(key=lambda c: (bool(c.teachers), c.code or "", c.title))
    result.assigned = sum(1 for c in result.courses if c.teachers)
    return result


async def listed_teachers(session: AsyncSession, syllabus: Syllabus) -> list[str]:
    """The addresses the semester's list names as teachers of this syllabus's course (confirmed rows only): they
    may submit it. Empty when the list names nobody for it."""
    rows = [
        r
        for r in await session.scalars(
            sa.select(SemesterCourse).where(
                SemesterCourse.semester == syllabus.semester, SemesterCourse.confirmed.is_(True)
            )
        )
        if r.teachers
    ]
    if not rows:
        return []
    found = await _found(session, syllabus.semester, syllabus_ids=[syllabus.id])
    if not found:
        return []
    # Only a course of the syllabus's own programs, unless a person linked the syllabus to it: a course of the same
    # title in another School's program does not make its teachers this one's.
    links = await _links(session, [r.id for r in rows])
    f = found[0]
    rows = [r for r in rows if links.get((r.id, f.id)) or r.program_id in f.program_ids]
    matched = _matches(rows, found, links)
    return list(dict.fromkeys(e for r in rows if matched.get(r.id) for e in teacher_emails(r.teachers)))


_LOAD_COLUMNS = {
    "code": _COLUMNS["code"],
    "title": _COLUMNS["title"],
    "teacher": _COLUMNS["teacher"],
    "lang": {"lang", "language", "stream", "язык", "язык обучения", "поток", "тіл", "оқыту тілі"},
    "lead": {"lead", "ведущий", "жетекші"},
}
_LANG_WORDS = {
    "kk": {"kk", "kz", "kaz", "каз", "қаз", "казахский", "қазақ", "қазақша", "kazakh"},
    "ru": {"ru", "rus", "рус", "русский", "орыс", "russian"},
    "en": {"en", "eng", "англ", "английский", "ағылшын", "english"},
}


def stream_lang(text: str | None) -> tuple[str | None, bool]:
    """kk / ru / en from a cell; (None, True) for an empty one, (None, False) for a word it does not know."""
    word = (text or "").strip().strip(".").casefold()
    if not word:
        return None, True
    for lang, words in _LANG_WORDS.items():
        if word in words:
            return lang, True
    return None, False


def parse_load(text: str) -> tuple[list[dict], str | None]:
    """The rows of a teaching load file (CSV or tab-separated) as dicts with `line`; or an error about the file."""
    text = text.lstrip("﻿")
    first = text.split("\n", 1)[0]
    delimiter = max(("\t", ";", ","), key=first.count)
    reader = csv.reader(io.StringIO(text), delimiter=delimiter)
    try:
        header = next(reader)
    except StopIteration:
        return [], "The file is empty"
    columns = []
    for h in header:
        key = re.sub(r"\s+", " ", h.strip().strip("﻿").casefold())
        columns.append(next((c for c, names in _LOAD_COLUMNS.items() if key in names), None))
    if "teacher" not in columns or not ({"code", "title"} & set(columns)):
        return [], "The first row must name the columns: a teacher column and a code or title column"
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


async def load_preview(
    session: AsyncSession, principal: Principal, school_id: uuid.UUID, semester: str, text: str
) -> tuple[out.LoadPreview, list[tuple[SemesterCourse, list[dict]]]]:
    """What loading a department's teaching load would change: each course of the file gets exactly the teachers
    of its rows (one row per stream); courses not in the file keep theirs. Also the changes, for apply."""
    ensure_can_assign(principal, school_id)
    raw_rows, error = parse_load(text)
    if error:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, error)
    rows = await _taught_rows(session, semester, school_id)
    programs, _ = await _context(session, rows) if rows else ({}, {})
    by_key = {key: g for (key, _), g in _grouped(rows, programs).items()}
    by_code = {code_key(g[0].code): g for g in by_key.values() if g[0].code}
    by_title: dict[str, list[SemesterCourse]] = {}
    for g in by_key.values():
        for n in _row_names(g[0]):
            by_title.setdefault(n, g)
    names = await _names_of(session, _all_emails(rows))
    preview = out.LoadPreview()
    wanted: dict[uuid.UUID, tuple[list[SemesterCourse], list[dict]]] = {}
    for raw in raw_rows:
        item = out.LoadRow(line=raw["line"], code=_clean(raw.get("code")), title=_clean(raw.get("title")))
        item.teachers, bad = emails(raw.get("teacher"))
        item.lang, lang_ok = stream_lang(raw.get("lang"))
        item.lead = (raw.get("lead") or "").strip().casefold() in _YES
        group = None
        if item.code or item.title:
            group = (
                by_key.get(course_key(item.code, item.title or ""))
                or (by_code.get(code_key(item.code)) if item.code else None)
                or next((by_title[n] for n in _names(item.title) if n in by_title), None)
            )
        if not (item.code or item.title):
            item.error = "no course"
        elif group is None:
            item.error = "not in the list"
        elif bad or not item.teachers:
            item.error = "teacher"
        elif not lang_ok:
            item.error = "lang"
        preview.rows.append(item)
        if item.error or group is None:
            preview.errors += 1
            continue
        _, teachers = wanted.setdefault(group[0].id, (group, []))
        for i, e in enumerate(item.teachers):
            if not any(t["email"] == e and t["lang"] == item.lang for t in teachers):
                teachers.append({"email": e, "lang": item.lang, "lead": item.lead and i == 0})
    new_names = await _names_of(session, {t["email"] for _, ts in wanted.values() for t in ts} - set(names))
    names = {**names, **new_names}
    changes = []
    for group, teachers in wanted.values():
        teachers.sort(key=lambda t: not t["lead"])
        current = teacher_list(next((r for r in group if r.teachers), group[0]).teachers)
        same = current == teachers
        preview.courses.append(
            out.LoadCourse(
                course_ids=[r.id for r in group],
                code=group[0].code,
                title=group[0].title,
                before=_teachers(current, names),
                after=_teachers(teachers, names),
                action="same" if same else "update",
            )
        )
        if same:
            preview.same += 1
        else:
            preview.updated += 1
            changes.append((group[0], teachers))
    return preview, changes


async def load_apply(
    session: AsyncSession,
    principal: Principal,
    school_id: uuid.UUID,
    semester: str,
    text: str,
    *,
    channel: str,
) -> out.LoadPreview:
    preview, changes = await load_preview(session, principal, school_id, semester, text)
    for row, teachers in changes:
        program = await session.get(Program, row.program_id)
        await set_teachers(session, row, program, teachers, user_id=principal.id, channel=channel)
    return preview
