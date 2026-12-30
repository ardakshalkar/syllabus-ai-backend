"""Which syllabi of a semester a number on a screen is about. Every count uses one of these, so that two screens
never disagree without saying why: found = counted + waiting.

- live: the file is in use: still in its Drive folder and not left out. This is "found".
- counted: live, and the one that stands for its course: the AI checks it, and the Analysis page speaks about it.
- waiting: live, but one of several files of a course, until the School says which counts (syllabus_coverage)."""

import sqlalchemy as sa

from app.models import Syllabus


def live() -> sa.ColumnElement[bool]:
    return sa.and_(
        Syllabus.drive_missing_at.is_(None),
        Syllabus.excluded_at.is_(None),
        Syllabus.inclusion != "excluded",
    )


def counted() -> sa.ColumnElement[bool]:
    return sa.and_(live(), Syllabus.inclusion == "active")


def waiting() -> sa.ColumnElement[bool]:
    return sa.and_(live(), Syllabus.inclusion == "pending")
