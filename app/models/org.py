import uuid
from datetime import datetime

import sqlalchemy as sa
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.enums import FolderStatus, Role
from app.models.base import Base, CreatedAt, UUIDPk, str_enum

course_instructors = sa.Table(
    "course_instructors",
    Base.metadata,
    sa.Column("course_id", sa.ForeignKey("courses.id", ondelete="CASCADE"), primary_key=True),
    sa.Column("user_id", sa.ForeignKey("users.id", ondelete="CASCADE"), primary_key=True),
)


class User(UUIDPk, CreatedAt, Base):
    __tablename__ = "users"

    email: Mapped[str] = mapped_column(sa.String(254), unique=True)
    name: Mapped[str] = mapped_column(sa.String(200))
    title: Mapped[str | None] = mapped_column(sa.String(120))
    department: Mapped[str | None] = mapped_column(sa.String(200))
    school_id: Mapped[uuid.UUID | None] = mapped_column(
        sa.ForeignKey("schools.id", ondelete="SET NULL"), index=True
    )
    external_id: Mapped[str | None] = mapped_column(sa.String(255), unique=True)
    # scrypt hash (app/auth/passwords.py); None: this user cannot sign in with a password.
    password_hash: Mapped[str | None] = mapped_column(sa.String(255))
    is_active: Mapped[bool] = mapped_column(default=True)

    roles: Mapped[list["RoleAssignment"]] = relationship(back_populates="user", lazy="selectin")
    school: Mapped["School | None"] = relationship(lazy="selectin")


class RoleAssignment(UUIDPk, Base):
    """A role, optionally scoped: school_admin → school_id, program_head → program_id."""

    __tablename__ = "role_assignments"
    __table_args__ = (sa.UniqueConstraint("user_id", "role", "school_id", "program_id"),)

    user_id: Mapped[uuid.UUID] = mapped_column(sa.ForeignKey("users.id", ondelete="CASCADE"), index=True)
    role: Mapped[Role] = mapped_column(str_enum(Role))
    school_id: Mapped[uuid.UUID | None] = mapped_column(sa.ForeignKey("schools.id", ondelete="CASCADE"))
    program_id: Mapped[uuid.UUID | None] = mapped_column(sa.ForeignKey("programs.id", ondelete="CASCADE"))

    user: Mapped[User] = relationship(back_populates="roles")


class School(UUIDPk, Base):
    __tablename__ = "schools"

    slug: Mapped[str] = mapped_column(sa.String(60), unique=True)
    name: Mapped[str] = mapped_column(sa.String(200))
    # "drive" (administrators collect syllabi from Drive folders) or "upload" (professors upload their own):
    # app.enums.IntakeMode. A School is in one mode at a time; the other way in is refused.
    intake_mode: Mapped[str] = mapped_column(sa.String(10), default="drive", server_default="drive")


class Program(UUIDPk, Base):
    __tablename__ = "programs"

    slug: Mapped[str] = mapped_column(sa.String(60), unique=True)
    name: Mapped[str] = mapped_column(sa.String(200))
    school_id: Mapped[uuid.UUID] = mapped_column(sa.ForeignKey("schools.id"), index=True)
    degree_level: Mapped[str] = mapped_column(sa.String(40))
    # Educational Program Passport text; criterion 3.4 can only be verified when it is present.
    passport_text: Mapped[str | None] = mapped_column(sa.Text)

    # Set for a program imported from narxoz.edu.kz (`python -m app.cli import-programs`); None for a School's
    # placeholder program, which is where courses read from Google Drive are filed.
    code: Mapped[str | None] = mapped_column(sa.String(20), unique=True)  # e.g. 6B04103, always Latin letters
    site_slug: Mapped[str | None] = mapped_column(sa.String(200))  # narxoz.edu.kz/program/<site_slug>
    titles: Mapped[dict | None] = mapped_column(sa.JSON)  # {"ru": ..., "kk": ..., "en": ...}
    goal: Mapped[dict | None] = mapped_column(sa.JSON)  # the program's goal, same shape
    imported_at: Mapped[datetime | None] = mapped_column(sa.DateTime(timezone=True))
    # Set when someone corrected the outcomes by hand (the site has mistakes): a later import then leaves them alone.
    outcomes_edited_at: Mapped[datetime | None] = mapped_column(sa.DateTime(timezone=True))
    # Set when someone changed the program's name, level or passport by hand: a later import keeps those too.
    details_edited_at: Mapped[datetime | None] = mapped_column(sa.DateTime(timezone=True))
    # Where the outcomes and goal came from: "site" (narxoz.edu.kz) or "passport" (the program passport, which wins:
    # `import-programs` then leaves them alone). Hand edits are marked by outcomes_edited_at either way.
    outcomes_source: Mapped[str] = mapped_column(sa.String(10), default="site", server_default="site")

    outcomes: Mapped[list["ProgramOutcome"]] = relationship(
        order_by="ProgramOutcome.number", cascade="all, delete-orphan", lazy="selectin"
    )
    disciplines: Mapped[list["ProgramDiscipline"]] = relationship(
        order_by="ProgramDiscipline.number", cascade="all, delete-orphan", lazy="selectin"
    )
    passports: Mapped[list["ProgramPassport"]] = relationship(  # noqa: F821
        order_by="ProgramPassport.year", lazy="selectin", viewonly=True
    )

    @property
    def current_passport(self):
        """The passport edition in force, or None; also None when the passports are not loaded (a program just made
        here, which an async session cannot lazy-load for)."""
        if "passports" in sa.inspect(self).unloaded:
            return None
        return next((p for p in self.passports if p.is_current), None)


