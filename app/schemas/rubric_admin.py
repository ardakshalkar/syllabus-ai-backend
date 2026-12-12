"""The rubric editor's API (/admin/rubric): versions, drafts and the criteria an administrator edits."""

import uuid
from datetime import datetime
from typing import Literal

from pydantic import Field, field_validator, model_validator

from app.ai.types import LANGUAGES, CriterionTexts
from app.enums import EvaluationType
from app.schemas.common import Schema

Kind = Literal["ai", "deterministic", "external"]
KIND_OF = {
    EvaluationType.ai_semantic: "ai",
    EvaluationType.deterministic: "deterministic",
    EvaluationType.external_context: "external",
}


def _complete_texts(texts: CriterionTexts | None) -> CriterionTexts | None:
    """Finding texts are written in every language or not at all: all empty is none, part filled is refused."""
    if texts is None:
        return None
    filled = [
        (field, lang)
        for field in ("problem", "fix")
        for lang in LANGUAGES
        if (getattr(texts, field).get(lang) or "").strip()
    ]
    if not filled:
        return None
    for field in ("problem", "fix"):
        missing = [lang for lang in LANGUAGES if not (getattr(texts, field).get(lang) or "").strip()]
        if missing:
            raise ValueError(f"the {field} text has no {', '.join(missing)} version")
    return CriterionTexts(
        problem={lang: texts.problem[lang].strip() for lang in LANGUAGES},
        fix={lang: texts.fix[lang].strip() for lang in LANGUAGES},
    )


class CriterionEditIn(Schema):
    name: str = Field(min_length=1, max_length=300)
    kind: Kind = "ai"
    rule: str | None = None
    required_context: str | None = None
    guidance: str | None = None
    critical: bool = False
    texts: CriterionTexts | None = None

    @field_validator("name")
    @classmethod
    def _name(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("a criterion needs a name")
        return value.strip()

    @field_validator("texts")
    @classmethod
    def _texts(cls, value: CriterionTexts | None) -> CriterionTexts | None:
        return _complete_texts(value)


class PrincipleEditIn(Schema):
    name: str = Field(min_length=1, max_length=200)
    criteria: list[CriterionEditIn] = Field(min_length=1)


class RubricEditIn(Schema):
    code: str = Field(min_length=1, max_length=40)
    title: str = Field(min_length=1, max_length=200)
    principles: list[PrincipleEditIn] = Field(min_length=1)

    @field_validator("code", "title")
    @classmethod
    def _strip(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("must not be empty")
        return value.strip()


class DraftIn(Schema):
    code: str = Field(min_length=1, max_length=40)
    # The version the draft starts as a copy of; the active one when left out.
    from_id: uuid.UUID | None = None


class CriterionPatch(Schema):
    """What may change on a version that was already checked against: it changes how findings are reported,
    never how a syllabus is judged."""

    critical: bool | None = None
    texts: CriterionTexts | None = None

    @field_validator("texts")
    @classmethod
    def _texts(cls, value: CriterionTexts | None) -> CriterionTexts | None:
        return _complete_texts(value)

    @model_validator(mode="after")
    def _something(self) -> "CriterionPatch":
        if not self.model_fields_set & {"critical", "texts"}:
            raise ValueError("nothing to change")
        return self


class RubricVersionOut(Schema):
    id: uuid.UUID
    code: str
    title: str
    imported_at: datetime
    is_active: bool
    is_draft: bool
    criteria: int
    runs: int  # checks made against this version


class CriterionAdminOut(Schema):
    id: uuid.UUID
    code: str
    position: int
    name: str
    kind: Kind
    rule: str | None
    required_context: str | None
    guidance: str | None
    critical: bool
    texts: CriterionTexts | None


class PrincipleAdminOut(Schema):
    number: int
    name: str
    criteria: list[CriterionAdminOut]


class RubricAdminOut(RubricVersionOut):
    principles: list[PrincipleAdminOut]
    rules: list[str]  # what a deterministic criterion may name as its `rule`
    contexts: list[str]  # what an external criterion may name as its `required_context`
