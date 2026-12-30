"""Which educational programs a course belongs to, and how sure we are.

Most syllabi do not say which program they serve (1 in 146 named one on 2026-11-15), so the programs come from
the most trusted source available, in this order:

- manual:   the School set them on the course;
- declared: the syllabus names a program code (6B04103);
- plan:     the course code or title in the syllabus's header table is a course of a program's study plan
            (services/study_plans.py). Plans are loaded for some programs only, and a general course ("Foreign
            language") is in nearly every plan, so a plan never overrides a folder or a name: it narrows them to
            the programs both give, and is the source on its own only when they find nothing;
- folder:   the School keeps it in a Drive folder named after the program: "ОП МО" (Международные отношения),
            "ОП ГиМУ", "ГОП Право" (a group of programs), as the School of Law and Public Administration does;
- name:     the course is on the program's list of courses on narxoz.edu.kz (87% of Drive courses match one);
- school:   nothing ties the course to a program, so every program of its School is a candidate.

Criteria 3.2 and 3.4 are graded only against a known program: manual or declared, or a plan, a folder or a name
that matches a single program. With several candidates the alignment is shown, but nothing is held against the syllabus.
"""

import difflib
import re
import uuid
from collections import defaultdict
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import NamedTuple

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import Course, CourseProgram, LinkSource, Program, ProgramBasis, ProgramDiscipline
from app.services.program_import import field_of, normalize_code

_CODE = re.compile(r"(?<![\w])[678]\s?[BMDВМДbmdвмд]\s?\d{5}(?!\d)")
# Words in file and folder names that are not part of a course's name.
_NOISE = re.compile(
    r"\((?:[^)]*)\)|\bbloomberg\b|\bsyllabus\w*|\bсиллабус\w*|\bсилабус\w*|\.docx?\b|\.pdf\b|\b20\d\d(?:-20\d\d)?\b"
)
FUZZY = 0.85


class KnownProgram(NamedTuple):
    """A program as a list shows it, without the outcomes and courses that load with the whole one."""

    id: uuid.UUID
    code: str | None
    name: str


def normalize_name(text: str | None) -> str:
    text = (text or "").casefold().replace("ё", "е")
    text = _NOISE.sub(" ", text)
    return re.sub(r"[\W_]+", " ", text).strip()


def declared_codes(text: str) -> set[str]:
    """Program codes written in a syllabus (with Cyrillic look-alikes made Latin)."""
    return {normalize_code(m) for m in _CODE.findall(text or "")}


@dataclass
class Candidates:
    basis: ProgramBasis | None  # None: the School has no imported programs at all
    programs: list[Program]

    @property
    def graded(self) -> bool:
        """Whether the course's program is known well enough to grade criteria 3.2 and 3.4 against it."""
        if self.basis in (ProgramBasis.manual, ProgramBasis.declared):
            return bool(self.programs)
        return self.basis in ONE_PROGRAM_BASES and len(self.programs) == 1


# Sources that grade 3.2 and 3.4 only when they find exactly one program.
ONE_PROGRAM_BASES = (ProgramBasis.plan, ProgramBasis.folder, ProgramBasis.name)


class NameIndex:
    """Every course name the imported programs list, in any language, to the programs listing it."""

    def __init__(self, rows: Iterable[tuple[dict, uuid.UUID]]):
        self.programs: dict[str, set[uuid.UUID]] = defaultdict(set)
        for names, program_id in rows:
            for name in names.values():
                if key := normalize_name(name):
                    self.programs[key].add(program_id)
        self._keys = list(self.programs)

    @classmethod
    async def load(cls, session: AsyncSession) -> "NameIndex":
        rows = await session.execute(sa.select(ProgramDiscipline.name, ProgramDiscipline.program_id))
        return cls(rows.tuples())

    def match(self, *names: str | None) -> set[uuid.UUID]:
        """Programs listing one of these names: exactly first, then a close spelling (typos, endings)."""
        keys = [k for k in dict.fromkeys(normalize_name(n) for n in names) if k]
        for key in keys:
            if key in self.programs:
                return set(self.programs[key])
        for key in keys:
            if close := difflib.get_close_matches(key, self._keys, n=1, cutoff=FUZZY):
                return set(self.programs[close[0]])
        return set()


