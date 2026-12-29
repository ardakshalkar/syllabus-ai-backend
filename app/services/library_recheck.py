"""Looking the literature of already checked syllabi up in the library again, without the AI:
`python -m app.cli recheck-library`. For after the search itself was corrected, or the library's catalogue grew.

The new answer replaces the library criterion's result in each syllabus's latest check, so its session, reports
and counts all show it; every other result stays as it is. The syllabus's activity feed says what changed."""

import logging
import uuid
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass, field

import sqlalchemy as sa

from app.ai import pipeline
from app.ai.types import CriterionResultData
from app.db.pg import session_scope
from app.documents import AssessmentResultDoc
from app.enums import AiStatus, CheckKind, RunStatus, Severity, Trigger
from app.library.config import get_library_config
from app.models import ApprovalEvent, AssessmentRun, CriterionOutcome, Syllabus, SyllabusVersion
from app.services import analytics, checks
from app.services.rubric import LoadedRubric, load_rubric

log = logging.getLogger(__name__)

# Syllabi in a row for which the library did not answer, after which the rest are left for another time.
_GIVE_UP_AFTER = 2


@dataclass
class Report:
    counts: Counter[str] = field(default_factory=Counter)
    stopped: bool = False  # the library did not answer


async def _latest_runs(semester: str | None) -> list[tuple[uuid.UUID, str]]:
    """The latest completed check of every syllabus's current version, with the file's name."""
    query = (
        sa.select(AssessmentRun.id, AssessmentRun.trigger, AssessmentRun.checks, SyllabusVersion.filename)
        .join(SyllabusVersion, SyllabusVersion.id == AssessmentRun.version_id)
        .join(
            Syllabus,
            sa.and_(
                Syllabus.id == SyllabusVersion.syllabus_id,
                Syllabus.current_version == SyllabusVersion.version,
            ),
        )
        .where(AssessmentRun.status == RunStatus.completed, *analytics.in_analysis())
        .order_by(Syllabus.id, AssessmentRun.completed_at.desc())
        .distinct(Syllabus.id)
    )
    if semester:
        query = query.where(Syllabus.semester == semester)
    async with session_scope() as session:
        rows = (await session.execute(query)).all()
    # A person's own AI answered as it saw fit, and a check without the library box ticked never asked it.
    return [
        (run_id, filename)
        for run_id, trigger, kinds, filename in rows
        if trigger != Trigger.external_ai and CheckKind.library.value in kinds
    ]


async def recheck(
    *,
    semester: str | None = None,
    limit: int | None = None,
    dry_run: bool = False,
    say: Callable[[str], None] = lambda line: None,
) -> Report:
    report = Report()
    if get_library_config().provider == "off":
        raise LookupError("the library lookup is switched off (integrations/library.yaml)")
    runs = (await _latest_runs(semester))[:limit]
    rubrics: dict[uuid.UUID, LoadedRubric] = {}
    silent = 0
    for i, (run_id, filename) in enumerate(runs, start=1):
        async with session_scope() as session:
            run = await session.get(AssessmentRun, run_id)
            if run is None:
                continue
            version_id, kinds, rubric_id = run.version_id, run.checks, run.rubric_version_id
            if rubric_id not in rubrics:
                rubrics[rubric_id] = await load_rubric(session, rubric_id)
        rubric = rubrics[rubric_id]
        doc = await checks.get_results(run_id)
        spec, old = checks.library_finding(rubric, doc.results if doc else [])
        if spec is None or old is None:
            report.counts["no library result"] += 1
            continue
        new, answered = await checks.look_up_again(
            run_id, version_id, frozenset(CheckKind(c) for c in kinds), spec, old
        )
        silent = 0 if answered else silent + 1
        if new is None:
            outcome = "unchanged" if answered else "library did not answer"
        elif dry_run or await _save(run_id, rubric, old, new):
            outcome = "status changed" if new.status != old.status else "details changed"
            say(f"[{i}/{len(runs)}] {filename}: {old.status.value} -> {new.status.value}")
        else:
            outcome = "checked again meanwhile"
        report.counts[outcome] += 1
        if silent >= _GIVE_UP_AFTER:
            report.stopped = True
            break
    return report


async def _save(
    run_id: uuid.UUID, rubric: LoadedRubric, old: CriterionResultData, new: CriterionResultData
) -> bool:
    """False when the syllabus got another check, or this result changed, while the library was searched."""
    async with session_scope() as session:
        run = await session.get(AssessmentRun, run_id)
        version = await session.get(SyllabusVersion, run.version_id) if run else None
        if run is None or version is None:
            return False
        syllabus = await session.scalar(
            sa.select(Syllabus).where(Syllabus.id == version.syllabus_id).with_for_update()
        )
        newest = await session.scalar(
            sa.select(AssessmentRun.id)
            .where(AssessmentRun.version_id == version.id, AssessmentRun.status != RunStatus.failed)
            .order_by(AssessmentRun.created_at.desc())
            .limit(1)
        )
        doc = await checks.get_results(run_id)
        if (
            syllabus is None
            or syllabus.current_version != version.version
            or newest != run_id
            or doc is None
            or old not in doc.results
        ):
            return False
        results = [new if r == old else r for r in doc.results]
        issues = pipeline.count_issues(results)
        by_severity = pipeline.count_by_severity(results, {s.code for s in rubric.specs if s.critical})
        await session.execute(
            sa.update(CriterionOutcome)
            .where(
                CriterionOutcome.run_id == run_id,
                CriterionOutcome.criterion_id == rubric.criterion_ids[new.criterion_id],
            )
            .values(status=new.status)
        )
        version.issue_count = issues
        syllabus.issues = issues
        syllabus.critical_issues = by_severity[Severity.critical]
        syllabus.major_issues = by_severity[Severity.major]
        if syllabus.ai_status in (AiStatus.checked, AiStatus.needs_revision):
            syllabus.ai_status = AiStatus.needs_revision if issues else AiStatus.checked
        change = (
            f"{old.status.value} -> {new.status.value}"
            if new.status != old.status
            else "same status, new details"
        )
        session.add(
            ApprovalEvent(
                syllabus_id=syllabus.id,
                kind="check",
                version=version.version,
                comment=f"The literature was looked up in the library again ({change}): {issues} issue(s)",
            )
        )
        await session.flush()
        # Last, so that a failure above leaves the stored result alone.
        await AssessmentResultDoc.find(AssessmentResultDoc.run_id == run_id).update(
            {"$set": {"results": [r.model_dump(mode="json") for r in results]}}
        )
    log.info("check run %s: library criterion %s", run_id, change)
    return True
