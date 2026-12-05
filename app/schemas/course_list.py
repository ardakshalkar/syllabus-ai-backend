"""The course list of a semester (services/course_list.py)."""

import uuid
from datetime import datetime
from typing import Annotated, Literal

from pydantic import Field, StringConstraints

from app.schemas.common import Schema

Lang = Literal["kk", "ru", "en"]


class TeacherIn(Schema):
    email: str = Field(max_length=254)
    lang: Lang | None = None  # the language stream; None: not said
    lead: bool = False  # a mark only: who leads the stream


# Who teaches the course: addresses (the first leads, no language) or {email, lang, lead}. None leaves them as they
# are; [] removes them. Only the administrator of the School that teaches the course may set them.
Teachers = list[Annotated[str, StringConstraints(strip_whitespace=True, max_length=254)] | TeacherIn] | None


class ListSyllabus(Schema):
    id: uuid.UUID
    name: str  # the course name, as Drive or the upload gave it
    language: str | None = None
    # how it is this course: a person linked it, the code or title in its header table, or its Drive course name
    how: Literal["linked", "code", "title", "name", "found"] = "found"
    program_ids: list[uuid.UUID] = []  # the real programs its course is linked to


class ListTeacher(Schema):
    email: str
    name: str | None = (
        None  # None: nobody has an account with this address yet (one is made at first sign-in)
    )
    lang: Lang | None = None  # the language stream they teach; None: not said
    lead: bool = False


class CourseProgramRef(Schema):
    program_id: uuid.UUID
    code: str | None
    name: str
    school_id: uuid.UUID
    school_name: str


class ListCourse(Schema):
    id: uuid.UUID
    program_id: uuid.UUID
    code: str | None
    title: str
    names: dict[str, str] = {}
    credits: float | None
    retake: bool
    source: str
    teachers: list[ListTeacher] = []  # optional; leads first
    # The School that teaches the course (None: the program's) and whether this person may assign its teachers.
    teaching_school_id: uuid.UUID | None = None
    can_assign: bool = False
    confirmed: bool = True  # false: copied from the previous semester, not yet confirmed by the School
    # Who put the course in the list and when (`source` says how); None when nobody is known, e.g. a deleted account.
    added_by: ListTeacher | None = None
    added_at: datetime | None = None
    syllabi: list[ListSyllabus] = []


class ListProgram(Schema):
    program_id: uuid.UUID
    code: str | None
    name: str
    loaded: bool  # the School has put at least one course in its list
    can_edit: bool
    # Where a draft of the list can come from: an active study plan, else the program's passport; None: neither.
    draft: Literal["plan", "passport"] | None = None
    courses: list[ListCourse] = []
    found: list[ListSyllabus] = []  # no list yet: the syllabi of this program stand for it
    expected: int = 0
    covered: int = 0


class ListSchool(Schema):
    school_id: uuid.UUID
    school_name: str
    can_edit: bool
    programs: list[ListProgram] = []
    found: list[ListSyllabus] = []  # syllabi of no known program, while the School has no list
    not_in_list: list[ListSyllabus] = []  # syllabi of a program with a list that match none of its courses
    programs_loaded: int = 0
    expected: int = 0
    covered: int = 0
    missing: int = 0
    loaded: bool = False  # every program shown has a list


class CourseListOut(Schema):
    semester: str
    schools: list[ListSchool] = []
    expected: int = 0
    covered: int = 0
    missing: int = 0


class CourseIn(Schema):
    semester: str = Field(min_length=1, max_length=40)
    program_id: uuid.UUID
    code: str | None = Field(default=None, max_length=60)
    title: str = Field(min_length=1, max_length=300)
    names: dict[str, str] | None = None
    credits: float | None = Field(default=None, ge=0, le=60)
    retake: bool = False
    teachers: Teachers = None
    teaching_school_id: uuid.UUID | None = (
        None  # a course found in another program: the School that teaches it
    )


class CoursePatch(Schema):
    code: str | None = Field(default=None, max_length=60)
    title: str | None = Field(default=None, min_length=1, max_length=300)
    credits: float | None = Field(default=None, ge=0, le=60)
    retake: bool | None = None
    teachers: Teachers = None
    teaching_school_id: uuid.UUID | None = None  # null: the program's School teaches it
    confirmed: bool | None = None


class RowIn(Schema):
    program_id: uuid.UUID
    code: str | None = Field(default=None, max_length=60)
    title: str = Field(min_length=1, max_length=300)
    names: dict[str, str] | None = None
    credits: float | None = Field(default=None, ge=0, le=60)
    retake: bool = False
    teachers: Teachers = None


class ConfirmIn(Schema):
    """Confirm the copied courses of one program, or of every program of a School this person may change."""

    semester: str = Field(min_length=1, max_length=40)
    program_id: uuid.UUID | None = None
    school_id: uuid.UUID | None = None


class MyFolder(Schema):
    path: str
    link: str | None = None


class MyCourse(Schema):
    """A course of the list that names this person as a teacher (GET /course-list/mine)."""

    id: uuid.UUID
    semester: str
    code: str | None
    title: str
    program_id: uuid.UUID
    program_name: str
    school_id: uuid.UUID
    school_name: str
    intake_mode: str  # drive: the syllabus goes into the School's Drive folder; upload: in the app
    leads: bool  # marked as a lead of one of its streams
    teachers: list[ListTeacher] = []
    syllabi: list[ListSyllabus] = []
    folders: list[MyFolder] = []