# A top-level Drive folder named after a program: "ОП МО", "ГОП Право", "БББ ХҚ", "EP IR". The prefix is what
# tells a program folder from a course folder, so course folders ("Databases") are never read as programs.
_PROGRAM_FOLDER = re.compile(r"^\s*(г?оп|г?ббб?|ббт|ep|op|gep)\s*[.:\-–—]?\s+(.+?)\s*$", re.IGNORECASE)
# ГОП / ГБББ / GEP: a group of programs, i.e. every program of the same field of study (code digits 3-5).
_GROUP = ("г", "g")
_CONNECTIVES = {"и", "және", "мен", "пен", "бен", "and", "&"}
_MASTER = re.compile(r"\bмаг\w*|магистр\w*|\bmaster\w*|\bнпм\b|\bпм\b|\bmsc\b|\bma\b", re.IGNORECASE)
_DOCTOR = re.compile(r"доктор\w*|\bphd\b", re.IGNORECASE)


def _words(text: str) -> list[str]:
    return re.findall(r"\w+", re.sub(r"\(.*?\)", " ", text.casefold().replace("ё", "е")))


def acronym(name: str) -> str:
    """ "Государственное и местное управление" -> "гиму"; also without the connectives: see FolderIndex."""
    return "".join(w[0] for w in _words(name))


class FolderIndex:
    """Programs by the abbreviations and words a School would name their folder with."""

    def __init__(self, programs: Iterable[Program]):
        self.programs = [p for p in programs if p.code]

    @classmethod
    async def load(cls, session: AsyncSession) -> "FolderIndex":
        return cls(await session.scalars(sa.select(Program).where(Program.code.is_not(None))))

    @staticmethod
    def _names(p: Program) -> list[str]:
        return [n for n in [p.name, *(p.titles or {}).values()] if n]

    def _fits(self, p: Program, token: str) -> bool:
        key = token.casefold().replace("ё", "е")
        words = _words(token)
        for name in self._names(p):
            ws = _words(name)
            if key.replace(" ", "") in (acronym(name), "".join(w[0] for w in ws if w not in _CONNECTIVES)):
                return True
            # "Право": every program whose name has that word ("Международное право", "Право ИТ").
            if len(words) == 1 and len(words[0]) >= 4 and words[0] in ws:
                return True
        return False

    def match(
        self, folder: str | None, course_name: str | None, school_id: uuid.UUID | None
    ) -> set[uuid.UUID]:
        m = _PROGRAM_FOLDER.match(folder or "")
        if not m:
            return set()
        prefix, token = m.group(1).casefold(), m.group(2)
        found = [p for p in self.programs if self._fits(p, token)]
        own = [p for p in found if p.school_id == school_id]
        found = own or found
        if prefix.startswith(_GROUP) and found:
            # "ГОП Право" names the group, not one program: Юриспруденция belongs to it without the word.
            fields = {field_of(p.code or "") for p in found}
            schools = {p.school_id for p in found}
            found = [p for p in self.programs if field_of(p.code or "") in fields and p.school_id in schools]
        # One folder usually holds a program's bachelor and master syllabi under the same name; the file says
        # which ("(маг)", "НПМ"), and without a sign the bachelor program is meant.
        text = f"{folder} {course_name or ''}"
        level = "Doctorate" if _DOCTOR.search(text) else "Master" if _MASTER.search(text) else "Bachelor"
        at_level = [p for p in found if p.degree_level == level]
        return {p.id for p in (at_level or found)}


async def _replace(
    session: AsyncSession, course_id: uuid.UUID, source: LinkSource, ids: set[uuid.UUID]
) -> None:
    await session.execute(
        sa.delete(CourseProgram).where(CourseProgram.course_id == course_id, CourseProgram.source == source)
    )
    session.add_all(CourseProgram(course_id=course_id, program_id=p, source=source) for p in ids)


