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
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth.rbac import Principal, forbidden, manages_school
from app.models import (
    Course,
    CourseProgram,
    PlanStatus,
    Program,
    School,
    SemesterCourse,
    SemesterCourseLink,
    StudyPlan,
    Syllabus,
    SyllabusVersion,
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
                courses=[
                    out.ListCourse(
                        id=r.id,
                        program_id=r.program_id,
                        code=r.code,
                        title=r.title,
                        names=r.names or {},
                        credits=r.credits,
                        retake=r.retake,
                        source=r.source,
                        syllabi=matched.get(r.id, []),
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
) -> tuple[SemesterCourse, str]:
    """Add a course to the program's list, or update the one with the same code (or title). Returns (row, action)."""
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
    for attr, value in (("code", code), ("title", title), ("credits", credits), ("retake", retake)):
        if getattr(row, attr) != value:
            changes[attr] = [getattr(row, attr), value]
            setattr(row, attr, value)
    if names and row.names != names:
        row.names = names
    if not changes:
        return row, "same"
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
    changes = {}
    for attr, value in data.items():
        if attr in ("code", "title"):
            value = _clean(value)
            if attr == "title" and not value:
                continue
        if getattr(row, attr) != value:
            changes[attr] = [getattr(row, attr), value]
            setattr(row, attr, value)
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
        elif (current.code, current.title, current.credits, current.retake) == (
            item.code,
            item.title,
            item.credits,
            item.retake,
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
                user_id=principal.id,
                channel=channel,
            )
    for row in plan["remove"]:
        await remove(session, row, programs[row.program_id], user_id=principal.id, channel=channel)
    return preview


# ---------------------------------------------------------------- a draft from the study plans


async def plan_draft(session: AsyncSession, program: Program, semester: str) -> out.PlanDraft:
    draft = out.PlanDraft(program_id=program.id, semester=semester, supported=False)
    term_of = academic_term(semester)
    if term_of is None:
        return draft
    draft.supported = True
    start, term = term_of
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
    draft.first_year_missing = bool(plans) and not any(p.intake_year == start for p in plans)
    have = set(
        await session.scalars(
            sa.select(SemesterCourse.course_key).where(
                SemesterCourse.semester == semester, SemesterCourse.program_id == program.id
            )
        )
    )
    seen: set[str] = set()
    for plan in sorted(plans, key=lambda p: -(p.intake_year or 0)):
        year = start - (plan.intake_year or 0) + 1
        if not 1 <= year <= YEARS:
            continue
        for c in plan.courses:
            if c.year != year or c.term != term:
                continue
            key = course_key(c.code, c.title)
            if key in seen:
                continue
            seen.add(key)
            draft.courses.append(
                out.PlanDraftCourse(
                    code=c.code,
                    title=c.title or c.code or "",
                    names=c.names or {},
                    credits=c.credits,
                    elective_group=c.elective_group,
                    intake_year=plan.intake_year or 0,
                    year=year,
                    in_list=key in have,
                )
            )
    return draft
