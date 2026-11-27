"""Which study plan courses of a semester have a syllabus (services/plan_coverage.py)."""

import uuid
from typing import Literal

from pydantic import Field

from app.schemas.common import Schema


class CoverageSyllabus(Schema):
    id: uuid.UUID
    name: str
    how: Literal["school", "header", "name"]  # the School said so; the header table; the Drive course name


class CoverageSlot(Schema):
    key: str  # the course across plans and re-imports: "c:<code>" or "t:<title>"
    code: str | None
    title: str | None
    names: dict[str, str] = {}
    credits: float | None
    elective_group: str | None = None
    syllabi: list[CoverageSyllabus] = []


class CoverageGroup(Schema):
    """A list of electives: one place, filled when any of its courses has a syllabus."""

    name: str
    options: list[CoverageSlot]


class CoveragePlan(Schema):
    plan_id: uuid.UUID
    intake_year: int
    variant: str | None
    year: int  # the students' year of study this semester
    term: int
    required: list[CoverageSlot] = []
    electives: list[CoverageGroup] = []
    expected: int = 0  # required courses plus lists of electives
    covered: int = 0


class CoverageProgram(Schema):
    program_id: uuid.UUID | None
    program_code: str
    program_name: str | None
    plans: list[CoveragePlan] = []
    expected: int = 0
    covered: int = 0


class CoverageSchool(Schema):
    school_id: uuid.UUID | None  # None: plans of programs that are not imported
    school_name: str | None
    programs: list[CoverageProgram] = []
    expected: int = 0
    covered: int = 0
    programs_without_plan: list[str] = []  # imported programs of the School with no active plan


class PlanCoverageOut(Schema):
    semester: str
    supported: bool  # False: the semester's name says neither fall nor spring
    academic_year: int | None = None  # the year the academic year starts
    term: int | None = None
    first_year_missing: bool = False  # no active plan has this academic year as its intake
    expected: int = 0
    covered: int = 0
    schools: list[CoverageSchool] = []


class PlanCourseLinkIn(Schema):
    syllabus_id: uuid.UUID
    course_key: str = Field(min_length=3, max_length=200)
