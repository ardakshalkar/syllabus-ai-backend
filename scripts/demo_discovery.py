"""Generate synthetic syllabi in varied layouts and print an AI-132 discovery report.

Run from the backend root: python -m scripts.demo_discovery /tmp/ai132-demo
"""

import argparse
import asyncio
import json
from pathlib import Path

from app.ai.discovery import discover
from docx import Document


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("destination", type=Path)
    args = parser.parse_args()
    # Refuse existing destinations to keep a demo from overwriting user documents.
    args.destination.mkdir(parents=True, exist_ok=False)
    for name in [
        "Algorithms.docx",
        "Fall 2026/Physics/English/course.docx",
        "School/Program/Year 1/Teacher/material.docx",
    ]:
        path = args.destination / name
        path.parent.mkdir(parents=True, exist_ok=True)
        doc = Document()
        for text in [
            "Course information",
            "Synthetic demonstration course",
            "Learning outcomes",
            "LO1: Explain the core concepts",
            "Weekly plan",
            "Week 1: Introduction",
            "Assessment",
            "Exam 100% LO1",
        ]:
            doc.add_paragraph(text)
        doc.save(path)
    doc = Document()
    doc.add_paragraph("Meeting minutes: discuss next year's budget.")
    doc.save(args.destination / "syllabus.docx")
    print(json.dumps(asyncio.run(discover(args.destination)), ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
