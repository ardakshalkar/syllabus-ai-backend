"""Matrix pages checked by eye against their images (Dec 2026): the grid reader must still read them the same.

    .venv/Scripts/python.exe scripts/passports/regress.py <passports folder>

Run it after any change to matrix_grid.py; each page found that its marks were read wrongly at some point.
"""

import re
import sys
from pathlib import Path

sys.path.insert(0, ".")
sys.path.insert(0, str(Path(__file__).parent))
sys.stdout.reconfigure(encoding="utf-8")

import pypdfium2 as pdfium  # noqa: E402
from matrix_grid import read_page  # noqa: E402

from app.services.program_import import normalize_code  # noqa: E402

# (code, year, header page, checked page, scale, min ink, marks of the marked discipline rows in order)
P06 = [[2, 4, 9]] * 16 + [[2, 4, 7], [1, 4], [9], [1, 2], [1, 2], [1], [8], [8, 11], [11]]
CHECKED = [
    ("6B03104", 2025, 4, 5, 2.0, 10, [[7, 9], [1, 2], [1, 3], [1], [1], [1, 5], [2], [2, 5], [5], [8, 9], [5, 8], [1],
                                      [1], [6, 7], [1, 5], [7, 10], [5], [1], [2]]),
    ("6B04104", 2025, 4, 4, 2.0, 10, [[3, 10, 11], [3], [1, 5], [2, 5, 8], [6], [4, 5], [1, 4], [1], [1, 10], [1, 6],
                                      [1, 5], [2, 4, 5], [2, 7], [2, 5, 7], [8, 9, 12], [1, 5, 7], [4, 7],
                                      [1, 3, 4, 7, 11], [4], [4, 5, 8], [4, 5, 8], [4, 5], [8, 10], [3, 5, 11], [3, 11],
                                      [3, 8, 11], [2, 7, 8], [4, 8, 10]]),
    ("8D04108", 2025, 4, 4, 2.0, 10, [[1, 5, 6, 8], [7, 8], [5, 6], [3, 5, 6, 8], [1, 6, 8], [1, 2, 5], [3], [3, 4],
                                      [1, 6], [7], [6, 8], [5, 8]]),
    ("7M04124", 2024, 3, 3, 2.0, 10, [[1, 2], [1, 2], [1], [1, 4, 5], [2, 3], [11], [1, 2, 7], [9, 10], [5, 6, 10],
                                      [1, 3], [4, 5], [1, 2], [9], [3, 4, 6], [2, 11]]),
    ("7M04129", 2024, 4, 4, 2.0, 10, [[4], [4], [4], [8], [3], [4, 6], [2], [6], [5], [2, 3], [3, 9], [5], [3], [6],
                                      [1, 10], [5, 7, 10], [1, 5, 10], [5, 7], [2, 3], [4], [7, 9], [8], [7, 9], [9],
                                      [10], [4]]),
    ("7M04104", 2025, 4, 4, 4.0, 4, [[1, 2], [2, 7], [2, 7], [7, 8], [7, 8], [7, 8], [2, 7], [1, 4], [1, 3, 6], [3, 11],
                                     [1, 4, 5], [1, 9], [1, 5]]),
    ("6B04125", 2025, 4, 5, 2.0, 10, [[5, 7, 13], [5, 7, 13], [5, 7, 13], [2, 5, 8], [4, 6], [6], [4], [1, 6], [1, 7],
                                      [1, 7], [7], [4, 7], [1, 5], [3, 5, 7], [2, 8, 13], [4, 6, 8, 9], [1, 7, 9, 11],
                                      [1, 7]]),
    ("6B04102", 2025, 4, 4, 2.0, 10, P06),
]
CODE = re.compile(r"\d[ВBМMD]\d{5}")


def find(folder: Path, code: str, year: int) -> Path:
    for pdf in folder.rglob("*.pdf"):
        m = CODE.search(pdf.name)
        if m and normalize_code(m.group(0)) == code and str(year) in pdf.name:
            return pdf
    raise FileNotFoundError(f"{code} {year}")


def main() -> None:
    folder = Path(sys.argv[1])
    failed = 0
    for code, year, head, page, scale, ink, expected in CHECKED:
        doc = pdfium.PdfDocument(str(find(folder, code, year)))
        geometry = None
        if head != page:
            geometry, _ = read_page(doc, head, None, scale, ink)
        _, rows = read_page(doc, page, geometry, scale, ink)
        got = [m for _, m in rows if m]
        if got[: len(expected)] != expected:
            failed += 1
            print(f"FAIL {code} {year} page {page}")
            for i, (e, g) in enumerate(zip(expected, got + [None] * len(expected), strict=False)):
                if e != g:
                    print(f"   row {i + 1}: expected {e} got {g}")
        else:
            print(f"ok   {code} {year} page {page} ({len(expected)} marked rows)")
    print("failed", failed)
    sys.exit(1 if failed else 0)


if __name__ == "__main__":
    main()
