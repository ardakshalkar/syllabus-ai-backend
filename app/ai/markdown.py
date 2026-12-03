"""Turn a .docx/.pdf syllabus into Markdown with Microsoft's markitdown (mammoth for .docx, pdfminer for .pdf).

It keeps what the old line extraction lost: Word's automatic list numbering (so outcomes appear as "1. …"),
merged cells, and tables as tables. Narxoz's template is one big two-column table, so most of a syllabus
becomes `| label | value |` rows; the nested tables (weekly plan, assessment) end up flattened inside a cell,
which the structure step reads without trouble.

markitdown is a project dependency (`markitdown[docx,pdf]`).
"""

import re
from pathlib import Path

from app.ai.extraction import ExtractionError, NoTextError


def to_markdown(path: Path) -> str:
    suffix = path.suffix.lower()
    if suffix not in (".docx", ".pdf"):
        raise ExtractionError(f"unsupported file type {suffix}; upload .docx or .pdf")
    from markitdown import MarkItDown

    try:
        text = MarkItDown(enable_plugins=False).convert(str(path)).text_content
    except Exception as exc:
        raise ExtractionError(f"cannot open {suffix}: {exc}") from exc
    if not text.strip():
        raise NoTextError("the document contains no text")
    return text


_RULE = re.compile(r"^[\s|:-]+$")
# A text layer whose tables are mostly empty cells was laid over a scan by the scanner, not written by Word: its
# letters drift into neighbouring cells ("| N A R \O | Z |"), and words break across them ("Контактны | е").
# In Nov 2026 such PDFs had 47-50% empty cells, against at most 25% in ones exported from Word or read by OCR.
BROKEN_MIN_CELLS = 200
BROKEN_EMPTY_SHARE = 0.4


# --- A table row cut by a page break --------------------------------------------------------------------------
# The Narxoz title table (form of study | course goal | learning outcomes | form of control) often runs past the
# bottom of its page. markitdown then keeps only the part of the row on the first page, so the goal ends in the
# middle of a sentence ("…развить у них способность") and the last outcomes are missing; the rest of each cell
# follows the table as loose lines, a word per line in a narrow column. The models judged those fragments: "the
# goal is truncated", "4 outcomes" where there are 5, "single-word lines" (Provost review, 27 Nov 2026).
# OCR can do the same across pages, with the continuation as a new table row. Both are put back into the row.

_ROW = re.compile(r"^\s*\|.*\|\s*$")
_HEADER_RULE = re.compile(r"^\s*\|?(?:\s*:?-{3,}:?\s*\|)+\s*:?-*:?\s*$")
_HEADING = re.compile(r"^\s*#")
# A cell is cut mid-sentence when it is prose (not a short label such as "Очная форма") and does not end a
# sentence or a bracket.
_OPEN_MIN = 60
_CUT = re.compile(r"[\w,\-–—]$")
_SENTENCE_END = re.compile(r"[.!?;]$")
_OUTCOME_CODE = re.compile(r"^(?:РО|PO|ОН|LO|CLO)\s*-?\s*\d", re.IGNORECASE)  # OCR may read РО as Latin PO


def _cells(row: str) -> list[str]:
    return [c.strip() for c in row.strip()[1:-1].split("|")]


def _row(cells: list[str]) -> str:
    return "| " + " | ".join(cells) + " |"


def _is_open(cell: str) -> bool:
    text = re.sub(r"<br\s*/?>", " ", cell).strip()
    return len(text) >= _OPEN_MIN and bool(_CUT.search(text))


def _starts_lower(text: str) -> bool:
    first = next((ch for ch in text if ch.isalpha()), "")
    return first.islower()


def _join(lines: list[str]) -> str:
    """Loose lines as one cell's text: words rejoined, a hyphen at a line end kept, an outcome code starting a
    new line in the cell."""
    out = ""
    for line in lines:
        line = line.strip()
        if not out:
            out = line
        elif _OUTCOME_CODE.match(line):
            out += "<br>" + line
        elif out.endswith("-") and _starts_lower(line):
            out += line
        else:
            out += " " + line
    return out


