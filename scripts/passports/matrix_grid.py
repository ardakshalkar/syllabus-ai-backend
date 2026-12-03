"""Read an achievability-matrix page by its grid.

Rows: bands between the image's horizontal rulings, cut further between row numbers where a ruling is too faint.
Columns: the header labels (ОН/РО/ON n) in the PDF text layer, each label's own position where it was read and a
fitted line where it was not. Marks: blobs of ink in each column strip once the rulings are removed, placed into the
row band that holds their centre.
Usage: python matrix_grid.py <pdf> <page> [<page> ...]"""

import re
import statistics
import sys

import numpy as np
import pypdfium2 as pdfium

sys.stdout.reconfigure(encoding="utf-8")
SCALE = 2.0
HEAD = re.compile(r"(?:OH|ОН|PO|РО|ON|0H|OI)\s?(\d{1,2}|З|И)")
MARKS = set("♦•*●◆+фФ✓√")
# What the last read_page drew its conclusions from, for the review overlay: page image scale, bands, centres.
LAST: dict = {}


def runs(flags: np.ndarray, gap: int = 3) -> list[list[int]]:
    out: list[list[int]] = []
    for i in np.where(flags)[0]:
        if out and i - out[-1][-1] <= gap:
            out[-1].append(int(i))
        else:
            out.append([int(i)])
    return out


