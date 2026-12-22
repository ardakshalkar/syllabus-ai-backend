"""Which study plan courses of a semester have a syllabus, and which do not.

A semester is a term of an academic year: "Fall 2026" is term 1 of 2026/27, "Spring 2027" its term 2. A plan
of intake year Y is then in its year (2026 - Y + 1), and its courses of that year and term are expected. A list
of electives counts as one place, filled when any course of the list has a syllabus.

A syllabus of the semester is found to be a plan course by, in this order of trust:
- the School's word (SyllabusPlanCourse), for whatever the text and the name do not say;
- the course code or title in its header table, as for the course's program (services/study_plans.py);
- its course name from Drive (the course folder, then the file name), matched to a plan title exactly.
A syllabus of any School counts: service courses are taught by another School than the program's.

Only active plans count. A program with no active plan expects nothing, and is listed as having no plan.
"""

from __future__ import annotations

import re
import uuid
from collections import defaultdict
from dataclasses import dataclass, field

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth.rbac import Principal
from app.models import (
    Course,
    PlanStatus,
    Program,
    School,
    StudyPlan,
    StudyPlanCourse,
    Syllabus,
    SyllabusPlanCourse,
    SyllabusVersion,
)
from app.schemas import plan_coverage as out
from app.services.program_links import normalize_name
from app.services.study_plans import PlanIndex, ProgramNames, code_key, syllabus_header, trusted

_FALL = re.compile(r"\b(fall|autumn|осень|күз)\b\D*(\d{4})", re.IGNORECASE)
_SPRING = re.compile(r"\b(spring|весна|көктем)\b\D*(\d{4})", re.IGNORECASE)
YEARS = 4  # bachelor plans run four years; a plan older than that has graduated


def academic_term(semester: str) -> tuple[int, int] | None:
    """(the year the academic year starts, term 1 or 2), or None for a semester that is neither."""
    if m := _FALL.search(semester or ""):
        return int(m.group(2)), 1
    if m := _SPRING.search(semester or ""):
        return int(m.group(2)) - 1, 2
    return None


def course_key(code: str | None, title: str | None) -> str:
    """A plan course across plans and re-imports: its code, or its title when it has no code."""
    if key := code_key(code):
        return f"c:{key}"
    return f"t:{normalize_name(title)}"


def plan_course_key(c: StudyPlanCourse) -> str:
    return course_key(c.code, c.title)


@dataclass
class Found:
    """What a syllabus of the semester is found to be."""

    syllabus_id: uuid.UUID
    name: str
    keys: set[str] = field(default_factory=set)
    how: dict[str, str] = field(default_factory=dict)  # key -> "school" | "header" | "name"


def _names(course_name: str, discipline: str | None) -> list[str]:
    file_part = course_name.split(" · ", 1)[1] if " · " in course_name else course_name
    return [n for n in dict.fromkeys([discipline, file_part, course_name]) if n]


async def _found(session: AsyncSession, semester: str, index: PlanIndex) -> dict[str, list[Found]]:
    """Each plan course key with the syllabi of the semester found to be it."""
    from beanie.operators import In

    from app.documents import ExtractedDocument

    rows = (
        await session.execute(
            sa.select(Syllabus.id, Course.name, Course.discipline, SyllabusVersion.id)
            .join(Course, Course.id == Syllabus.course_id)
            .outerjoin(
                SyllabusVersion,
                sa.and_(
                    SyllabusVersion.syllabus_id == Syllabus.id,
                    SyllabusVersion.version == Syllabus.current_version,
                ),
            )
            .where(Syllabus.semester == semester, Syllabus.drive_missing_at.is_(None))
        )
    ).all()
    versions = [v for *_, v in rows if v]
    docs = (
        await ExtractedDocument.find(In(ExtractedDocument.version_id, versions)).to_list() if versions else []
    )
    text = {d.version_id: d.content.raw_text for d in docs}
    stated: dict[uuid.UUID, set[str]] = defaultdict(set)
    ids = [r[0] for r in rows]
    if ids:
        for sid, key in (
            await session.execute(
                sa.select(SyllabusPlanCourse.syllabus_id, SyllabusPlanCourse.course_key).where(
                    SyllabusPlanCourse.syllabus_id.in_(ids)
                )
            )
        ).tuples():
            stated[sid].add(key)

    by_key: dict[str, list[Found]] = defaultdict(list)
    for sid, name, discipline, version_id in rows:
        f = Found(sid, name)
        for key in stated.get(sid, ()):
            f.keys.add(key)
            f.how[key] = "school"
        header = syllabus_header(text.get(version_id)) if version_id else None
        matches = []
        if header and (header.code or header.title):
            matches = [
                m
                for m in index.match(code=header.code, title=header.title, credits=header.credits)
                if trusted(m)
            ]
        how = "header"
        if not matches:
            how = "name"
            for n in _names(name, discipline):
                matches = [m for m in index.match(title=n) if m.how == "title"]
                if matches:
                    break
        for m in matches:
            key = plan_course_key(m.course)
            if key not in f.keys:
                f.keys.add(key)
                f.how[key] = how
        for key in f.keys:
            by_key[key].append(f)
    return by_key


