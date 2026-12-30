"""Learning plans (учебные планы): import from the advisor's export, edit, and find the plan course a syllabus is.

A syllabus is matched to a plan course by, in this order: its course code (the plan's own, or a Platonus code),
its title in any language exactly, its title spelled closely. Credits then confirm or doubt the match. The programs
whose plans list a course are one source of the course's program (LinkSource.plan in services/program_links.py):
one program is graded against, as a folder or a name is; the School can always set the program by hand.
"""

from __future__ import annotations

import difflib
import re
import uuid
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import (
    PlanSource,
    PlanStatus,
    Program,
    StudyPlan,
    StudyPlanCourse,
    StudyPlanEvent,
    Syllabus,
    SyllabusVersion,
)
from app.services.program_import import normalize_code
from app.services.program_links import normalize_name

FUZZY = 0.86
_LOOKALIKE = str.maketrans("асекорхву", "acekopxby")  # Cyrillic letters that look Latin, in course codes


def code_key(code: str | None) -> str:
    """A course code compared loosely: no spaces or dashes, any case, Cyrillic look-alikes made Latin."""
    return re.sub(r"[\W_]+", "", (code or "").casefold().translate(_LOOKALIKE))


# ---------------------------------------------------------------- program names and search


def _own_name(plan: StudyPlan) -> str | None:
    """The plan's program name, unless it is only the code again (the advisor's files have such plans)."""
    name = (plan.program_name or "").strip()
    return name if name and normalize_code(name) != plan.program_code else None


@dataclass
class ProgramNames:
    """What to call each plan's program: the plan's own name; else the name most plans of the same code carry;
    else the program's name in the catalog."""

    siblings: dict[str, str]
    catalog: dict[str, Program]

    @classmethod
    async def load(cls, session: AsyncSession) -> ProgramNames:
        tally: dict[str, Counter[str]] = defaultdict(Counter)
        rows = await session.execute(
            sa.select(StudyPlan.program_code, StudyPlan.program_name).order_by(
                StudyPlan.intake_year.desc().nulls_last(), StudyPlan.id
            )
        )
        for code, name in rows.tuples():
            if name and name.strip() and normalize_code(name) != code:
                tally[code][name.strip()] += 1
        programs = await session.scalars(
            sa.select(Program).where(Program.code.in_(sa.select(StudyPlan.program_code)))
        )
        return cls(
            {code: names.most_common(1)[0][0] for code, names in tally.items()},
            {p.code: p for p in programs.unique() if p.code},
        )

    def of(self, plan: StudyPlan) -> str | None:
        if name := _own_name(plan) or self.siblings.get(plan.program_code):
            return name
        program = self.catalog.get(plan.program_code)
        return ((program.titles or {}).get("en") or program.name) if program else None

    def every(self, plan: StudyPlan) -> list[str]:
        """Every name the program can be searched by, in any language."""
        program = self.catalog.get(plan.program_code)
        names = [self.of(plan), *([program.name, *(program.titles or {}).values()] if program else [])]
        return [n for n in names if n]


def search(plans: list[StudyPlan], names: ProgramNames, text: str) -> list[tuple[StudyPlan, list[str]]]:
    """Plans whose program matches the text, then plans that only have a course matching it, with those courses."""
    wanted = text.strip().casefold()
    code = normalize_code(text) or ""
    by_program: list[tuple[StudyPlan, list[str]]] = []
    by_course: list[tuple[StudyPlan, list[str]]] = []
    for plan in plans:
        if (code and code in plan.program_code) or any(wanted in n.casefold() for n in names.every(plan)):
            by_program.append((plan, []))
            continue
        found = [
            c.title or c.code or ""
            for c in plan.courses
            if any(wanted in v.casefold() for v in (c.title, c.code, *(c.names or {}).values()) if v)
        ]
        if found:
            by_course.append((plan, list(dict.fromkeys(found))))
    return by_program + by_course


# ---------------------------------------------------------------- reading a syllabus header

