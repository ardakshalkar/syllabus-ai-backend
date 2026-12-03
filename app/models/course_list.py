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
    # Who teaches it, as narxoz.kz addresses, lowercased; the first leads. Optional: an empty list is fine, and the
    # professor is then only known from the syllabus. It decides what the professor sees, never what they may do.
    teachers: Mapped[list[str]] = mapped_column(sa.JSON, default=list, server_default="[]")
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
