"""Read the program passports (scanned PDFs) into the bundle `python -m app.cli import-passports` loads.

    .venv/Scripts/python.exe scripts/passports/read.py <passports folder> var/passports.json [--no-outcomes]

For every PDF under the folder (file names like "Паспорт ОП 6В03104 Международные отношения 2025.pdf"):
- the achievability matrix is read by its grid (matrix_grid.py), with no model: the vision model put marks in
  the neighbouring column on two copies of the same page, which no later check would catch;
- the goal and outcomes on the pages before the matrix are read with the OCR vision model (OCR_MODEL), about
  $0.005 a passport; a passport already in the output file is not read again.
The matrix pages run from the first page naming the matrix to the page before the discipline catalog. A file where
most rows come out unmarked has small marks (the EMBA scans) and is read again at twice the resolution.
"""

import argparse
import asyncio
import base64
import io
import json
import re
import sys
from pathlib import Path

sys.path.insert(0, ".")
sys.path.insert(0, str(Path(__file__).parent))
sys.stdout.reconfigure(encoding="utf-8")

import pypdfium2 as pdfium  # noqa: E402
from matrix_grid import read_page  # noqa: E402

from app.services.program_import import normalize_code  # noqa: E402

CODE = re.compile(r"\d[ВBМMD]\d{5}")
YEAR = re.compile(r"20\d\d")

OUTCOME_PROMPT = """These are the first pages of a university educational program passport. Return the program's
code, its goal and every program learning outcome (РО/ОН/LO n) in Russian, Kazakh and English as printed.
Copy the texts exactly; leave a language empty if it is not printed."""
TEXT3 = {
    "type": "object",
    "additionalProperties": False,
    "required": ["ru", "kk", "en"],
    "properties": {k: {"type": "string"} for k in ("ru", "kk", "en")},
}
OUTCOME_SCHEMA = {
    "type": "object",
    "additionalProperties": False,
    "required": ["code", "goal", "outcomes"],
    "properties": {
        "code": {"type": "string"},
        "goal": TEXT3,
        "outcomes": {
            "type": "array",
            "items": {
                "type": "object",
                "additionalProperties": False,
                "required": ["number", "text"],
                "properties": {"number": {"type": "integer"}, "text": TEXT3},
            },
        },
    },
}


def page_texts(doc) -> list[str]:
    out = []
    for i in range(len(doc)):
        tp = doc[i].get_textpage()
        out.append(tp.get_text_range().lower())
    return out


def matrix_pages(texts: list[str]) -> tuple[int, int] | None:
    first = next((i for i, t in enumerate(texts, 1) if "матриц" in t or "reachability" in t), None)
    if first is None:
        return None
    catalog = next((i for i, t in enumerate(texts, 1) if i > first and ("каталог" in t or "catalog" in t)), None)
    return first, (catalog or len(texts) + 1) - 1


def read_matrix(doc, first: int, last: int) -> tuple[list[dict], bool]:
    def read_all(scale: float, min_ink: int) -> list[dict]:
        geometry, rows = None, []
        for pn in range(first, last + 1):
            geometry, got = read_page(doc, pn, geometry, scale, min_ink)
            rows += [{"page": pn, "text": text, "outcomes": marks} for text, marks in got]
        return rows

    rows = read_all(2.0, 10)
    marked = [r["outcomes"] for r in rows if r["outcomes"] is not None]
    hi_res = bool(marked) and sum(1 for m in marked if not m) > len(marked) / 3
    if hi_res:
        rows = read_all(4.0, 4)
    # Headings (outcomes None) are not disciplines; a matrix printed twice keeps its first reading of each row.
    seen, out = set(), []
    for r in rows:
        key = r["text"][:60]
        if r["outcomes"] is None or key in seen:
            continue
        seen.add(key)
        out.append(r)
    return out, hi_res


async def read_outcomes(path: Path, pages: list[int]) -> tuple[dict, float]:
    import openai

    from app.ai.llm import api_key, usage_cost
    from app.config import get_settings

    s = get_settings()
    doc = pdfium.PdfDocument(str(path))
    content: list = [{"type": "text", "text": OUTCOME_PROMPT}]
    for p in pages:
        image = doc[p - 1].render(scale=150 / 72).to_pil().convert("L")
        buf = io.BytesIO()
        image.save(buf, "JPEG", quality=82)
        url = "data:image/jpeg;base64," + base64.b64encode(buf.getvalue()).decode()
        content.append({"type": "image_url", "image_url": {"url": url}})
    client = openai.AsyncOpenAI(base_url=s.llm_base_url, api_key=api_key(), timeout=300)
    r = await client.chat.completions.create(
        model=s.ocr_model,
        messages=[{"role": "user", "content": content}],
        temperature=0,
        max_tokens=16384,
        response_format={
            "type": "json_schema",
            "json_schema": {"name": "passport", "strict": True, "schema": OUTCOME_SCHEMA},
        },
    )
    return json.loads(r.choices[0].message.content), usage_cost(r.usage) or 0.0


async def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("folder", type=Path)
    parser.add_argument("out", type=Path)
    parser.add_argument("--no-outcomes", action="store_true", help="read only the matrices (no paid model calls)")
    args = parser.parse_args()
    old = {}
    if args.out.exists():
        old = {(p["code"], p["year"]): p for p in json.loads(args.out.read_text(encoding="utf-8"))["passports"]}
    passports, cost = [], 0.0
    gate = asyncio.Semaphore(6)

    async def one(pdf: Path) -> dict | None:
        nonlocal cost
        m, y = CODE.search(pdf.name), YEAR.search(pdf.name)
        if not m or not y:
            print("skipped (no code or year in the name):", pdf.name)
            return None
        code, year = normalize_code(m.group(0)), int(y.group(0))
        doc = pdfium.PdfDocument(str(pdf))
        span = matrix_pages(page_texts(doc))
        if span is None:
            print("skipped (no matrix page):", pdf.name)
            return None
        rows, hi_res = read_matrix(doc, *span)  # in this thread: pdfium corrupts its heap when used from two
        item = {"code": code, "year": year, "file": pdf.name, "title": pdf.stem, "matrix_pages": list(span),
                "hi_res": hi_res, "rows": rows, "goal": None, "outcomes": []}
        before = old.get((code, year))
        if before and before.get("outcomes"):
            item["goal"], item["outcomes"] = before["goal"], before["outcomes"]
        elif not args.no_outcomes:
            async with gate:
                data, c = await read_outcomes(pdf, list(range(1, span[0])))
            cost += c
            item["goal"], item["outcomes"] = data["goal"], data["outcomes"]
        width = max((n for r in rows for n in r["outcomes"]), default=0)
        print(f"{code} {year}: {len(rows)} rows, marks up to РО {width}, {len(item['outcomes'])} outcomes"
              f"{' (hi-res)' if hi_res else ''}")
        return item

    results = await asyncio.gather(*(one(p) for p in sorted(args.folder.rglob("*.pdf"))))
    passports = [r for r in results if r]
    args.out.write_text(json.dumps({"passports": passports}, ensure_ascii=False, indent=1), encoding="utf-8")
    print(f"{len(passports)} passports written to {args.out}; outcome reading cost ${cost:.3f}")


if __name__ == "__main__":
    asyncio.run(main())