_HEADER_KEY = re.compile(
    r"(код.*(атау|назван)|шифр.*назв|course\s*code|code and (full )?(title|name))", re.IGNORECASE
)
_COURSE_CODE = re.compile(r"\b([A-Za-zА-Яа-яЁёӘәІіҢңҒғҮүҰұҚқӨөҺһ]{2,9})\s?-?\s?(\d{3,5})\b")
_LANG_TAG = re.compile(r"\b(ENG|KAZ|RUS|КАЗ|РУС)\s?-?\s?\d?\s*(\(\d\))?[\s\-:]*", re.IGNORECASE)
_PROGRAM_CODE = re.compile(r"\b[6-8][BbВвDdMmМм]\d{5}\b")
_MARKUP = re.compile("<[^>]+>|[*]|" + re.escape(chr(92)))


@dataclass
class SyllabusHeader:
    code: str | None = None
    title: str | None = None
    credits: float | None = None
    program_codes: list[str] = field(default_factory=list)


def syllabus_header(text: str | None) -> SyllabusHeader | None:
    """Course code, title, credits and programme codes from the syllabus's first table
    ("Programme | Code and title of the discipline | Semester | Credits"). None when there is no such table."""
    lines = [ln for ln in (text or "").split("\n") if ln.strip().startswith("|")]
    for i, line in enumerate(lines):
        if not _HEADER_KEY.search(line):
            continue
        header = [c.strip(" *") for c in line.strip().strip("|").split("|")]
        j = i + 1
        while j < len(lines) and re.fullmatch(r"[\s|:\-]+", lines[j]):
            j += 1
        if j >= len(lines):
            return None
        row = [_MARKUP.sub("", c).strip() for c in lines[j].strip().strip("|").split("|")]
        at = next((k for k, c in enumerate(header) if _HEADER_KEY.search(c)), None)
        cell = row[at] if at is not None and at < len(row) else ""
        found = _COURSE_CODE.search(cell)
        code = (found.group(1) + found.group(2)) if found else None
        title = cell.replace(found.group(0), " ", 1) if found else cell
        title = _LANG_TAG.sub(" ", title)
        title = re.sub(r"^[\s\-–—:/«»\"]+|[\s\-–—:/«»\"]+$", "", title)
        credits = None
        for k, c in enumerate(header):
            if re.search(r"кредит|credit", c, re.IGNORECASE) and k < len(row):
                number = re.search(r"\d+(?:[.,]\d+)?", row[k])
                if number:
                    credits = float(number.group().replace(",", "."))
                    break
        programmes = [normalize_code(m) for m in _PROGRAM_CODE.findall(row[0] if row else "")]
        return SyllabusHeader(code, title or None, credits, programmes)
    return None


# ---------------------------------------------------------------- matching


@dataclass
class PlanMatch:
    plan: StudyPlan
    course: StudyPlanCourse
    how: str  # "code" | "title" | "close title"
    credits_agree: bool | None  # None when either side has no credits


class PlanIndex:
    """Every course of the active plans, by code and by title in any language."""

    def __init__(self, plans: list[StudyPlan]):
        self.by_code: dict[str, list[tuple[StudyPlan, StudyPlanCourse]]] = defaultdict(list)
        self.by_title: dict[str, list[tuple[StudyPlan, StudyPlanCourse]]] = defaultdict(list)
        for plan in plans:
            for course in plan.courses:
                codes = {code_key(course.code), *(code_key(c) for c in course.platonus_codes or [])}
                for key in codes - {""}:
                    self.by_code[key].append((plan, course))
                for name in {course.title, *(course.names or {}).values()}:
                    if key := normalize_name(name):
                        self.by_title[key].append((plan, course))
        self._titles = list(self.by_title)

    @classmethod
    async def load(cls, session: AsyncSession) -> PlanIndex:
        plans = await session.scalars(sa.select(StudyPlan).where(StudyPlan.status == PlanStatus.active))
        return cls(list(plans.unique()))

    def match(
        self, *, code: str | None = None, title: str | None = None, credits: float | None = None
    ) -> list[PlanMatch]:
        """Plan courses this syllabus is, by the first way that finds any; all plans (every program and year)."""
        hits: list[tuple[StudyPlan, StudyPlanCourse]] = []
        how = ""
        if code and code_key(code) in self.by_code:
            hits, how = self.by_code[code_key(code)], "code"
        if not hits and (key := normalize_name(title)):
            if key in self.by_title:
                hits, how = self.by_title[key], "title"
            elif close := difflib.get_close_matches(key, self._titles, n=1, cutoff=FUZZY):
                hits, how = self.by_title[close[0]], "close title"
        return [
            PlanMatch(
                plan,
                course,
                how,
                None if credits is None or course.credits is None else abs(course.credits - credits) < 0.01,
            )
            for plan, course in hits
        ]


