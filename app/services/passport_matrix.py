"""Which program outcomes the passport's achievability matrix assigns to a course.

The matrix (passport_disciplines, imported from the scanned passports) marks for each discipline the outcomes it is
to serve. A check that knows the course's program tells the model these outcomes, so the criterion on course
outcomes and program outcomes is judged against what the program expects of this course, not against every outcome
of the program.

A wrong row would hold a professor to the wrong outcomes, which is worse than no row, so a row is used only when:
- the program's outcomes are the passport's, numbered as the passport numbers them (matrix columns are passport
  outcome numbers; a program edited by hand before the passport came, or with an outcome deleted, is renumbered);
- one of the course's names is, whole, one of the row's names. A row gives the discipline in up to three languages
  separated by "/" ("18 Алгоритмдер ... / Алгоритмы и структуры данных / Algorithms and data structures 5"), and a
  name is compared with each of them entirely, allowing for OCR noise, so "Маркетинг" is not found in
  "Цифровой маркетинг". Two rows with different names that fit equally well mean no row.
The site's discipline the row was linked to on import is not used: narxoz.kz mixes up the languages of some
disciplines (ru "Профессиональный Excel" with en "Algorithms and data structures"), Dec 2026.
"""

import difflib
import re
from dataclasses import dataclass

from app.models import Course, PassportDiscipline, Program
from app.services.program_links import FUZZY, normalize_name

_EDGES = re.compile(
    r"^\s*\d{1,3}[.)]?\s+|\s+\d{1,2}\s*$"
)  # the № cell before the names, the credits after them
TIE = 0.02  # rows whose names fit within this of the best are candidates too


@dataclass
class MatrixRow:
    program_code: str
    year: int  # the passport edition
    discipline: str  # the course name the row was found by
    outcomes: list[int]


def course_names(course: Course, header_title: str | None = None) -> list[str]:
    """The names a course goes by, cleanest first: the syllabus header's title, the Drive course folder, the file."""
    name = course.name or ""
    file_part = name.split(" · ", 1)[1] if " · " in name else name
    return [n for n in dict.fromkeys([header_title, course.discipline, file_part, name]) if n]


def row_names(text: str) -> list[str]:
    """The discipline's names in a matrix row, normalised (one per language)."""
    return [n for n in (normalize_name(part) for part in _EDGES.sub(" ", text).split("/")) if n]


def usable(program: Program) -> bool:
    passport = program.current_passport
    return (
        passport is not None
        and program.outcomes_source == "passport"
        and len(program.outcomes) == len(passport.outcomes)
        and any(r.outcome_numbers for r in passport.disciplines)
    )


def _fit(key: str, names: list[str]) -> tuple[float, str]:
    """How well a course name fits the row's best name (1.0: the same), and that name."""
    best = max(((difflib.SequenceMatcher(None, key, n).ratio(), n) for n in names), default=(0.0, ""))
    return best


def _rows(
    passport_rows: list[PassportDiscipline], keys: list[str]
) -> tuple[list[PassportDiscipline], str] | None:
    named = [(r, row_names(r.text)) for r in passport_rows]
    for key in keys:
        scored = [(fit, name, r) for r, names in named for fit, name in [_fit(key, names)] if fit >= FUZZY]
        if not scored:
            continue
        top = max(s[0] for s in scored)
        best = [s for s in scored if s[0] >= top - TIE]
        if len({name for _, name, _ in best}) > 1:
            return None  # rows with different names fit as well: which one is meant is not known
        # The same discipline in several rows (a matrix printed over two pages, parts 1 and 2): all of them.
        return [r for _, _, r in best], key
    return None


def assigned(program: Program, names: list[str]) -> MatrixRow | None:
    """The outcomes the program's passport matrix marks for the course with these names, or None."""
    if not usable(program):
        return None
    passport = program.current_passport
    keys = [k for k in dict.fromkeys(normalize_name(n) for n in names) if k]
    found = _rows(passport.disciplines, keys)
    if found is None:
        return None
    rows, key = found
    outcomes = sorted({n for r in rows for n in r.outcome_numbers})
    if not outcomes:  # an unmarked row is an unread row, not a course that serves nothing
        return None
    discipline = next(n for n in names if normalize_name(n) == key)
    return MatrixRow(program.code or "", passport.year, discipline, outcomes)


def context_line(row: MatrixRow) -> str:
    """The instruction added to the passport text the criteria read."""
    plos = ", ".join(f"PLO{n}" for n in row.outcomes)
    return (
        f'Achievability matrix of the {row.program_code} passport ({row.year}): the discipline "{row.discipline}" '
        f"is assigned {plos}. Judge the connection of the course outcomes to program outcomes against these: the "
        "course outcomes should connect to each assigned PLO. Some assigned PLOs without a connected course outcome "
        "make it partially compliant; none, not compliant. Connections to other PLOs are not a fault."
    )
