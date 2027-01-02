"""Checking sessions: bulk AI checks over a scope (university, School, program, folder or one file)."""

import uuid
from datetime import UTC, datetime

import sqlalchemy as sa
from fastapi import HTTPException, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth.rbac import Principal, forbidden, manages_school
from app.db.pg import session_scope
from app.enums import (
    AiStatus,
    CheckKind,
    Role,
    RunStatus,
    SessionItemStatus,
    SessionScope,
    SessionStatus,
    Trigger,
)
from app.models import (
    AssessmentRun,
    CheckSession,
    Course,
    Program,
    School,
    SessionItem,
    Syllabus,
    SyllabusVersion,
    UploadFolder,
)
from app.services import check_mode, program_links, run_live
from app.services.checks import create_run, refresh_ai_status
from app.services.notifications import notify, users_with_role
from app.services.syllabus_counts import counted
from app.workers import dispatch

FINISHED = (SessionItemStatus.done, SessionItemStatus.failed, SessionItemStatus.cancelled)
# A session in one of these has stopped for good: its runs no longer move it on.
CLOSED = (SessionStatus.completed, SessionStatus.cancelled)


def _now() -> datetime:
    return datetime.now(UTC)


async def _scope_school(
    session: AsyncSession, scope: SessionScope, ref: uuid.UUID | None
) -> uuid.UUID | None:
    """School that owns the scope (None for the whole university); 404 when the reference does not exist."""
    if scope == SessionScope.university:
        return None
    if ref is None:
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_CONTENT, f"scope_ref is required for scope '{scope}'"
        )
    query = {
        SessionScope.school: sa.select(School.id).where(School.id == ref),
        SessionScope.program: sa.select(Program.school_id).where(Program.id == ref),
        SessionScope.folder: sa.select(UploadFolder.school_id).where(UploadFolder.id == ref),
        SessionScope.file: sa.select(Program.school_id)
        .join(Course, Course.program_id == Program.id)
        .join(Syllabus, Syllabus.course_id == Course.id)
        .join(SyllabusVersion, SyllabusVersion.syllabus_id == Syllabus.id)
        .where(SyllabusVersion.id == ref),
    }[scope]
    school_id = await session.scalar(query)
    if school_id is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, f"{scope.value} not found")
    return school_id


def ensure_can_manage(principal: Principal, school_id: uuid.UUID | None) -> None:
    """Sessions and School folders: Provost Office and KOK everywhere, a School administrator in their School."""
    if not manages_school(principal, school_id):
        raise forbidden(
            "Only the Provost Office, KOK, or a School administrator for their School can do this"
        )


async def create(
    session: AsyncSession,
    principal: Principal,
    *,
    name: str,
    scope_type: SessionScope,
    scope_ref: uuid.UUID | None,
    semester: str,
    checks: list[CheckKind],
    scheduled_at: datetime | None,
    notify_provost: bool,
    notify_school: bool,
    only_unchecked: bool = False,
    only_checked: bool = False,
    estimated_cost_usd: float | None = None,
    only_counted: bool = False,
    force: bool = False,
) -> tuple[CheckSession, list[uuid.UUID]]:
    """Returns the session and the run ids to dispatch after commit (empty when scheduled)."""
    school_id = await _scope_school(session, scope_type, scope_ref)
    ensure_can_manage(principal, school_id)
    ensure_can_force(principal, force)
    if not checks:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "Select at least one check")
    if scheduled_at and scheduled_at.tzinfo is None:
        scheduled_at = scheduled_at.replace(tzinfo=UTC)
    if scheduled_at and scheduled_at <= _now():
        # Starting at once would spend money at a moment nobody chose.
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_CONTENT, "The start time has already passed. Choose a later one"
        )
    mode = await check_mode.current(session)
    cs = CheckSession(
        name=name.strip(),
        scope_type=scope_type,
        scope_ref=scope_ref if scope_type != SessionScope.university else None,
        semester=semester,
        checks=[c.value for c in checks],
        scheduled_at=scheduled_at,
        status=SessionStatus.scheduled,
        notify_provost=notify_provost,
        notify_school=notify_school,
        only_unchecked=only_unchecked,
        only_checked=only_checked,
        estimated_cost_usd=estimated_cost_usd,
        force=force,
        check_mode=mode.mode,
        check_model=mode.model,
        created_by=principal.id,
    )
    session.add(cs)
    await session.flush()
    if scheduled_at:
        if only_counted:
            from app.services import cost_estimate

            pairs = await _resolve_versions(session, cs)
            left_out = await cost_estimate.uncounted([v for _, v in pairs])
            cs.agreed_syllabi = [str(s) for s, v in pairs if v not in left_out]
            await session.flush()
        return cs, []
    return cs, await start(session, cs, counted_only=only_counted, require_counted=True)


