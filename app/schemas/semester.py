import uuid
from datetime import date, datetime
from typing import Annotated, Literal

from pydantic import Field, StringConstraints, model_validator

from app.schemas.common import Schema

Name = Annotated[str, StringConstraints(strip_whitespace=True, min_length=3, max_length=40)]


class SemesterOut(Schema):
    id: uuid.UUID
    name: str
    starts_on: date | None
    ends_on: date | None
    is_current: bool
    status: Literal["draft", "open", "closed"] = "open"
    opened_at: datetime | None = None
    # Syllabi, Drive folders and checking sessions that name this semester; one in use cannot be deleted.
    in_use: int = 0
    # Syllabi counted in this semester (not left out by a School) and how many of them the AI has checked.
    syllabi_total: int = 0
    syllabi_checked: int = 0


class SemesterIn(Schema):
    name: Name
    starts_on: date | None = None
    ends_on: date | None = None
    is_current: bool = False
    # draft: prepared by the Provost Office, not yet shown to Schools; open: Schools collect at once.
    status: Literal["draft", "open"] = "open"

    @model_validator(mode="after")
    def _dates_in_order(self) -> "SemesterIn":
        if self.starts_on and self.ends_on and self.ends_on < self.starts_on:
            raise ValueError("The semester must end after it starts")
        if self.is_current and self.status == "draft":
            raise ValueError("A draft semester cannot be the current one; open it first")
        return self


class SemesterPatch(Schema):
    """The name is not here: syllabi, folders and sessions keep it as text, so a rename would orphan them."""

    starts_on: date | None = Field(default=None)
    ends_on: date | None = Field(default=None)
    is_current: bool | None = None
    status: Literal["draft", "open", "closed"] | None = None


class CopyIn(Schema):
    """Copy from an earlier semester into this one. Program passports and outcomes are not per semester, so
    they carry over by themselves."""

    from_semester: str = Field(min_length=1, max_length=40)
    courses: bool = True  # the course lists, with their teachers, each to be confirmed by the School
    folders: bool = False  # the Drive folders' names, without links: Schools make a new folder each semester


class CopyOut(Schema):
    courses: int
    folders: int


class ReadinessItem(Schema):
    kind: Literal["school_without_admin", "program_without_head"]
    school_id: uuid.UUID
    school_name: str
    program_id: uuid.UUID | None = None
    program_name: str | None = None


class ReadinessOut(Schema):
    """Warnings before opening a semester; none of them stops it."""

    items: list[ReadinessItem] = []
