"""The rubric editor (/admin/rubric): an administrator copies a version into a draft, edits it, and activates it
for the whole university. A version once checked against never changes, except which criteria are critical and
their finding texts (as `app.cli set-critical` / `set-texts` do from YAML), because past results point at it."""

import uuid

import sqlalchemy as sa
from fastapi import HTTPException, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.ai.checks.technical import RULES
from app.ai.pipeline import CONTEXT_CHECK
from app.ai.types import CriterionTexts
from app.models import AssessmentRun, Criterion, Principle, RubricVersion
from app.schemas.rubric_admin import (
    KIND_OF,
    CriterionAdminOut,
    CriterionPatch,
    PrincipleAdminOut,
    RubricAdminOut,
    RubricEditIn,
    RubricVersionOut,
)
from app.services.rubric import RubricFile, _add_principles, activate_version, check_rules


def _bad(detail: str) -> HTTPException:
    return HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, detail)


async def _runs(session: AsyncSession, ids: list[uuid.UUID]) -> dict[uuid.UUID, int]:
    if not ids:
        return {}
    rows = await session.execute(
        sa.select(AssessmentRun.rubric_version_id, sa.func.count())
        .where(AssessmentRun.rubric_version_id.in_(ids))
        .group_by(AssessmentRun.rubric_version_id)
    )
    return dict(rows.all())


def _version_out(rubric: RubricVersion, runs: int) -> dict:
    return {
        "id": rubric.id,
        "code": rubric.code,
        "title": rubric.title,
        "imported_at": rubric.imported_at,
        "is_active": rubric.is_active,
        "is_draft": rubric.is_draft,
        "criteria": sum(len(p.criteria) for p in rubric.principles),
        "runs": runs,
    }


async def versions(session: AsyncSession) -> list[RubricVersionOut]:
    found = list(await session.scalars(sa.select(RubricVersion).order_by(RubricVersion.imported_at.desc())))
    runs = await _runs(session, [r.id for r in found])
    return [RubricVersionOut(**_version_out(r, runs.get(r.id, 0))) for r in found]


async def detail(session: AsyncSession, rubric: RubricVersion) -> RubricAdminOut:
    runs = (await _runs(session, [rubric.id])).get(rubric.id, 0)
    return RubricAdminOut(
        **_version_out(rubric, runs),
        principles=[
            PrincipleAdminOut(
                number=p.number,
                name=p.name,
                criteria=[
                    CriterionAdminOut(
                        id=c.id,
                        code=c.code,
                        position=c.position,
                        name=c.name,
                        kind=KIND_OF[c.evaluation_type],
                        rule=c.rule,
                        required_context=c.required_context,
                        guidance=c.guidance,
                        critical=c.critical,
                        texts=CriterionTexts.model_validate(c.texts) if c.texts else None,
                    )
                    for c in p.criteria
                ],
            )
            for p in rubric.principles
        ],
        rules=sorted(RULES),
        contexts=sorted(CONTEXT_CHECK),
    )


async def get(session: AsyncSession, rubric_id: uuid.UUID) -> RubricVersion:
    rubric = await session.get(RubricVersion, rubric_id)
    if rubric is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Rubric version not found")
    return rubric


async def _ensure_code_free(session: AsyncSession, code: str, but: uuid.UUID | None = None) -> None:
    query = sa.select(RubricVersion.id).where(RubricVersion.code == code)
    if but is not None:
        query = query.where(RubricVersion.id != but)
    if await session.scalar(query):
        raise HTTPException(status.HTTP_409_CONFLICT, f"A rubric version {code} already exists")


def _as_file(body: RubricEditIn) -> RubricFile:
    """The edited rubric as the YAML import reads it, so both go through the same checks."""
    data = RubricFile.model_validate(
        {
            "code": body.code,
            "title": body.title,
            "principles": [
                {
                    "number": n,
                    "name": p.name.strip(),
                    "criteria": [
                        {
                            "name": c.name,
                            "evaluation_type": c.kind,
                            "rule": c.rule if c.kind == "deterministic" else None,
                            "required_context": c.required_context if c.kind == "external" else None,
                            "guidance": (c.guidance or "").strip() or None,
                            "critical": c.critical,
                        }
                        for c in p.criteria
                    ],
                }
                for n, p in enumerate(body.principles, start=1)
            ],
        }
    )
    check_rules(data)
    for p in data.principles:
        for c in p.criteria:
            if c.required_context and c.required_context not in CONTEXT_CHECK:
                raise ValueError(
                    f"unknown context '{c.required_context}' (known: {', '.join(sorted(CONTEXT_CHECK))})"
                )
    return data