def rulings(dark: np.ndarray, share: float) -> list[int]:
    lines: list[int] = []
    for g in runs(dark.mean(axis=1) > share):
        # A run thicker than a ruling is a shaded band (a cycle heading): its top and bottom edges are both lines.
        lines += [g[0], g[-1]] if len(g) > 10 else [sum(g) // len(g)]
    return lines


def split_by_numbers(bands, chars, table_left: int, scale: float):
    """Bands holding several numbered rows (the ruling between them too faint to find) cut between the row
    numbers in the № column, corrected by how far a number usually sits from its row's centre."""

    def numbers(top, bottom):
        mids: list[float] = []
        for c in chars:
            mid = (c[3] + c[4]) / 2
            if c[0].isdigit() and c[1] < table_left + 18 * scale and top <= mid <= bottom:
                if not mids or abs(mids[-1] - mid) >= 4 * scale:
                    mids.append(mid)
        return sorted(mids)

    # The bottom of every cycle-heading line: a heading with no ruling under it shares a band with the first row.
    text = "".join(c[0] for c in chars)
    heading_bottoms = [chars[m.start()][4] for m in re.finditer(r"(?i)цикл|cycle", text)]

    found = [(top, bottom, numbers(top, bottom)) for top, bottom in bands]
    shifts = [(top + bottom) / 2 - n[0] for top, bottom, n in found if len(n) == 1 and bottom - top < 40 * scale]
    shift = statistics.median(shifts) if shifts else 0.0
    out = []
    for top, bottom, mids in found:
        above = [y for y in heading_bottoms if top < y < bottom and mids and y < mids[0] - 2 * scale]
        if above:
            cut = int(max(above) + 2 * scale)
            out.append((top, cut))
            top = cut
        if len(mids) < 2:
            out.append((top, bottom))
            continue
        cuts = [int((x + y) / 2 + shift) for x, y in zip(mids, mids[1:], strict=False)]
        edges = [top, *cuts, bottom]
        out += list(zip(edges, edges[1:], strict=False))
    return out


def ink(cell: np.ndarray) -> int:
    """Ink in a cell that is not a ruling: pixel columns or rows dark almost across the cell are lines; a cell
    filled dark (some passports shade the marked cells) counts whole."""
    if not cell.size:
        return 0
    if cell.mean() > 0.5:
        return int(cell.size)
    cell = cell.copy()
    cell[:, cell.mean(axis=0) > 0.85] = False
    cell[cell.mean(axis=1) > 0.85, :] = False
    return int(cell.sum())


def snap(centres: list[float], b: float, table: np.ndarray) -> list[float]:
    """Column centres moved to the middle of the cells the vertical rulings bound: the labels only say roughly
    where a column is. Cells are taken in order, one per column, while a cell lies near where the labels put its
    column; a column with no such cell keeps the labels' position."""
    frac = table.mean(axis=0)
    xs = [sum(g) / len(g) for g in runs(frac > 0.3, gap=2)]
    cells = [((lx + rx) / 2) for lx, rx in zip(xs, xs[1:], strict=False) if 0.6 * b < rx - lx < 1.4 * b]

    def assign(predicted: list[float]) -> list[float | None]:
        got: list[float | None] = []
        used = -1
        for c in predicted:
            near = [i for i, m in enumerate(cells) if i > used and abs(m - c) < 0.6 * b]
            if near:
                used = min(near, key=lambda i: abs(cells[i] - c))
                got.append(cells[used])
            else:
                got.append(None)
        return got

    got = assign(centres)
    shifts = [g - c for g, c in zip(got, centres, strict=True) if g is not None]
    if shifts and None in got:  # the labels drift: move every column by the usual correction and try again
        shift = statistics.median(shifts)
        got = assign([c + shift for c in centres])
        return [g if g is not None else c + shift for g, c in zip(got, centres, strict=True)]
    return [g if g is not None else c for g, c in zip(got, centres, strict=True)]


def read_page(doc, pn: int, geometry=None, scale: float = SCALE, min_ink: int = 10):
    """(geometry, rows). `geometry` (column centres and width in page points) carries over to a page without a
    header; each row is (text left of the outcome columns, marked outcome numbers or None for a heading)."""
    page = doc[pn - 1]
    _, h = page.get_size()
    img = np.asarray(page.render(scale=scale).to_pil().convert("L"))
    dark = img < 150
    tp = page.get_textpage()
    chars = []
    for i in range(tp.count_chars()):
        x0, y0, x1, y1 = tp.get_charbox(i)
        chars.append((tp.get_text_range(i, 1), x0 * scale, x1 * scale, (h - y1) * scale, (h - y0) * scale))
    text = "".join(c[0] for c in chars)
    heads: dict[int, list[float]] = {}
    for m in HEAD.finditer(text):
        g = m.group(1)
        n = 3 if g == "З" else 11 if g == "И" else int(g)
        heads.setdefault(n, []).append(chars[m.start()][1])
    if len(heads) >= 3:
        centres, b = columns(heads, chars)
        geometry = ([c / scale for c in centres], b / scale)
    elif geometry is None:
        return None, []
    centres, b = [c * scale for c in geometry[0]], geometry[1] * scale
    table_left = int(min(c[1] for c in chars if c[0].strip()))
    ys = rulings(dark[:, table_left : int(centres[-1] + b / 2)], 0.5)
    centres = snap(centres, b, dark[ys[0] : ys[-1]] if len(ys) > 1 else dark)
    bands = [(t, btm) for t, btm in split_by_numbers(list(zip(ys, ys[1:], strict=False)), chars, table_left, scale)
             if btm - t >= 6 * scale]
    LAST.clear()
    LAST.update(scale=scale, bands=[], centres=centres, half=b * 0.3)
    rows = []
    for top, bottom in bands:
        band = [c for c in chars if top <= (c[3] + c[4]) / 2 <= bottom]
        left = re.sub(r"\s+", " ", "".join(c[0] for c in band if c[1] < centres[0] - b * 0.5)).strip()
        low = left.lower()
        if not left or "наименование" in low or "name of" in low or "цикл" in low or "cycle" in low:
            continue  # the header row or a cycle heading
        # A heading in a merged cell (practice, final attestation) runs its text over the outcome columns.
        over = "".join(c[0] for c in band if c[1] > centres[0] - b * 0.5 and c[0] not in MARKS)
        if re.search(r"[^\W\d_]{3,}", over):
            rows.append((left, None))
            continue
        marked = []
        edge = int(2 * scale)
        for n, cx in enumerate(centres, start=1):
            cell = dark[top + edge : bottom - edge, int(cx - b * 0.3) : int(cx + b * 0.3)]
            if ink(cell) > min_ink * (scale / 2) ** 2:
                marked.append(n)
        LAST["bands"].append((top, bottom, marked))
        rows.append((left, marked))
    return geometry, rows


def columns(heads, chars) -> tuple[list[float], float]:
    """Centre of each outcome column and the column pitch. OCR misreads some label numbers ("PO 1" as "11"), so
    the labels kept are those on the line most of them agree with; a column keeps its own label's position
    (columns are not always even) and takes the line's where its label was lost."""
    points = [(n, x) for n, xs in heads.items() for x in xs]
    best: list[tuple[int, float]] = []
    for i, (n1, x1) in enumerate(points):
        for n2, x2 in points[i + 1 :]:
            if n2 == n1 or (x2 - x1) / (n2 - n1) <= 10:
                continue
            b = (x2 - x1) / (n2 - n1)
            a = x1 - b * n1
            inliers = [(n, x) for n, x in points if abs(a + b * n - x) < 0.25 * b]
            if len({n for n, _ in inliers}) > len({n for n, _ in best}):
                best = inliers
    b, a = np.polyfit([n for n, _ in best], [x for _, x in best], 1)
    count = max(n for n, _ in best)
    own = {n: statistics.median(x for m, x in best if m == n) for n, _ in best}
    # A label's own position where it is close to the line (uneven columns), the line's otherwise.
    starts = [own[n] if n in own and abs(own[n] - (a + b * n)) < 0.15 * b else a + b * n for n in range(1, count + 1)]
    # Marks sit about mid-column; the label starts a little right of the column's left border.
    marks_x = [c[1] for c in chars if c[0] in MARKS and c[1] > a]
    offs = [((x - a + b / 2) % b) - b / 2 for x in marks_x]
    off = statistics.median(offs) if offs else 0.3 * b
    return [s + off for s in starts], b


if __name__ == "__main__":
    doc = pdfium.PdfDocument(sys.argv[1])
    geometry = None
    for pn in map(int, sys.argv[2:]):
        geometry, rows = read_page(doc, pn, geometry)
        print(f"== page {pn}: {geometry and len(geometry[0])} outcome columns, {len(rows)} rows")
        for left, marks in rows:
            print(f"  {marks!s:16} {left[:100]}")
