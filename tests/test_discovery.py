"""End-to-end discovery with real documents, no databases, credentials or network."""

import asyncio

from app.ai.discovery import discover
from docx import Document
from fpdf import FPDF

TEXT = [
    "Course information",
    "Introduction to computing",
    "Learning outcomes",
    "LO1: Explain algorithms",
    "Weekly plan",
    "Week 1: Algorithms",
    "Assessment",
    "Exam 100% LO1",
    "Course policy",
    "Attendance is required",
]


def write_docx(path):
    path.parent.mkdir(parents=True, exist_ok=True)
    doc = Document()
    for line in TEXT:
        doc.add_paragraph(line)
    doc.save(path)


def test_real_documents_across_layouts(tmp_path):
    layouts = ["flat.docx", "Fall 2026/Physics/EN/course.docx", "School/Program/Year 1/Teacher/unknown.docx"]
    for name in layouts:
        write_docx(tmp_path / name)
    pdf = FPDF()
    pdf.add_page()
    pdf.set_font("Helvetica", size=12)
    for line in TEXT:
        pdf.cell(0, 8, text=line, new_x="LMARGIN", new_y="NEXT")
    pdf.output(str(tmp_path / "course.PDF"))
    doc = Document()
    doc.add_paragraph("Meeting minutes: budget discussion.")
    doc.save(tmp_path / "syllabus.docx")  # misleading filename
    (tmp_path / "broken.docx").write_bytes(b"not a document")
    (tmp_path / "notes.txt").write_text("not a syllabus")
    (tmp_path / "linked.docx").symlink_to(tmp_path / "flat.docx")
    (tmp_path / "loop").symlink_to(tmp_path, target_is_directory=True)
    write_docx(tmp_path / "~$locked.docx")
    report = asyncio.run(discover(tmp_path))
    assert report["counts"] == {"syllabus": 4, "needs_review": 1, "unreadable": 1}
    for d in report["documents"]:
        if d["status"] == "syllabus":
            assert d["outcomes"][0]["code"] == "LO1"
            assert d["weeks"][0]["number"] == 1
            assert "assessment" in d["sections"]
    assert next(d for d in report["documents"] if d["path"] == "syllabus.docx")["status"] == "needs_review"


def test_invalid_root(tmp_path):
    import pytest

    path = tmp_path / "file.txt"
    path.write_text("file")
    with pytest.raises(ValueError, match="directory"):
        asyncio.run(discover(path))


def test_ai_uses_structure_reader(tmp_path, monkeypatch):
    import sys
    from types import SimpleNamespace

    from app.ai.extraction import parse_lines

    (tmp_path / "source.pdf").write_bytes(b"model reader fixture")
    calls = []
    provider = object()

    async def read(path, llm):
        calls.append((path.name, llm))
        return parse_lines([(line, False) for line in TEXT]), "markdown-llm-1"

    monkeypatch.setitem(sys.modules, "app.ai.llm", SimpleNamespace(get_structure_llm=lambda: provider))
    monkeypatch.setitem(
        sys.modules,
        "app.ai.structure",
        SimpleNamespace(
            EXTRACTOR="markdown-llm-1", wanted_extractor=lambda: "markdown-llm-1", read_syllabus=read
        ),
    )
    result = asyncio.run(discover(tmp_path, ai=True))
    assert calls == [("source.pdf", provider)]
    assert result["documents"][0]["extractor"] == "markdown-llm-1"
    assert result["counts"]["syllabus"] == 1