def _segments(lines: list[str], wanted: int) -> list[list[str]]:
    """Split the loose lines between `wanted` cells: a new cell's text starts where a line ends a sentence and
    the next goes on in lower case (the next column picking up its cut sentence)."""
    segments: list[list[str]] = [[]]
    for line in lines:
        prev = segments[-1][-1].strip() if segments[-1] else ""
        if prev and len(segments) < wanted and _SENTENCE_END.search(prev) and _starts_lower(line):
            segments.append([])
        segments[-1].append(line)
    return segments


def rejoin_split_rows(markdown: str) -> str:
    """The Markdown with each table row that a page break cut put back together (see the note above)."""
    lines = markdown.splitlines()
    out: list[str] = []
    i = 0
    while i < len(lines):
        line = lines[i]
        out.append(line)
        i += 1
        next_is_row = i < len(lines) and _ROW.match(lines[i])
        if not _ROW.match(line) or next_is_row:
            continue
        cells = _cells(line)
        open_cells = [n for n, c in enumerate(cells) if _is_open(c)]
        if not open_cells:
            continue
        j = i
        while j < len(lines) and not lines[j].strip():
            j += 1
        if j >= len(lines) or j - i > 1:
            continue
        if _ROW.match(lines[j]):
            # OCR transcribes page by page, so the next page starts a new table. Its first row (or the row after
            # an empty header) has an empty label cell and the rest of each cut cell, often in fewer columns
            # because the finished cells have nothing left: seen in three Law syllabi, Dec 2026.
            if not any(_cells(lines[j])) and j + 2 < len(lines) and _HEADER_RULE.match(lines[j + 1]):
                j += 2  # an empty header and its rule, then the continuation row
            more = _cells(lines[j]) if _ROW.match(lines[j]) else ["x"]
            if more[0]:
                continue
            if len(more) == len(cells):
                targets = [(n, more[n]) for n in range(len(cells)) if more[n]]
            else:
                rest = [m for m in more[1:] if m]
                if not rest or len(rest) > len(open_cells):
                    continue
                # The cells that run to the next page are the rightmost cut ones; the first column is the label.
                targets = list(zip(open_cells[-len(rest) :], rest, strict=True))
            if not targets or not all(n in open_cells for n, _ in targets):
                continue
            if not _starts_lower(targets[0][1]):
                continue
            for n, m in targets:
                cells[n] = f"{cells[n]} {m}"
            out[-1] = _row(cells)
            i = j + 1
            if i < len(lines) and _HEADER_RULE.match(lines[i]):  # the new table's header rule
                i += 1
            if i < len(lines) and _ROW.match(lines[i]):
                # The new table goes on with rows of its own: give them back an empty header.
                width = len(_cells(lines[i]))
                out += ["", _row([""] * width), "| " + " | ".join(["---"] * width) + " |"]
            continue
        # markitdown: the rest of the cells follows as loose lines, up to a blank line, a table or a heading.
        k = j
        while (
            k < len(lines) and lines[k].strip() and not _ROW.match(lines[k]) and not _HEADING.match(lines[k])
        ):
            k += 1
        loose = lines[j:k]
        # Loose lines holding cell borders belong to a row markitdown broke differently: left as they are.
        if not loose or not _starts_lower(loose[0]) or any("|" in x for x in loose):
            continue
        for n, segment in zip(open_cells, _segments(loose, len(open_cells)), strict=False):
            cells[n] = f"{cells[n]} {_join(segment)}"
        out[-1] = _row(cells)
        i = k
    return "\n".join(out)


def looks_broken(markdown: str) -> bool:
    """Whether a PDF's text layer is too damaged to check, so the OCR model should read its pages instead."""
    cells = empty = 0
    for line in markdown.splitlines():
        line = line.strip()
        if not line.startswith("|") or _RULE.match(line):
            continue
        for cell in line.strip("|").split("|"):
            cells += 1
            empty += not cell.strip()
    return cells >= BROKEN_MIN_CELLS and empty / cells >= BROKEN_EMPTY_SHARE