def ensure_can_force(principal: Principal, force: bool) -> None:
    """Asking the AI again for a file it has already checked costs money for the same answer, so only the
    administrator may (e.g. after the model or the library changed, which the reuse does not see)."""
    if force and not principal.has(Role.admin):
        raise forbidden("Only the administrator can make the AI check unchanged files again")


async def scope_versions(
    session: AsyncSession,
    principal: Principal,
    *,
    scope_type: SessionScope,
    scope_ref: uuid.UUID | None,
    semester: str,
    only_unchecked: bool,
    only_checked: bool,
    force: bool = False,
) -> list[tuple[uuid.UUID, uuid.UUID]]:
    """(syllabus id, version id) a check with this scope and filters would take, for the estimate before it."""
    school_id = await _scope_school(session, scope_type, scope_ref)
    ensure_can_manage(principal, school_id)
    ensure_can_force(principal, force)
    probe = CheckSession(
        scope_type=scope_type,
        scope_ref=scope_ref,
        semester=semester,
        only_unchecked=only_unchecked,
        only_checked=only_checked,
    )
    return await _resolve_versions(session, probe)


async def _resolve_versions(session: AsyncSession, cs: CheckSession) -> list[tuple[uuid.UUID, uuid.UUID]]:
    query = (
        sa.select(Syllabus.id, SyllabusVersion.id)
        .join(Course, Course.id == Syllabus.course_id)
        .join(Program, Program.id == Course.program_id)
        .join(SyllabusVersion, SyllabusVersion.syllabus_id == Syllabus.id)
    )
    if cs.scope_type == SessionScope.file:
        return [
            (r[0], r[1])
            for r in (await session.execute(query.where(SyllabusVersion.id == cs.scope_ref))).all()
        ]
    query = query.where(
        Syllabus.semester == cs.semester,
        SyllabusVersion.version == Syllabus.current_version,
        counted(),
    )
    if cs.only_unchecked:
        # Checked, needing revision, or being checked right now: none of those is waiting for the AI. Nor is a file
        # that cannot be read: its School has to replace it, and the new version then starts as not checked. A
        # check of everything still tries it (e.g. a scan, once reading scans is turned on).
        query = query.where(Syllabus.ai_status == AiStatus.not_checked)
    elif cs.only_checked:
        query = query.where(Syllabus.ai_status.in_([AiStatus.checked, AiStatus.needs_revision]))
    if cs.scope_type == SessionScope.school:
        query = query.where(Program.school_id == cs.scope_ref)
    elif cs.scope_type == SessionScope.program:
        # Its School's courses only: whoever starts the check answers for that School, not for another one's.
        own_school = sa.select(Program.school_id).where(Program.id == cs.scope_ref).scalar_subquery()
        query = query.where(
            await program_links.in_program(session, cs.scope_ref), Program.school_id == own_school
        )
    elif cs.scope_type == SessionScope.folder:
        query = query.where(SyllabusVersion.folder_id == cs.scope_ref)
    return [(r[0], r[1]) for r in (await session.execute(query)).all()]