def trusted(m: PlanMatch) -> bool:
    """A close spelling of the title is a guess, and credits that disagree with the plan make it a wrong one."""
    return not (m.how == "close title" and m.credits_agree is False)


async def plan_program_ids(
    session: AsyncSession, text: str | None, index: PlanIndex | None = None
) -> set[uuid.UUID]:
    """The imported programs whose active study plans list the course this syllabus is, by the code and title in
    its header table. Empty when the syllabus has no header table or no plan lists the course."""
    header = syllabus_header(text)
    if header is None or not (header.code or header.title):
        return set()
    index = index or await PlanIndex.load(session)
    matches = [
        m for m in index.match(code=header.code, title=header.title, credits=header.credits) if trusted(m)
    ]
    best = programs_of(matches)
    ids = {m.plan.program_id for m in best.values() if m.plan.program_id}
    unresolved = {normalize_code(code) for code, m in best.items() if not m.plan.program_id}
    if unresolved:
        ids |= set(await session.scalars(sa.select(Program.id).where(Program.code.in_(unresolved))))
    return ids


async def relink_courses(session: AsyncSession, course_ids: list[uuid.UUID] | None = None) -> int:
    """Re-find the plan programs of courses (all, or these) from the text of their syllabi already read, so that a
    change to the plans counts at once: the next check compares with them instead of reusing an older result.
    A course with several syllabi is read from the newest. Returns how many courses some plan lists."""
    from beanie.operators import In

    from app.documents import ExtractedDocument
    from app.services import program_links

    query = (
        sa.select(Syllabus.course_id, SyllabusVersion.id)
        .join(
            SyllabusVersion,
            sa.and_(
                SyllabusVersion.syllabus_id == Syllabus.id,
                SyllabusVersion.version == Syllabus.current_version,
            ),
        )
        .order_by(SyllabusVersion.created_at.desc())
    )
    if course_ids is not None:
        query = query.where(Syllabus.course_id.in_(course_ids))
    versions: dict[uuid.UUID, list[uuid.UUID]] = defaultdict(list)
    for course_id, version_id in (await session.execute(query)).tuples():
        versions[course_id].append(version_id)
    every = [v for vs in versions.values() for v in vs]
    docs = await ExtractedDocument.find(In(ExtractedDocument.version_id, every)).to_list() if every else []
    text = {d.version_id: d.content.raw_text for d in docs}
    index = await PlanIndex.load(session)
    listed = 0
    for course_id, ids in versions.items():
        raw = next((text[v] for v in ids if v in text), None)
        if raw is None:
            continue
        found = await plan_program_ids(session, raw, index)
        listed += bool(found)
        await program_links.record_plan(session, course_id, found)
    return listed


def programs_of(matches: list[PlanMatch]) -> dict[str, PlanMatch]:
    """The best match per program: the latest intake year, and a credit-confirmed one over an unconfirmed one."""
    best: dict[str, PlanMatch] = {}
    for m in matches:
        cur = best.get(m.plan.program_code)
        rank = (m.credits_agree is True, m.plan.intake_year or 0)
        if cur is None or rank > (cur.credits_agree is True, cur.plan.intake_year or 0):
            best[m.plan.program_code] = m
    return best


# ---------------------------------------------------------------- writing


def _course(row: dict[str, Any], position: int) -> StudyPlanCourse:
    names = {k: v for k, v in (row.get("names") or {}).items() if v}
    title = row.get("title") or names.get("en") or names.get("ru") or names.get("kk")
    return StudyPlanCourse(
        position=position,
        code=(row.get("code") or None),
        platonus_codes=list(row.get("platonus_codes") or []),
        title=title,
        names=names,
        credits=row.get("credits"),
        year=row.get("year"),
        term=row.get("term"),
        elective_group=row.get("elective_group"),
    )


def _row(c: StudyPlanCourse | dict[str, Any]) -> tuple:
    if isinstance(c, StudyPlanCourse):
        return (c.code, c.title, c.credits, c.year, c.term, c.elective_group)
    return (
        c.get("code") or None,
        c.get("title"),
        c.get("credits"),
        c.get("year"),
        c.get("term"),
        c.get("elective_group"),
    )