class RowsIn(Schema):
    """Several courses at once (a draft from a study plan); a course already in the list is updated."""

    semester: str = Field(min_length=1, max_length=40)
    rows: list[RowIn] = Field(max_length=1000)
    source: Literal["plan", "passport", "web", "mcp", "api"] = "web"


class FileIn(Schema):
    semester: str = Field(min_length=1, max_length=40)
    school_id: uuid.UUID
    csv: str = Field(
        description=(
            "rows of `program,code,title,credits,retake,teacher` separated by commas, semicolons or tabs; the first "
            "row names the columns. `teacher` is optional: narxoz.kz addresses, several separated by spaces, the lead "
            "first. For every program in the file, the file is its whole list: a course not in it is removed"
        ),
        max_length=500_000,
    )


class FileRow(Schema):
    line: int
    program: str
    program_id: uuid.UUID | None = None
    code: str | None = None
    title: str | None = None
    credits: float | None = None
    retake: bool = False
    teachers: list[str] | None = (
        None  # None: the file has no teacher column (or this person may not set them)
    )
    action: Literal["add", "update", "same", "error"]
    error: str | None = None
    warning: str | None = None  # e.g. "teachers ignored": only the teaching School's administrator sets them


class FileRemoved(Schema):
    id: uuid.UUID
    program_id: uuid.UUID
    code: str | None
    title: str


class FilePreview(Schema):
    rows: list[FileRow] = []
    removed: list[FileRemoved] = []
    added: int = 0
    updated: int = 0
    same: int = 0
    errors: int = 0


class LinkIn(Schema):
    syllabus_id: uuid.UUID
    linked: bool = True  # false: this syllabus is not this course, whatever its name says


class PlanDraftCourse(Schema):
    code: str | None
    title: str
    names: dict[str, str] = {}
    credits: float | None
    elective_group: str | None = None
    intake_year: int | None = None  # None for a passport's discipline: the passport does not say
    # None for a passport's discipline, and for an elective a plan lists with no year or term (its converter kept the
    # options apart from the slots they fill): offered with the plan's intake, for the School to tick.
    year: int | None = None
    term: int | None = None  # 1 or 2 within the year; given only when the draft has every term
    # Taught this semester, by the plan: its year of study and term are the ones the plan's intake is in now.
    this_term: bool = False
    in_list: bool = False


class PlanDraft(Schema):
    program_id: uuid.UUID
    semester: str
    supported: bool  # False: the semester's name says neither fall nor spring
    first_year_missing: bool = False
    # "passport": the program has no study plan, so these are all the disciplines of its passport's matrix, of every
    # year and term; the School ticks the ones taught this semester.
    source: Literal["plan", "passport"] = "plan"
    # True when the semester's name says neither fall nor spring: then every course of the study plans is offered,
    # of every year and term, none ticked, and the School ticks the ones taught.
    all_terms: bool = False
    passport_year: int | None = None
    courses: list[PlanDraftCourse] = []


class SearchHit(Schema):
    """A course of other programs' lists this semester, to add to one more program (GET /course-list/search)."""

    code: str | None
    title: str
    names: dict[str, str] = {}
    credits: float | None
    teaching_school_id: uuid.UUID
    teaching_school_name: str
    programs: list[CourseProgramRef] = []
    teachers: list[ListTeacher] = []


class TeachingCourse(Schema):
    """One course a School teaches this semester, however many programs list it (GET /course-list/teaching)."""

    course_ids: list[uuid.UUID]  # its rows, one per program; a change of teachers is saved to all of them
    code: str | None
    title: str
    credits: float | None
    programs: list[CourseProgramRef] = []
    teachers: list[ListTeacher] = []
    confirmed: bool = True  # false while any of its rows is a copy the School has not confirmed
    syllabi: int = 0  # syllabi found for it, in any of its programs
    can_assign: bool = False


class TeachingOut(Schema):
    semester: str
    school_id: uuid.UUID
    courses: list[TeachingCourse] = []
    assigned: int = 0  # courses with at least one teacher


class LoadIn(Schema):
    semester: str = Field(min_length=1, max_length=40)
    school_id: uuid.UUID  # the School that teaches the courses
    csv: str = Field(
        description=(
            "the teaching load from a department: rows of `code,title,teacher,lang,lead` separated by commas, "
            "semicolons or tabs; the first row names the columns. One row per stream: `teacher` holds narxoz.kz "
            "addresses, `lang` kk/ru/en, `lead` yes/no. Each course in the file gets exactly the teachers of its rows; "
            "courses not in the file keep theirs"
        ),
        max_length=500_000,
    )


class LoadRow(Schema):
    line: int
    code: str | None = None
    title: str | None = None
    teachers: list[str] = []
    lang: Lang | None = None
    lead: bool = False
    error: str | None = None  # "not in the list" | "no course" | "teacher" | "lang"


class LoadCourse(Schema):
    course_ids: list[uuid.UUID]
    code: str | None
    title: str
    before: list[ListTeacher] = []
    after: list[ListTeacher] = []
    action: Literal["update", "same"]


class LoadPreview(Schema):
    rows: list[LoadRow] = []
    courses: list[LoadCourse] = []
    updated: int = 0
    same: int = 0
    errors: int = 0
