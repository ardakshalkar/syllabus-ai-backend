"""AI-132: read-only local discovery, independent of folder naming conventions."""

import argparse
import asyncio
import json
from pathlib import Path
from typing import Any

from app.ai.extraction import ExtractionError, extract
from app.ai.types import ExtractedContent


def describe(content: ExtractedContent) -> dict[str, Any]:
    # Filenames alone are not evidence that a document is a syllabus.
    signals = []
    if content.outcomes:
        signals.append("learning outcomes")
    if content.weeks:
        signals.append("weekly plan")
    if content.assessments:
        signals.append("assessment tasks")
    if len(content.sections) >= 3:
        signals.append("multiple syllabus sections")
    return {
        "status": "syllabus" if len(signals) >= 2 else "needs_review",
        "evidence": signals,
        "language": content.language,
        "headings": content.headings,
        "sections": content.sections,
        "outcomes": [o.model_dump() for o in content.outcomes],
        "weeks": [w.model_dump() for w in content.weeks],
        "assessments": [a.model_dump() for a in content.assessments],
    }


def candidates(root: Path):
    """No folder assumptions, no symlinks (including symlinked parent directories)."""
    for directory, dirs, files in root.walk(follow_symlinks=False):
        dirs[:] = sorted(d for d in dirs if not (directory / d).is_symlink())
        for name in sorted(files):
            path = directory / name
            if path.is_symlink() or name.startswith("~$"):
                continue
            if path.suffix.lower() in {".pdf", ".docx"}:
                yield path


async def discover(root: Path, *, ai: bool = False) -> dict[str, Any]:
    root = await asyncio.to_thread(root.resolve, strict=True)
    if not await asyncio.to_thread(root.is_dir):
        raise ValueError("root must be a directory")
    llm = None
    if ai:
        from app.ai.llm import get_structure_llm
        from app.ai.structure import EXTRACTOR, read_syllabus, wanted_extractor

        if wanted_extractor() != EXTRACTOR:
            raise ValueError("AI mode requires STRUCTURE_EXTRACTION=true and a non-fake LLM_PROVIDER")
        llm = get_structure_llm()
    documents = []
    for path in await asyncio.to_thread(lambda: list(candidates(root))):
        record: dict[str, Any] = {"path": path.relative_to(root).as_posix()}
        try:
            if ai:
                content, extractor = await read_syllabus(path, llm)
                record["extractor"] = extractor
            else:
                content = await asyncio.to_thread(extract, path)
                record["extractor"] = "offline-lines"
            record.update(describe(content))
        except (ExtractionError, OSError) as exc:
            record.update(status="unreadable", error=str(exc))
        documents.append(record)
    return {
        "mode": "ai" if ai else "offline",
        "documents": documents,
        "counts": {
            s: sum(d["status"] == s for d in documents) for s in ("syllabus", "needs_review", "unreadable")
        },
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("root", type=Path)
    parser.add_argument(
        "--ai", action="store_true", help="Use the configured structure model; may call an external service"
    )
    args = parser.parse_args()
    try:
        result = asyncio.run(discover(args.root, ai=args.ai))
    except (ValueError, OSError) as exc:
        parser.exit(2, f"{exc}\n")
    print(json.dumps(result, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