async def start(
    session: AsyncSession, cs: CheckSession, *, counted_only: bool = False, require_counted: bool = False
) -> list[uuid.UUID]:
    """Create the session's runs. Started by a person (require_counted), it takes only files whose cost was
    counted before (services.cost_estimate): with `counted_only` the rest are left out, otherwise it is refused.
    A scheduled session, started by celery beat, takes everything, or only the syllabi agreed to when it was
    scheduled (`agreed_syllabi`)."""
    pairs = await _resolve_versions(session, cs)
    if cs.agreed_syllabi is not None:
        agreed = set(cs.agreed_syllabi)
        pairs = [p for p in pairs if str(p[0]) in agreed]
    if require_counted and pairs:
        from app.services import cost_estimate

        left_out = await cost_estimate.uncounted([v for _, v in pairs])
        if left_out and not counted_only:
            raise HTTPException(
                status.HTTP_409_CONFLICT,
                f"{len(left_out)} files are not counted yet; wait for them or check only the counted ones",
            )
        pairs = [p for p in pairs if p[1] not in left_out]
    cs.status = SessionStatus.running
    cs.started_at = _now()
    checks = [CheckKind(c) for c in cs.checks]
    trigger = Trigger.scheduled_scan if cs.scheduled_at else Trigger.provost_session
    run_ids = []
    for syllabus_id, version_id in pairs:
        version = await session.get(SyllabusVersion, version_id)
        assert version is not None
        run = await create_run(
            session, version, trigger=trigger, checks=checks, session_id=cs.id, force=cs.force
        )
        session.add(
            SessionItem(session_id=cs.id, syllabus_id=syllabus_id, version_id=version_id, run_id=run.id)
        )
        run_ids.append(run.id)
    if not pairs:
        await _finish(session, cs)
    await session.flush()
    return run_ids


async def pause(session: AsyncSession, principal: Principal, cs: CheckSession) -> None:
    ensure_can_manage(principal, await _scope_school(session, cs.scope_type, cs.scope_ref))
    if cs.status != SessionStatus.running:
        raise HTTPException(status.HTTP_409_CONFLICT, f"Session is {cs.status.value}, not Running")
    cs.status = SessionStatus.paused


async def resume(session: AsyncSession, principal: Principal, cs: CheckSession) -> list[uuid.UUID]:
    """Queued runs were skipped while paused; return them for re-dispatch after commit."""
    ensure_can_manage(principal, await _scope_school(session, cs.scope_type, cs.scope_ref))
    if cs.status != SessionStatus.paused:
        raise HTTPException(status.HTTP_409_CONFLICT, f"Session is {cs.status.value}, not Paused")
    cs.status = SessionStatus.running
    return list(
        await session.scalars(
            sa.select(AssessmentRun.id).where(
                AssessmentRun.session_id == cs.id, AssessmentRun.status == RunStatus.queued
            )
        )
    )


async def cancel(session: AsyncSession, principal: Principal, cs: CheckSession) -> None:
    """Stop a session for good but keep it, with what it finished, in the list (unlike delete).

    Its Queued and Processing runs become Cancelled; a worker still on one notices at its next phase and drops
    its results (checks.execute_run). Finished runs keep their results.
    """
    ensure_can_manage(principal, await _scope_school(session, cs.scope_type, cs.scope_ref))
    await session.execute(sa.select(CheckSession.id).where(CheckSession.id == cs.id).with_for_update())
    if cs.status in CLOSED:
        raise HTTPException(status.HTTP_409_CONFLICT, f"Session is already {cs.status.value}")
    open_runs = (AssessmentRun.session_id == cs.id) & AssessmentRun.status.in_(
        (RunStatus.queued, RunStatus.processing)
    )
    open_version_ids = list(await session.scalars(sa.select(AssessmentRun.version_id).where(open_runs)))
    now = _now()
    no_sync = {"synchronize_session": False}
    await session.execute(
        sa.update(AssessmentRun)
        .where(open_runs)
        .values(status=RunStatus.cancelled, error="Cancelled with its AI check", completed_at=now),
        execution_options=no_sync,
    )
    await session.execute(
        sa.update(SessionItem)
        .where(SessionItem.session_id == cs.id, SessionItem.status.not_in(FINISHED))
        .values(status=SessionItemStatus.cancelled, error="Cancelled with its AI check"),
        execution_options=no_sync,
    )
    cs.status = SessionStatus.cancelled
    cs.completed_at = now
    if open_version_ids:
        syllabi = await session.scalars(
            sa.select(Syllabus)
            .join(SyllabusVersion, SyllabusVersion.syllabus_id == Syllabus.id)
            .where(SyllabusVersion.id.in_(open_version_ids))
            .distinct()
        )
        for syllabus in syllabi:
            await refresh_ai_status(session, syllabus)