async def create_draft(session: AsyncSession, code: str, from_id: uuid.UUID | None) -> RubricVersion:
    code = code.strip()
    if not code:
        raise _bad("The new version needs a code")
    await _ensure_code_free(session, code)
    if from_id:
        source = await get(session, from_id)
    else:
        source = await session.scalar(sa.select(RubricVersion).where(RubricVersion.is_active.is_(True)))
        if source is None:
            raise HTTPException(status.HTTP_409_CONFLICT, "There is no active rubric to start a draft from")
    draft = RubricVersion(code=code, title=_retitle(source.title, source.code, code), is_draft=True)
    session.add(draft)
    await session.flush()
    for p in source.principles:
        principle = Principle(rubric_version_id=draft.id, number=p.number, name=p.name)
        session.add(principle)
        await session.flush()
        for c in p.criteria:
            session.add(
                Criterion(
                    rubric_version_id=draft.id,
                    principle_id=principle.id,
                    code=c.code,
                    position=c.position,
                    name=c.name,
                    evaluation_type=c.evaluation_type,
                    rule=c.rule,
                    required_context=c.required_context,
                    guidance=c.guidance,
                    critical=c.critical,
                    texts=c.texts,
                )
            )
    await session.flush()
    return await _reloaded(session, draft.id)


def _retitle(title: str, old: str, new: str) -> str:
    return title.replace(old, new) if old in title else f"{title} ({new})"


async def _reloaded(session: AsyncSession, rubric_id: uuid.UUID) -> RubricVersion:
    """The version with its principles and criteria read again from the database."""
    rubric = await session.scalar(
        sa.select(RubricVersion)
        .where(RubricVersion.id == rubric_id)
        .execution_options(populate_existing=True)
    )
    if rubric is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Rubric version not found")
    return rubric


def _ensure_draft(rubric: RubricVersion) -> None:
    if not rubric.is_draft:
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            "This version was already used; start a new draft from it to change its criteria",
        )


async def save_draft(session: AsyncSession, rubric: RubricVersion, body: RubricEditIn) -> RubricVersion:
    """Replace the draft's principles and criteria with `body`; criteria are numbered again by their place."""
    _ensure_draft(rubric)
    try:
        data = _as_file(body)
    except ValueError as exc:
        raise _bad(str(exc)) from exc
    await _ensure_code_free(session, data.code, but=rubric.id)
    rubric.code, rubric.title = data.code, data.title
    await session.execute(sa.delete(Criterion).where(Criterion.rubric_version_id == rubric.id))
    await session.execute(sa.delete(Principle).where(Principle.rubric_version_id == rubric.id))
    await session.flush()
    await _add_principles(
        session, rubric, data.principles, [[c.texts for c in p.criteria] for p in body.principles]
    )
    return await _reloaded(session, rubric.id)


async def delete_draft(session: AsyncSession, rubric: RubricVersion) -> None:
    _ensure_draft(rubric)
    await session.execute(sa.delete(Criterion).where(Criterion.rubric_version_id == rubric.id))
    await session.execute(sa.delete(Principle).where(Principle.rubric_version_id == rubric.id))
    await session.delete(rubric)


async def activate(session: AsyncSession, rubric: RubricVersion) -> RubricVersion:
    if not any(p.criteria for p in rubric.principles):
        raise _bad("A rubric needs at least one criterion")
    await activate_version(session, rubric)
    await session.flush()
    return await _reloaded(session, rubric.id)


async def patch_criterion(
    session: AsyncSession, criterion_id: uuid.UUID, body: CriterionPatch
) -> RubricVersion:
    """Change a criterion's critical flag or finding texts in place, on any version; recount syllabi's critical
    findings when the flag changed. Returns the criterion's rubric version."""
    from app.services.checks import recount_severity

    criterion = await session.get(Criterion, criterion_id)
    if criterion is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Criterion not found")
    if "texts" in body.model_fields_set:
        criterion.texts = body.texts.model_dump() if body.texts else None
    recount = body.critical is not None and body.critical != criterion.critical
    if body.critical is not None:
        criterion.critical = body.critical
    await session.flush()
    if recount:
        await recount_severity(session)
    return await _reloaded(session, criterion.rubric_version_id)