def _row_order(c: StudyPlanCourse | dict[str, Any]) -> tuple:
    # Credits come as 5 from the file and as 5.0 from the database.
    return tuple("" if v is None else f"{v:g}" if isinstance(v, int | float) else str(v) for v in _row(c))


def _fingerprint(courses: list[StudyPlanCourse] | list[dict[str, Any]]) -> list[tuple]:
    return [_row(c) for c in sorted(courses, key=_row_order)]


def _known_as(courses: list[StudyPlanCourse] | list[dict[str, Any]]) -> list[tuple]:
    """The Platonus codes and the names of every course, which `_fingerprint` leaves out."""
    rows = [
        (_row_order(c), c.platonus_codes, c.names)
        if isinstance(c, StudyPlanCourse)
        else (_row_order(c), c.get("platonus_codes"), c.get("names"))
        for c in courses
    ]
    return sorted((o, sorted(p or []), sorted((k, v) for k, v in (n or {}).items() if v)) for o, p, n in rows)


async def log(
    session: AsyncSession, plan: StudyPlan, user_id: uuid.UUID | None, action: str, summary: str = ""
) -> None:
    session.add(StudyPlanEvent(plan_id=plan.id, user_id=user_id, action=action, summary=summary))


async def program_id_for(session: AsyncSession, code: str) -> uuid.UUID | None:
    return await session.scalar(sa.select(Program.id).where(Program.code == normalize_code(code)))


async def set_courses(session: AsyncSession, plan: StudyPlan, rows: list[dict[str, Any]]) -> None:
    """Replace every course of the plan. Done with SQL, because assigning the relationship would load the old
    collection, which an async session cannot do lazily."""
    session.add(plan)
    await session.flush()
    await session.execute(sa.delete(StudyPlanCourse).where(StudyPlanCourse.plan_id == plan.id))
    for position, row in enumerate(rows):
        course = _course(row, position)
        course.plan_id = plan.id
        session.add(course)
    await session.flush()
    await session.refresh(plan, ["courses"])


def _add_name(names: dict[str, str], lang: str, name: str | None) -> None:
    """One more name of a course in a language. A second one is kept as "ru-2": screens show "ru", and a syllabus
    is matched by any of them."""
    if not name or name in names.values():
        return
    key, n = lang, 1
    while names.get(key):
        n += 1
        key = f"{lang}-{n}"
    names[key] = name


def _combine(item: dict[str, Any], copies: list[dict[str, Any]]) -> dict[str, Any]:
    """The plan with what its copies add: the Platonus codes and names of the same courses, and the program's name
    when the plan has only the code for one."""
    courses = [
        {**c, "platonus_codes": list(c.get("platonus_codes") or []), "names": dict(c.get("names") or {})}
        for c in item["courses"]
    ]
    for copy in copies:
        pairs = zip(sorted(courses, key=_row_order), sorted(copy["courses"], key=_row_order), strict=True)
        for mine, other in pairs:
            mine["platonus_codes"] += [
                c for c in other.get("platonus_codes") or [] if c not in mine["platonus_codes"]
            ]
            for lang, name in (other.get("names") or {}).items():
                _add_name(mine["names"], lang, name)
    code = normalize_code(item.get("program_code"))
    named = [
        n
        for i in (item, *copies)
        if (n := (i.get("program_name") or "").strip()) and normalize_code(n) != code
    ]
    return {**item, "courses": courses, "program_name": named[0] if named else item.get("program_name")}


def _keep_first(plan: StudyPlan | None) -> int:
    """Which of several copies stays: the one a person corrected, else the one in use, else any we have."""
    if plan is None:
        return 3
    if plan.status == PlanStatus.active:
        return 0 if plan.edited else 1
    return 2


