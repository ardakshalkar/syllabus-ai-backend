"""The review PDF: with include=all every finding, not only the critical ones, shows its explanation, quote and fix."""

import io
from datetime import UTC, datetime

from pypdf import PdfReader

from app.services import review_report

LONG = "слово " * 40


def _finding(cid: str, severity: str, n: int) -> dict:
    return {
        "criterion_id": cid,
        "name": f"Criterion {cid}",
        "principle": 1,
        "principle_name": "Course content",
        "severity": severity,
        "status": "Not compliant",
        "evidence": f"Evidence quote {severity} {n}",
        "explanation": f"English explanation {severity} {n}",
        "recommendation": f"English fix {severity} {n}",
        "translations": {
            "ru": {
                "explanation": f"Объяснение {severity} {n}. {LONG}",
                "recommendation": f"Исправление {severity} {n}",
            }
        },
        "texts": None,
    }


def _report(include: str) -> dict:
    findings = [_finding("1.1", "critical", 1)]
    findings += [_finding(f"2.{i}", "major", i) for i in range(1, 6)]
    findings += [_finding(f"3.{i}", "minor", i) for i in range(1, 25)]
    return {
        "semester": "Fall 2026",
        "school_id": None,
        "school_name": "School of Law and Public Administration",
        "include": include,
        "generated_at": datetime(2026, 11, 20, tzinfo=UTC),
        "totals": {
            "found": 1, "checked": 1, "with_critical": 1, "major_only": 0, "minor_only": 0,
            "clean": 0, "cannot_check": 0, "not_checked": 0,
        },  # fmt: skip
        "schools": [],
        "issues": [],
        "courses": [
            {
                "syllabus_id": "x", "course_name": "Course", "school_name": "School of Law and Public Administration",
                "program_name": None, "professor_name": "Prof", "language": "Kazakh",
                "critical": 1, "major": 5, "minor": 24, "findings": findings,
            }
        ],
    }  # fmt: skip


def _text(report: dict, lang: str) -> tuple[str, int]:
    reader = PdfReader(io.BytesIO(review_report.render_pdf(report, lang)))
    return "\n".join(p.extract_text() for p in reader.pages), len(reader.pages)


def test_all_shows_explanations_for_every_severity():
    text, pages = _text(_report("all"), "ru")
    flat = " ".join(text.split())
    for sev in ("critical", "major", "minor"):
        assert f"Объяснение {sev} 1." in flat
    assert "Объяснение minor 24." in flat and "Исправление minor 24" in flat
    assert "Evidence quote major 3" in flat
    assert "English explanation" not in flat  # the translation is used, not the original
    assert pages > 3


def test_all_falls_back_to_the_original_text():
    text, _ = _text(_report("all"), "kk")
    assert "English explanation major 2" in " ".join(text.split())


def test_critical_report_is_unchanged():
    """include=critical keeps the short layout: major findings are a name only."""
    text, pages = _text(_report("critical"), "ru")
    assert "Объяснение major" not in text
    assert "Объяснение critical 1." in " ".join(text.split())
    assert pages <= 3