def _slot(c: StudyPlanCourse, found: list[Found]) -> out.CoverageSlot:
    key = plan_course_key(c)
    return out.CoverageSlot(
        key=key,
        code=c.code,
        title=c.title,
        names=c.names or {},
        credits=c.credits,
        elective_group=c.elective_group,
        syllabi=[out.CoverageSyllabus(id=f.syllabus_id, name=f.name, how=f.how[key]) for f in found],
    )


def _plan_row(plan: StudyPlan, year: int, term: int, by_key: dict[str, list[Found]]) -> out.CoveragePlan:
    required: list[out.CoverageSlot] = []
    groups: dict[str, list[out.CoverageSlot]] = defaultdict(list)
    seen: set[str] = set()
    for c in plan.courses:
        if c.year != year or c.term != term:
            continue
        key = plan_course_key(c)
        if key in seen:
            continue
        seen.add(key)
        slot = _slot(c, by_key.get(key, []))
        if c.elective_group:
            groups[c.elective_group].append(slot)
        else:
            required.append(slot)
    electives = [out.CoverageGroup(name=name, options=options) for name, options in groups.items()]
    return out.CoveragePlan(
        plan_id=plan.id,
        intake_year=plan.intake_year or 0,
        variant=plan.variant,
        year=year,
        term=term,
        required=required,
        electives=electives,
        expected=len(required) + len(electives),
        covered=sum(1 for s in required if s.syllabi)
        + sum(1 for g in electives if any(o.syllabi for o in g.options)),
    )


def _visible(principal: Principal, program: Program | None) -> bool:
    if principal.university_wide:
        return True
    if program is None:
        return False
    return program.school_id in principal.school_ids or program.id in principal.program_ids


async def coverage(session: AsyncSession, principal: Principal, semester: str) -> out.PlanCoverageOut:
    term_of = academic_term(semester)
    result = out.PlanCoverageOut(semester=semester, supported=term_of is not None)
    if term_of is None:
        return result
    start, term = term_of
    result.academic_year, result.term = start, term
    plans = list(
        (
            await session.scalars(
                sa.select(StudyPlan).where(
                    StudyPlan.status == PlanStatus.active, StudyPlan.intake_year.is_not(None)
                )
            )
        ).unique()
    )
    programs = {p.id: p for p in await session.scalars(sa.select(Program).where(Program.code.is_not(None)))}
    by_code = {p.code: p for p in programs.values()}
    schools = {s.id: s for s in await session.scalars(sa.select(School))}
    result.first_year_missing = not any(p.intake_year == start for p in plans)

    current = []
    for plan in plans:
        year = start - (plan.intake_year or 0) + 1
        program = programs.get(plan.program_id) if plan.program_id else by_code.get(plan.program_code)
        if 1 <= year <= YEARS and _visible(principal, program):
            current.append((plan, year, program))
    by_key = await _found(session, semester, PlanIndex(plans)) if current else {}

    names = await ProgramNames.load(session)
    grouped: dict[uuid.UUID | None, dict[str, out.CoverageProgram]] = defaultdict(dict)
    for plan, year, program in sorted(current, key=lambda r: (r[0].program_code, -(r[0].intake_year or 0))):
        school_id = program.school_id if program else None
        row = grouped[school_id].get(plan.program_code)
        if row is None:
            row = out.CoverageProgram(
                program_id=program.id if program else None,
                program_code=plan.program_code,
                program_name=(program.name if program else None) or names.of(plan),
            )
            grouped[school_id][plan.program_code] = row
        row.plans.append(_plan_row(plan, year, term, by_key))

    planned = {p.program_code for p, _, _ in current} | {p.program_code for p in plans}
    for school_id in sorted(
        {*grouped, *(p.school_id for p in programs.values() if _visible(principal, p))},
        key=lambda s: (s is None, schools[s].name if s in schools else ""),
    ):
        rows = list(grouped.get(school_id, {}).values())
        for r in rows:
            r.expected = sum(p.expected for p in r.plans)
            r.covered = sum(p.covered for p in r.plans)
        without = sorted(
            p.code
            for p in programs.values()
            if p.school_id == school_id and p.code not in planned and _visible(principal, p)
        )
        if not rows and not without:
            continue
        result.schools.append(
            out.CoverageSchool(
                school_id=school_id,
                school_name=schools[school_id].name if school_id in schools else None,
                programs=rows,
                expected=sum(r.expected for r in rows),
                covered=sum(r.covered for r in rows),
                programs_without_plan=without,
            )
        )
    result.expected = sum(s.expected for s in result.schools)
    result.covered = sum(s.covered for s in result.schools)
    return result