async def delete(session: AsyncSession, principal: Principal, cs: CheckSession) -> None:
    """Delete a session in any status, so its checks stop holding up the queue for newer sessions.

    Queued runs are dropped (their tasks still in the broker find nothing and exit). A run in progress is
    marked Failed; its worker notices at the next phase and stops. Finished runs stay in the syllabus history.
    """
    ensure_can_manage(principal, await _scope_school(session, cs.scope_type, cs.scope_ref))
    await session.execute(sa.select(CheckSession.id).where(CheckSession.id == cs.id).with_for_update())
    in_session = AssessmentRun.session_id == cs.id
    open_version_ids = list(
        await session.scalars(
            sa.select(AssessmentRun.version_id).where(
                in_session, AssessmentRun.status.in_((RunStatus.queued, RunStatus.processing))
            )
        )
    )
    no_sync = {"synchronize_session": False}
    await session.execute(
        sa.delete(SessionItem).where(SessionItem.session_id == cs.id), execution_options=no_sync
    )
    await session.execute(
        sa.delete(AssessmentRun).where(in_session, AssessmentRun.status == RunStatus.queued),
        execution_options=no_sync,
    )
    await session.execute(
        sa.update(AssessmentRun)
        .where(in_session, AssessmentRun.status == RunStatus.processing)
        .values(status=RunStatus.failed, error="Cancelled: the session was deleted", completed_at=_now()),
        execution_options=no_sync,
    )
    await session.execute(
        sa.update(AssessmentRun).where(in_session).values(session_id=None), execution_options=no_sync
    )
    if open_version_ids:
        syllabi = await session.scalars(
            sa.select(Syllabus)
            .join(SyllabusVersion, SyllabusVersion.syllabus_id == Syllabus.id)
            .where(SyllabusVersion.id.in_(open_version_ids))
            .distinct()
        )
        for syllabus in syllabi:
            await refresh_ai_status(session, syllabus)
    await session.execute(sa.delete(CheckSession).where(CheckSession.id == cs.id), execution_options=no_sync)
    session.expunge(cs)


async def on_run_finished(session: AsyncSession, run: AssessmentRun, *, ok: bool) -> None:
    """Called inside the run's completion transaction."""
    if not run.session_id:
        return
    item = await session.scalar(sa.select(SessionItem).where(SessionItem.run_id == run.id))
    if item is not None:
        item.status = SessionItemStatus.done if ok else SessionItemStatus.failed
        item.error = None if ok else run.error
    await session.flush()
    cs = await session.scalar(
        sa.select(CheckSession).where(CheckSession.id == run.session_id).with_for_update()
    )
    if cs is None or cs.status in CLOSED:
        return
    remaining = await session.scalar(
        sa.select(sa.func.count())
        .select_from(SessionItem)
        .where(SessionItem.session_id == cs.id, SessionItem.status.not_in(FINISHED))
    )
    if remaining == 0:
        await _finish(session, cs)