async def link_by_name(
    session: AsyncSession,
    course_ids: Iterable[uuid.UUID] | None = None,
    program_hints: dict[uuid.UUID, str] | None = None,
) -> int:
    """Re-match courses (all, or these) against program folders and the programs' course lists.
    Returns how many courses matched a program either way."""
    index = await NameIndex.load(session)
    folders = await FolderIndex.load(session)
    query = sa.select(Course.id, Course.name, Course.discipline, Program.school_id).join(
        Program, Program.id == Course.program_id
    )
    if course_ids is not None:
        query = query.where(Course.id.in_(list(course_ids)))
    matched = 0
    hints = program_hints or {}
    for course_id, name, discipline, school_id in (await session.execute(query)).tuples():
        hint = hints.get(course_id)
        in_folder = folders.match(hint or discipline, name, school_id)
        # A course folder (discipline) is usually the cleaner name; the file name comes second. A program folder
        # is no course name, so then only the file name ("ОП МО · Силлабус Теория МО") is looked up.
        file_part = name.split(" · ", 1)[1] if " · " in (name or "") else name
        by_name = index.match(file_part) if in_folder else index.match(discipline, name, file_part)
        matched += bool(in_folder or by_name)
        await _replace(session, course_id, LinkSource.folder, in_folder)
        await _replace(session, course_id, LinkSource.name, by_name)
    await session.flush()
    return matched


async def record_declared(session: AsyncSession, course_id: uuid.UUID, text: str) -> set[uuid.UUID]:
    """The programs a syllabus names by code; replaces what an earlier version of it named."""
    codes = declared_codes(text)
    ids = set(await session.scalars(sa.select(Program.id).where(Program.code.in_(codes)))) if codes else set()
    await _replace(session, course_id, LinkSource.declared, ids)
    await session.flush()
    return ids


async def record_plan(session: AsyncSession, course_id: uuid.UUID, program_ids: set[uuid.UUID]) -> None:
    """The programs whose study plans list the course (found by services/study_plans.plan_program_ids)."""
    await _replace(session, course_id, LinkSource.plan, program_ids)
    await session.flush()


async def set_manual(session: AsyncSession, course_id: uuid.UUID, program_ids: Iterable[uuid.UUID]) -> None:
    """The School's own choice; an empty list clears it, so the course falls back to what is found."""
    await _replace(session, course_id, LinkSource.manual, set(program_ids))
    await session.flush()


async def links(session: AsyncSession, course_id: uuid.UUID) -> dict[LinkSource, list[Program]]:
    rows = await session.execute(
        sa.select(CourseProgram.source, Program)
        .join(Program, Program.id == CourseProgram.program_id)
        .where(CourseProgram.course_id == course_id)
        .order_by(Program.code)
    )
    out: dict[LinkSource, list[Program]] = defaultdict(list)
    for source, program in rows.tuples():
        out[LinkSource(source)].append(program)
    return out


def settle[P: (Program, KnownProgram)](
    found: Mapping[LinkSource, list[P]],
) -> tuple[ProgramBasis, list[P]] | None:
    """The programs of the most trusted source that names any (see the top of this file); None: nothing does."""
    for source in (LinkSource.manual, LinkSource.declared):
        if found.get(source):
            return ProgramBasis(source.value), found[source]
    # Plans are loaded for some programs only, so a plan never overrides a folder or a name: it narrows them to
    # the programs both give (then the plan is the basis), and stands alone only when they find nothing.
    in_plans = found.get(LinkSource.plan, [])
    plan_ids = {p.id for p in in_plans}
    for source in (LinkSource.folder, LinkSource.name):
        if programs := found.get(source):
            shared = [p for p in programs if p.id in plan_ids]
            if shared and len(shared) < len(programs):
                return ProgramBasis.plan, shared
            return ProgramBasis(source.value), programs
    return (ProgramBasis.plan, in_plans) if in_plans else None


async def known_programs(
    session: AsyncSession, course_ids: Iterable[uuid.UUID]
) -> dict[uuid.UUID, list[KnownProgram]]:
    """Per course, the programs it is known to belong to: those a check compares it with, and the real program it is
    filed under. A course nothing ties to a program is absent: its School's placeholder program is not one."""
    ids = list(set(course_ids))
    if not ids:
        return {}
    found: dict[uuid.UUID, dict[LinkSource, list[KnownProgram]]] = defaultdict(lambda: defaultdict(list))
    for course_id, source, *program in (
        await session.execute(
            sa.select(CourseProgram.course_id, CourseProgram.source, Program.id, Program.code, Program.name)
            .join(Program, Program.id == CourseProgram.program_id)
            .where(CourseProgram.course_id.in_(ids))
            .order_by(Program.code)
        )
    ).tuples():
        found[course_id][LinkSource(source)].append(KnownProgram(*program))
    out: dict[uuid.UUID, list[KnownProgram]] = {}
    for course_id, sources in found.items():
        if settled := settle(sources):
            out[course_id] = list(settled[1])
    for course_id, *program in (
        await session.execute(
            sa.select(Course.id, Program.id, Program.code, Program.name)
            .join(Program, Program.id == Course.program_id)
            .where(Course.id.in_(ids), Program.code.is_not(None))
        )
    ).tuples():
        own = KnownProgram(*program)
        if own not in out.setdefault(course_id, []):
            out[course_id].insert(0, own)
    return out