class ProgramOutcome(UUIDPk, Base):
    """One learning outcome of an educational program (РО ОП n), in the three languages."""

    __tablename__ = "program_outcomes"
    __table_args__ = (sa.UniqueConstraint("program_id", "number"),)

    program_id: Mapped[uuid.UUID] = mapped_column(
        sa.ForeignKey("programs.id", ondelete="CASCADE"), index=True
    )
    number: Mapped[int]  # 1-based, as the program lists them
    text: Mapped[dict] = mapped_column(
        sa.JSON
    )  # {"ru": ..., "kk": ..., "en": ...}; a language may be missing


class ProgramDiscipline(UUIDPk, Base):
    """A course the program lists on its page; later used to tell which programs a syllabus belongs to."""

    __tablename__ = "program_disciplines"

    program_id: Mapped[uuid.UUID] = mapped_column(
        sa.ForeignKey("programs.id", ondelete="CASCADE"), index=True
    )
    number: Mapped[int]  # the order they are listed in; not unique, an import renumbers
    name: Mapped[dict] = mapped_column(sa.JSON)  # {"ru": ..., "kk": ..., "en": ...}
    is_profile: Mapped[bool] = mapped_column(default=False)
    # "site" for a course read from narxoz.edu.kz, "manual" for one added by hand. An import refreshes site rows
    # that nobody edited, keeps edited ones as they are and never touches manual ones.
    source: Mapped[str] = mapped_column(sa.String(10), default="site", server_default="site")
    edited: Mapped[bool] = mapped_column(default=False, server_default=sa.false())


class Course(UUIDPk, Base):
    __tablename__ = "courses"

    slug: Mapped[str] = mapped_column(sa.String(60), unique=True)
    name: Mapped[str] = mapped_column(sa.String(200))
    program_id: Mapped[uuid.UUID] = mapped_column(sa.ForeignKey("programs.id"), index=True)
    credits: Mapped[int]
    # None for a course read from Google Drive: the School's administrators act for it.
    lead_id: Mapped[uuid.UUID | None] = mapped_column(sa.ForeignKey("users.id"), index=True)
    # The Drive folder the syllabus file sits in (a course read from Drive); used to group and filter.
    discipline: Mapped[str | None] = mapped_column(sa.String(200))

    instructors: Mapped[list[User]] = relationship(secondary=course_instructors, lazy="selectin")


class UploadFolder(UUIDPk, CreatedAt, Base):
    """Folder a School uploads into. `drive_folder_id` is where its files land in Google Drive.

    A School registers as many of these per semester as it likes: it makes its own Drive folders, shares them
    with colleagues and with the app's service account, and registers each link here. What the School then
    says about a folder (`status`) is its own claim, and is deliberately not derived from the files in it.
    """

    __tablename__ = "upload_folders"
    __table_args__ = (sa.UniqueConstraint("school_id", "semester", "path"),)

    school_id: Mapped[uuid.UUID] = mapped_column(sa.ForeignKey("schools.id"), index=True)
    path: Mapped[str] = mapped_column(sa.String(300))
    semester: Mapped[str] = mapped_column(sa.String(40))
    drive_folder_id: Mapped[str | None] = mapped_column(sa.String(128))
    status: Mapped[FolderStatus] = mapped_column(str_enum(FolderStatus), default=FolderStatus.not_started)
    declared_at: Mapped[datetime | None] = mapped_column(sa.DateTime(timezone=True))
    declared_by_id: Mapped[uuid.UUID | None] = mapped_column(sa.ForeignKey("users.id"))
    declared_by: Mapped[User | None] = relationship(lazy="selectin")
    # The app's last attempt to read the folder from Drive, and why it failed (None: it was read).
    read_at: Mapped[datetime | None] = mapped_column(sa.DateTime(timezone=True))
    read_error: Mapped[str | None] = mapped_column(sa.Text)
    # Files and course folders inside it that the School excluded: never read in (Drive ids).
    excluded_drive_ids: Mapped[list[str]] = mapped_column(sa.JSON, default=list, server_default="[]")
    # The last listing of the folder from Drive (drive_catalog.Listing), whatever was excluded, and when it was
    # taken: "See inside" and "Choose files" open from it, and a read just after reuses it.
    listing: Mapped[dict | None] = mapped_column(sa.JSON)
    listed_at: Mapped[datetime | None] = mapped_column(sa.DateTime(timezone=True))