async def settle_open_sessions(session: AsyncSession) -> None:
    """Close Running and Paused sessions left with nothing to wait for after their syllabi were deleted.

    Removing a folder deletes its Drive syllabi, and their session items go with them (ON DELETE CASCADE). No
    run of theirs finishes after that, so on_run_finished never closes the session: it sat "Running" at 0 of 0
    files for good. One left with no items at all is cancelled; one whose other items are all finished is
    completed, as its last run would have done.
    """
    open_sessions = (
        await session.scalars(
            sa.select(CheckSession)
            .where(CheckSession.status.in_((SessionStatus.running, SessionStatus.paused)))
            .with_for_update()
        )
    ).all()
    for cs in open_sessions:
        total, remaining = (
            await session.execute(
                sa.select(
                    sa.func.count(),
                    sa.func.count().filter(SessionItem.status.not_in(FINISHED)),
                ).where(SessionItem.session_id == cs.id)
            )
        ).one()
        if total == 0:
            cs.status = SessionStatus.cancelled
            cs.completed_at = _now()
        elif remaining == 0:
            await _finish(session, cs)


async def _finish(session: AsyncSession, cs: CheckSession) -> None:
    cs.status = SessionStatus.completed
    cs.completed_at = _now()
    counts = await progress(session, cs.id)
    title = f"Session '{cs.name}' completed: {counts['done']} checked, {counts['failed']} failed"
    recipients: list[uuid.UUID] = []
    schools: list[uuid.UUID] = []
    if cs.notify_provost:
        recipients += await users_with_role(session, Role.provost)
    school_ids = await session.scalars(
        sa.select(Program.school_id)
        .join(Course, Course.program_id == Program.id)
        .join(Syllabus, Syllabus.course_id == Course.id)
        .join(SessionItem, SessionItem.syllabus_id == Syllabus.id)
        .where(SessionItem.session_id == cs.id)
        .distinct()
    )
    for school_id in school_ids:
        schools += await users_with_role(session, Role.school_admin, school_id=school_id)
    if cs.notify_school:
        recipients += schools
    recipients = recipients or [cs.created_by]
    notify(
        session,
        recipients,
        kind="session_completed",
        title=title,
        payload={"session_id": str(cs.id)},
    )
    # The School always hears that its results are in, in the app; an email only when notify_school asks for it.
    notify(
        session,
        [u for u in schools if u not in recipients],
        kind="session_completed",
        title=title,
        payload={"session_id": str(cs.id)},
        email=False,
    )


async def progress(session: AsyncSession, session_id: uuid.UUID) -> dict[str, int]:
    rows = (
        await session.execute(
            sa.select(SessionItem.status, sa.func.count())
            .where(SessionItem.session_id == session_id)
            .group_by(SessionItem.status)
        )
    ).all()
    by_status = {s: n for s, n in rows}
    done, failed = by_status.get(SessionItemStatus.done, 0), by_status.get(SessionItemStatus.failed, 0)
    cancelled = by_status.get(SessionItemStatus.cancelled, 0)
    total = sum(by_status.values())
    return {
        "total": total,
        "done": done,
        "failed": failed,
        "cancelled": cancelled,
        "completed": done + failed,
        "pending": total - done - failed - cancelled,
    }


async def get_session_obj(session: AsyncSession, principal: Principal, session_id: uuid.UUID) -> CheckSession:
    cs = await session.get(CheckSession, session_id)
    if cs is None or not await _can_read(session, principal, cs):
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Session not found")
    return cs


async def _scope_program(
    session: AsyncSession, scope: SessionScope, ref: uuid.UUID | None
) -> uuid.UUID | None:
    """The program the scope names, when it names one: the program itself, or the file's own program."""
    if ref is None:
        return None
    if scope == SessionScope.program:
        return ref
    if scope == SessionScope.file:
        return await session.scalar(
            sa.select(Course.program_id)
            .join(Syllabus, Syllabus.course_id == Course.id)
            .join(SyllabusVersion, SyllabusVersion.syllabus_id == Syllabus.id)
            .where(SyllabusVersion.id == ref)
        )
    return None


async def _head_school_ids(session: AsyncSession, principal: Principal) -> set[uuid.UUID]:
    """The Schools a Head of Program's programs belong to; a Head carries no school_id of their own."""
    if not principal.program_ids:
        return set()
    return set(
        await session.scalars(sa.select(Program.school_id).where(Program.id.in_(principal.program_ids)))
    )