async def in_program(session: AsyncSession, program_id: uuid.UUID) -> sa.ColumnElement[bool]:
    """The condition on Course for the courses of a program, by the same rule as known_programs."""
    linked = await session.scalars(
        sa.select(CourseProgram.course_id).where(CourseProgram.program_id == program_id).distinct()
    )
    known = await known_programs(session, linked)
    ids = [course_id for course_id, programs in known.items() if any(p.id == program_id for p in programs)]
    return sa.or_(Course.program_id == program_id, Course.id.in_(ids))


async def school_programs(session: AsyncSession, school_id: uuid.UUID) -> list[Program]:
    return list(
        await session.scalars(
            sa.select(Program)
            .where(Program.school_id == school_id, Program.code.is_not(None))
            .order_by(Program.code)
        )
    )


async def candidates(session: AsyncSession, course: Course, *, text: str | None = None) -> Candidates:
    """With `text` (a syllabus not stored, such as a private pre-check), the codes it names count as declared
    instead of the ones recorded for the course."""
    found = await links(session, course.id)
    if text is not None:
        from app.services import study_plans  # it imports this module

        codes = declared_codes(text)
        found[LinkSource.declared] = (
            list(await session.scalars(sa.select(Program).where(Program.code.in_(codes)))) if codes else []
        )
        ids = await study_plans.plan_program_ids(session, text)
        found[LinkSource.plan] = (
            list(await session.scalars(sa.select(Program).where(Program.id.in_(ids)).order_by(Program.code)))
            if ids
            else []
        )
    if settled := settle(found):
        return Candidates(*settled)
    school_id = await session.scalar(sa.select(Program.school_id).where(Program.id == course.program_id))
    pool = await school_programs(session, school_id) if school_id else []
    return Candidates(ProgramBasis.school if pool else None, pool)


def fingerprint(programs: list[Program]) -> str:
    """A hash of what a check is given about these programs: their goals and outcomes, and the current passport's
    matrix (which outcomes each discipline serves). An outcome corrected on the program page, or a new passport,
    changes it, so an earlier check of the same file is not reused."""
    import hashlib
    import json

    def one(p: Program) -> list:
        passport = p.current_passport
        matrix = (
            [passport.year, [[r.text, sorted(r.outcome_numbers or [])] for r in passport.disciplines]]
            if passport
            else None
        )
        return [p.code, p.goal, [[o.number, o.text] for o in p.outcomes], matrix]

    data = sorted((one(p) for p in programs), key=lambda x: x[0] or "")
    return hashlib.sha256(json.dumps(data, ensure_ascii=False, sort_keys=True).encode()).hexdigest()


def pick(texts: dict | None, language: str | None) -> str:
    """A text the site gives in up to three languages: this language if there, else the first that is."""
    texts = texts or {}
    lang = language if language in ("ru", "kk", "en") else "ru"
    return texts.get(lang) or texts.get("ru") or texts.get("en") or texts.get("kk") or ""


def passport(programs: list[Program], language: str | None) -> str:
    """The programs' goals and learning outcomes as text for the models, in the syllabus's language if it can."""
    blocks = []
    for p in programs:
        lines = [f"Educational program {p.code}: {pick(p.titles, language) or p.name}"]
        if goal := pick(p.goal, language):
            lines.append(f"Goal: {goal}")
        lines.append("Learning outcomes:")
        lines += [f"PLO{o.number}. {pick(o.text, language)}" for o in p.outcomes]
        blocks.append("\n".join(lines))
    return "\n\n".join(blocks)