async def import_export(
    session: AsyncSession, data: dict[str, Any], *, user_id: uuid.UUID | None = None, dry_run: bool = False
) -> dict[str, Any]:
    """Load the advisor's export (scripts/export_study_plans.py). Idempotent: a plan is found again by its Platonus
    curriculum id, and left alone if it is unchanged or if someone edited it by hand since the last import.

    Platonus keeps some curricula several times over. Plans of one program and year with the same courses are one
    plan here: one is kept, with the codes and names of all, and copies loaded earlier are archived."""
    report: dict[str, Any] = {
        "created": 0,
        "updated": 0,
        "unchanged": 0,
        "combined": 0,  # copies in the file that were not loaded as plans of their own
        "archived_copies": [],  # copies loaded by an earlier import
        "skipped_edited": [],
        "dry_run": dry_run,
    }
    groups: dict[tuple, dict[str, dict[str, Any]]] = defaultdict(dict)
    seen: set[str] = set()
    for i, item in enumerate(data.get("plans", [])):
        code = normalize_code(item.get("program_code"))
        if not code or not item.get("courses"):
            continue
        year, variant = item.get("intake_year"), item.get("variant") or ""
        pid = item.get("platonus_curriculum_id")
        key = f"platonus:{pid}" if pid else f"advisor:{code}:{year}:{variant}:{i}"
        if key in seen:
            continue
        seen.add(key)
        same = (code, year, variant, item.get("total_credits"), tuple(_fingerprint(item["courses"])))
        groups[same][key] = item
    loaded = await session.scalars(sa.select(StudyPlan).where(StudyPlan.external_key.in_(seen)))
    known = {p.external_key: p for p in loaded.unique()}
    for (code, *_), copies in groups.items():
        key = min(copies, key=lambda k: _keep_first(known.get(k)))
        others = [k for k in copies if k != key]
        item = _combine(copies[key], [copies[k] for k in others]) if others else copies[key]
        plan = known.get(key)
        label = f"{code} {item.get('intake_year') or ''} {item.get('variant') or ''}".strip()
        report["combined"] += len(others)
        for copy in (known[k] for k in others if k in known):
            if copy.edited:
                if copy.status == PlanStatus.active:
                    report["skipped_edited"].append(label)
                continue
            if copy.status != PlanStatus.active:
                continue
            report["archived_copies"].append(label)
            if not dry_run:
                copy.status = PlanStatus.archived
                copy.version += 1
                await log(session, copy, user_id, "archive", f"a copy of {key}")
        if plan is None:
            report["created"] += 1
            if dry_run:
                continue
            plan = StudyPlan(
                external_key=key, program_code=code, status=PlanStatus.active, source=PlanSource.advisor
            )
            session.add(plan)
        else:
            if plan.edited:
                report["skipped_edited"].append(label)
                continue
            same_details = (plan.total_credits, plan.variant, plan.program_name, plan.intake_year) == (
                item.get("total_credits"),
                item.get("variant"),
                item.get("program_name"),
                item.get("intake_year"),
            )
            if (
                same_details
                and plan.status == PlanStatus.active
                and _fingerprint(plan.courses) == _fingerprint(item["courses"])
                and (not others or _known_as(plan.courses) == _known_as(item["courses"]))
            ):
                report["unchanged"] += 1
                continue
            report["updated"] += 1
            if dry_run:
                continue
            plan.version += 1
            # A person's archiving marks the plan edited, so this one was archived as a copy and is one no longer.
            plan.status = PlanStatus.active
        plan.program_id = await program_id_for(session, code)
        plan.program_name = item.get("program_name")
        plan.intake_year = item.get("intake_year")
        plan.variant = item.get("variant")
        plan.total_credits = item.get("total_credits")
        plan.platonus_curriculum_id = item.get("platonus_curriculum_id")
        plan.source_file = item.get("source_file")
        await set_courses(session, plan, item["courses"])
        await log(session, plan, user_id, "import", f"{len(plan.courses)} courses")
    if not dry_run:
        await session.flush()
    report["at"] = datetime.now(UTC).isoformat(timespec="seconds")
    return report


async def active_twin(
    session: AsyncSession,
    code: str,
    intake_year: int | None,
    variant: str | None,
    but: uuid.UUID | None = None,
) -> bool:
    """Whether the program already has an active plan for this intake year that this one would repeat. A plan that
    names a variant of its own ("EXCHANGE") stands beside the others."""
    query = sa.select(StudyPlan.variant).where(
        StudyPlan.program_code == code,
        StudyPlan.intake_year.is_not_distinct_from(intake_year),
        StudyPlan.status == PlanStatus.active,
    )
    if but is not None:
        query = query.where(StudyPlan.id != but)
    mine = (variant or "").strip().casefold()
    taken = [(v or "").strip().casefold() for v in await session.scalars(query)]
    return bool(taken) and (not mine or mine in taken)