async def _can_read(
    session: AsyncSession,
    principal: Principal,
    cs: CheckSession,
    head_schools: set[uuid.UUID] | None = None,
) -> bool:
    """Who may read a session. Starting, pausing, resuming and deleting are each checked separately
    against ensure_can_manage, so being able to follow a session never implies controlling it."""
    if principal.university_wide or cs.created_by == principal.id:
        return True
    try:
        school_id = await _scope_school(session, cs.scope_type, cs.scope_ref)
    except HTTPException:
        # The folder, file or program it covered was deleted, and what it checked went with it. Not None, which
        # would mean the whole university; and one such session must not break the list of all the others.
        return False
    if principal.has(Role.school_admin) and school_id in principal.school_ids:
        return True
    if principal.has(Role.program_head) and principal.program_ids:
        # A Head of Program follows the checks that cover their own program without starting any.
        program_id = await _scope_program(session, cs.scope_type, cs.scope_ref)
        if program_id is not None:
            return program_id in principal.program_ids
        # A university check covers every program; a School or folder covers the Heads inside that School.
        if school_id is None:
            return True
        schools = await _head_school_ids(session, principal) if head_schools is None else head_schools
        return school_id in schools
    return False


async def readable(
    session: AsyncSession, principal: Principal, ids: set[uuid.UUID]
) -> dict[uuid.UUID, tuple[CheckSession, bool]]:
    """The sessions of `ids` that still exist, each with whether this person may open it."""
    if not ids:
        return {}
    rows = list(await session.scalars(sa.select(CheckSession).where(CheckSession.id.in_(ids))))
    head_schools = await _head_school_ids(session, principal)
    return {cs.id: (cs, await _can_read(session, principal, cs, head_schools)) for cs in rows}


async def list_sessions(session: AsyncSession, principal: Principal) -> list[CheckSession]:
    rows = list(await session.scalars(sa.select(CheckSession).order_by(CheckSession.created_at.desc())))
    head_schools = await _head_school_ids(session, principal)
    return [cs for cs in rows if await _can_read(session, principal, cs, head_schools)]


async def items(session: AsyncSession, session_id: uuid.UUID, *, limit: int, offset: int) -> list[dict]:
    rows = (
        await session.execute(
            sa.select(
                SessionItem,
                Course.name,
                SyllabusVersion.filename,
                SyllabusVersion.version,
                SyllabusVersion.issue_count,
            )
            .join(Syllabus, Syllabus.id == SessionItem.syllabus_id)
            .join(Course, Course.id == Syllabus.course_id)
            .join(SyllabusVersion, SyllabusVersion.id == SessionItem.version_id)
            .where(SessionItem.session_id == session_id)
            .order_by(SessionItem.updated_at.desc())
            .limit(limit)
            .offset(offset)
        )
    ).all()
    live = await run_live.progress(
        item.run_id for item, *_ in rows if item.run_id and item.status == SessionItemStatus.processing
    )
    return [
        {
            "id": item.id,
            "syllabus_id": item.syllabus_id,
            "version_id": item.version_id,
            "run_id": item.run_id,
            "course_name": course_name,
            "filename": filename,
            "version": version,
            "status": item.status,
            "phase": live[item.run_id]["phase"] if item.run_id in live else None,
            "progress": live.get(item.run_id) if item.run_id else None,
            "issues": issue_count if item.status == SessionItemStatus.done else None,
            "error": item.error,
            "updated_at": item.updated_at,
        }
        for item, course_name, filename, version, issue_count in rows
    ]


async def start_due_sessions() -> int:
    """celery beat: start scheduled sessions whose time has come."""
    async with session_scope() as session:
        due = list(
            await session.scalars(
                sa.select(CheckSession)
                .where(CheckSession.status == SessionStatus.scheduled, CheckSession.scheduled_at <= _now())
                .with_for_update(skip_locked=True)
            )
        )
        run_ids = [rid for cs in due for rid in await start(session, cs)]
    await dispatch.check_runs(run_ids)
    return len(due)
