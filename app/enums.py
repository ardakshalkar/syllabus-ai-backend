"""Enum values match the strings used by the prototype frontend (lib/data.ts) so the UI can bind directly."""

from enum import StrEnum


class Role(StrEnum):
    admin = "admin"  # system administrator: everything provost and KOK see, plus users, roles and the catalog
    provost = "provost"
    school_admin = "school_admin"
    program_head = "program_head"
    kok = "kok"
    professor = "professor"


class FolderStatus(StrEnum):
    """What the School says about its own Drive folder for a semester, as distinct from what was found in it.

    The claim and the count are kept apart on purpose: a School that reports `ready` while the folder holds
    fewer syllabi than it declared is exactly the case the Provost Office needs to see.
    """

    not_started = "Not started"
    filling = "Being filled"
    ready = "Ready for review"


class AiStatus(StrEnum):
    not_checked = "Not checked"
    processing = "Processing"
    checked = "Checked"
    needs_revision = "Needs revision"
    cannot_check = "Cannot check"


class ApprovalStage(StrEnum):
    draft = "Draft"
    ai_checked = "AI Checked"
    professor_revised = "Professor Revised"
    head_review = "Head of Program Review"
    kok_review = "KOK Review"
    approved = "Approved"


class ResultStatus(StrEnum):
    compliant = "Compliant"
    partial = "Partially compliant"
    not_compliant = "Not compliant"
    cannot_verify = "Cannot verify"


ISSUE_STATUSES = (ResultStatus.partial, ResultStatus.not_compliant)


class Severity(StrEnum):
    """How bad a finding is. Any finding on a criterion the rubric marks critical is critical; otherwise
    Not compliant is major and Partially compliant is minor."""

    critical = "critical"
    major = "major"
    minor = "minor"


def severity(status: ResultStatus | str, critical: bool) -> Severity | None:
    """The severity of a criterion result; None when it is no finding (Compliant, Cannot verify)."""
    if status not in ISSUE_STATUSES:
        return None
    if critical:
        return Severity.critical
    return Severity.major if status == ResultStatus.not_compliant else Severity.minor


class EvaluationType(StrEnum):
    deterministic = "Deterministic"
    ai_semantic = "AI semantic"
    external_context = "External context required"


class Trigger(StrEnum):
    provost_session = "Provost session"
    professor_manual = "Professor manual check"
    scheduled_scan = "Scheduled scan"
    upload = "Upload"
    external_ai = (
        "External AI"  # a persons own AI (Claude, ChatGPT) judged it, see app/services/external_checks.py
    )


class RunStatus(StrEnum):
    queued = "Queued"
    processing = "Processing"
    completed = "Completed"
    failed = "Failed"
    cancelled = "Cancelled"


class VersionSource(StrEnum):
    upload = "upload"
    improve = "improve"
    wizard = "wizard"
    seed = "seed"
    drive = "drive"


class IntakeMode(StrEnum):
    """How a School's syllabi reach the system, one way at a time: its administrators collect them from Google
    Drive folders, or its professors upload them themselves (and create their courses as they do)."""

    drive = "drive"
    upload = "upload"


class SessionScope(StrEnum):
    university = "university"
    school = "school"
    program = "program"
    folder = "folder"
    file = "file"


class SessionStatus(StrEnum):
    scheduled = "Scheduled"
    running = "Running"
    paused = "Paused"
    completed = "Completed"
    cancelled = "Cancelled"


class SessionItemStatus(StrEnum):
    queued = "Queued"
    processing = "Processing"
    done = "Done"
    failed = "Failed"
    cancelled = "Cancelled"


class CheckKind(StrEnum):
    """Session wizard checkboxes ("Evaluation configuration" step)."""

    technical = "Technical structure check"
    criteria = "Quality criteria check"
    evidence = "Evidence extraction"
    recommendations = "Recommendations"
    program_alignment = "Program alignment checks"
    library = "Library verification"
