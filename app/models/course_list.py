import uuid
from datetime import datetime

import sqlalchemy as sa
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base, CreatedAt, UUIDPk


class SemesterCourse(UUIDPk, CreatedAt, Base):
    """A course a School says it teaches in a semester, in one program: the list a syllabus is expected for.

    The School fills it on the screen, through a connected AI (MCP) or from a file; a study plan only offers a draft.
    A course is kept by its key (services/course_list.course_key: its code, or its title when it has none), so loading
    the file again updates the row in place and keeps the syllabi people linked to it. `retake` is only a mark.
    """

    __tablename__ = "semester_courses"
    __table_args__ = (sa.UniqueConstraint("semester", "program_id", "course_key"),)

    semester: Mapped[str] = mapped_column(sa.String(40), index=True)  # the name, as syllabi keep it
    program_id: Mapped[uuid.UUID] = mapped_column(
        sa.ForeignKey("programs.id", ondelete="CASCADE"), index=True
    )
    course_key: Mapped[str] = mapped_column(sa.String(200))
    code: Mapped[str | None] = mapped_column(sa.String(60))
    title: Mapped[str] = mapped_column(sa.String(300))
    names: Mapped[dict | None] = mapped_column(sa.JSON)  # {"ru": ..., "kk": ..., "en": ...}, for matching
    credits: Mapped[float | None] = mapped_column(sa.Float)
    retake: Mapped[bool] = mapped_column(default=False, server_default=sa.false())
    source: Mapped[str] = mapped_column(sa.String(10), default="web")  # web | mcp | file | plan | api | copy
    # Who teaches it: [{"email": narxoz.kz address, lowercased; "lang": "kk" | "ru" | "en" | None (the stream);
    # "lead": bool (a mark only)}]. Optional: an empty list is fine. A teacher named here sees the course and may
    # submit its syllabus (services/approval.py); the rows of one course (same key, same teaching School) in several
    # programs carry the same teachers, saved together.
    teachers: Mapped[list[dict]] = mapped_column(sa.JSON, default=list, server_default="[]")
    # The School that teaches the course, when it is not the program's (a service course): its administrator assigns
    # the teachers. None: the program's School.
    teaching_school_id: Mapped[uuid.UUID | None] = mapped_column(
        sa.ForeignKey("schools.id", ondelete="SET NULL")
    )
    # False for a row copied from the previous semester until the School confirms it (or edits it).
    confirmed: Mapped[bool] = mapped_column(default=True, server_default=sa.true())
    created_by: Mapped[uuid.UUID | None] = mapped_column(sa.ForeignKey("users.id", ondelete="SET NULL"))
    updated_at: Mapped[datetime | None] = mapped_column(sa.DateTime(timezone=True))


class SemesterCourseLink(CreatedAt, Base):
    """A person's word about a syllabus and a course of the list: it is that course (`linked`), or it is not
    (`linked` false), whatever the automatic matching by code and title says."""

    __tablename__ = "semester_course_links"

    semester_course_id: Mapped[uuid.UUID] = mapped_column(
        sa.ForeignKey("semester_courses.id", ondelete="CASCADE"), primary_key=True
    )
    syllabus_id: Mapped[uuid.UUID] = mapped_column(
        sa.ForeignKey("syllabi.id", ondelete="CASCADE"), primary_key=True, index=True
    )
    linked: Mapped[bool] = mapped_column(default=True)
    user_id: Mapped[uuid.UUID | None] = mapped_column(sa.ForeignKey("users.id", ondelete="SET NULL"))
