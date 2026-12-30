import uuid
from dataclasses import dataclass
from pathlib import Path

import sqlalchemy as sa
from fastapi import HTTPException, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.ai.extraction import SUPPORTED_TYPES
from app.auth.client import get_auth_client
from app.auth.rbac import Principal, forbidden, syllabus_filter
from app.config import get_settings
from app.enums import AiStatus, ApprovalStage, RunStatus, Trigger, VersionSource
from app.models import (
    ApprovalEvent,
    AssessmentRun,
    Course,
    Program,
    School,
    Syllabus,
    SyllabusVersion,
    UploadFolder,
    User,
)
from app.services import program_links
from app.services.syllabus_counts import counted
from app.storage import files


def not_found(what: str) -> HTTPException:
    return HTTPException(status.HTTP_404_NOT_FOUND, f"{what} not found")


async def get_syllabus(session: AsyncSession, syllabus_id: uuid.UUID, *, lock: bool = False) -> Syllabus:
    query = sa.select(Syllabus).where(Syllabus.id == syllabus_id)
    if lock:
        query = query.with_for_update()
    syllabus = await session.scalar(query)
    if syllabus is None:
        raise not_found("Syllabus")
    return syllabus


async def get_version(session: AsyncSession, version_id: uuid.UUID) -> SyllabusVersion:
    version = await session.get(SyllabusVersion, version_id)
    if version is None:
        raise not_found("Version")
    return version


async def current_version(session: AsyncSession, syllabus: Syllabus) -> SyllabusVersion | None:
    return await session.scalar(
        sa.select(SyllabusVersion).where(
            SyllabusVersion.syllabus_id == syllabus.id, SyllabusVersion.version == syllabus.current_version
        )
    )


async def create_syllabus(
    session: AsyncSession,
    *,
    course: Course,
    professor_id: uuid.UUID,
    language: str,
    semester: str,
    folder_id: uuid.UUID | None = None,
) -> Syllabus:
    exists = await session.scalar(
        sa.select(Syllabus.id).where(Syllabus.course_id == course.id, Syllabus.semester == semester)
    )
    if exists:
        raise HTTPException(status.HTTP_409_CONFLICT, f"{course.name} already has a syllabus for {semester}")
    syllabus = Syllabus(
        course_id=course.id,
        professor_id=professor_id,
        language=language,
        semester=semester,
        current_version=0,
        ai_status=AiStatus.not_checked,
        approval_stage=ApprovalStage.draft,
        folder_id=folder_id,
    )
    session.add(syllabus)
    await session.flush()
    return syllabus


def validate_upload(filename: str, data: bytes) -> str:
    suffix = Path(filename).suffix.lower()
    if suffix not in SUPPORTED_TYPES:
        raise HTTPException(status.HTTP_415_UNSUPPORTED_MEDIA_TYPE, "Upload a .docx or .pdf file")
    if len(data) > get_settings().max_upload_mb * 1024 * 1024:
        raise HTTPException(
            status.HTTP_413_CONTENT_TOO_LARGE, f"File exceeds {get_settings().max_upload_mb} MB"
        )
    if not data:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "The file is empty")
    return SUPPORTED_TYPES[suffix]


async def _school_folder(session: AsyncSession, syllabus: Syllabus) -> uuid.UUID | None:
    """Professors upload without choosing a folder: the file goes to their School's folder for the semester."""
    return await session.scalar(
        sa.select(UploadFolder.id)
        .join(Program, Program.school_id == UploadFolder.school_id)
        .join(Course, Course.program_id == Program.id)
        .where(Course.id == syllabus.course_id, UploadFolder.semester == syllabus.semester)
        .order_by(UploadFolder.drive_folder_id.is_(None), UploadFolder.path)
        .limit(1)
    )


async def add_version(
    session: AsyncSession,
    syllabus: Syllabus,
    *,
    filename: str,
    data: bytes,
    user_id: uuid.UUID,
    source: VersionSource,
    folder_id: uuid.UUID | None = None,
) -> SyllabusVersion:
    """Store a new immutable version. The syllabus re-enters the workflow at Draft until its check completes."""
    folder_id = folder_id or syllabus.folder_id or await _school_folder(session, syllabus)
    content_type = validate_upload(filename, data)
    email = await session.scalar(sa.select(User.email).where(User.id == user_id))
    if not email or not await get_auth_client().verify_account(email):
        raise forbidden("This account may not store files in Google Drive")
    number = syllabus.current_version + 1
    stored = files.save_version_file(syllabus.id, number, filename, data)
    version = SyllabusVersion(
        syllabus_id=syllabus.id,
        version=number,
        filename=files.safe_filename(filename),
        file_path=stored.relative_path,
        content_type=content_type,
        size=stored.size,
        sha256=stored.sha256,
        created_by=user_id,
        source=source,
        folder_id=folder_id,
    )
    session.add(version)
    previous_stage = syllabus.approval_stage
    syllabus.current_version = number
    syllabus.issues = None
    syllabus.critical_issues = None
    syllabus.major_issues = None
    syllabus.ai_status = AiStatus.not_checked
    syllabus.approval_stage = ApprovalStage.draft
    if folder_id:
        syllabus.folder_id = folder_id
    session.add(
        ApprovalEvent(
            syllabus_id=syllabus.id,
            kind="version",
            version=number,
            from_stage=previous_stage,
            to_stage=ApprovalStage.draft,
            actor_id=user_id,
            comment=f"Uploaded v{number} ({version.filename})",
        )
    )
    await session.flush()
    return version


@dataclass
class SyllabusFilters:
    semester: str | None = None
    school_id: uuid.UUID | None = None
    program_id: uuid.UUID | None = None
    course_id: uuid.UUID | None = None
    ai_status: AiStatus | None = None
    approval_stage: ApprovalStage | None = None
    language: str | None = None
    q: str | None = None
    mine: bool = False
    discipline: str | None = None
    # Syllabi whose file left Google Drive are hidden unless asked for.
    include_missing: bool = False
    folder_id: uuid.UUID | None = None
    # Syllabi an administrator left out are hidden unless asked for.
    include_excluded: bool = False
    # Only those an AI check takes, not ones waiting for the School's choice.
    counted: bool = False


def syllabus_rows_query(principal: Principal, *, filtered: bool = True) -> sa.Select:
    current = sa.and_(
        SyllabusVersion.syllabus_id == Syllabus.id, SyllabusVersion.version == Syllabus.current_version
    )
    current_drive_file = sa.select(SyllabusVersion.drive_file_id).where(current).scalar_subquery()
    current_source = sa.select(SyllabusVersion.source).where(current).scalar_subquery()
    last_checked = (
        sa.select(sa.func.max(SyllabusVersion.version))
        .join(AssessmentRun, AssessmentRun.version_id == SyllabusVersion.id)
        .where(SyllabusVersion.syllabus_id == Syllabus.id, AssessmentRun.status == RunStatus.completed)
        .scalar_subquery()
    )

    def latest_of(column):
        """A column of the latest completed check of the current version."""
        return (
            sa.select(column)
            .join(SyllabusVersion, SyllabusVersion.id == AssessmentRun.version_id)
            .where(current, AssessmentRun.status == RunStatus.completed)
            .order_by(AssessmentRun.completed_at.desc())
            .limit(1)
            .scalar_subquery()
        )

    latest_trigger = latest_of(AssessmentRun.trigger)
    latest_model = latest_of(AssessmentRun.model_version)
    return (
        sa.select(
            Syllabus,
            latest_trigger.label("latest_trigger"),
            latest_model.label("latest_model"),
            Course.name.label("course_name"),
            Course.slug.label("course_slug"),
            Course.lead_id,
            Course.discipline.label("discipline"),
            current_drive_file.label("current_drive_file_id"),
            current_source.label("current_source"),
            last_checked.label("last_checked_version"),
            Program.id.label("program_id"),
            Program.name.label("program_name"),
            School.id.label("school_id"),
            School.name.label("school_name"),
            User.name.label("professor_name"),
            UploadFolder.path.label("folder_path"),
        )
        .join(Course, Course.id == Syllabus.course_id)
        .join(Program, Program.id == Course.program_id)
        .join(School, School.id == Program.school_id)
        .outerjoin(User, User.id == Syllabus.professor_id)
        .outerjoin(UploadFolder, UploadFolder.id == Syllabus.folder_id)
        .where(syllabus_filter(principal) if filtered else sa.true())
    )


def apply_filters(query: sa.Select, f: SyllabusFilters, principal: Principal) -> sa.Select:
    if f.semester:
        query = query.where(Syllabus.semester == f.semester)
    if f.school_id:
        query = query.where(School.id == f.school_id)
    if f.course_id:
        query = query.where(Course.id == f.course_id)
    if f.ai_status:
        query = query.where(Syllabus.ai_status == f.ai_status)
    if f.approval_stage:
        query = query.where(Syllabus.approval_stage == f.approval_stage)
    if f.language:
        query = query.where(Syllabus.language == f.language)
    if f.q:
        like = f"%{f.q.strip()}%"
        query = query.where(
            sa.or_(
                Course.name.ilike(like),
                Course.discipline.ilike(like),
                User.name.ilike(like),
                Syllabus.authors["folder"].astext.ilike(like),
                Program.name.ilike(like),
            )
        )
    if f.mine:
        query = query.where(Course.lead_id == principal.id)
    if f.discipline:
        query = query.where(Course.discipline == f.discipline)
    if f.folder_id:
        query = query.where(Syllabus.folder_id == f.folder_id)
    if not f.include_missing:
        query = query.where(Syllabus.drive_missing_at.is_(None))
    if not f.include_excluded:
        query = query.where(Syllabus.excluded_at.is_(None))
        # A file the School set aside for another one is in no count, but its professor still finds it.
        if not (f.mine or f.course_id):
            query = query.where(Syllabus.inclusion != "excluded")
    if f.counted:
        query = query.where(counted())
    return query


def external_model(trigger: object, model_version: str | None) -> str | None:
    """The name of the outside AI (a person's own Claude, ChatGPT) that made the latest check, else None."""
    if trigger not in (Trigger.external_ai, Trigger.external_ai.value):
        return None
    return (model_version or "").removeprefix("external:").strip() or "AI"


async def external_models(session: AsyncSession, syllabus_ids: list[uuid.UUID]) -> dict[uuid.UUID, str]:
    """For the syllabi whose latest completed check of the current version was an outside AI's: its name."""
    if not syllabus_ids:
        return {}
    rows = await session.execute(
        sa.select(Syllabus.id, AssessmentRun.trigger, AssessmentRun.model_version)
        .join(
            SyllabusVersion,
            sa.and_(
                SyllabusVersion.syllabus_id == Syllabus.id,
                SyllabusVersion.version == Syllabus.current_version,
            ),
        )
        .join(AssessmentRun, AssessmentRun.version_id == SyllabusVersion.id)
        .where(Syllabus.id.in_(syllabus_ids), AssessmentRun.status == RunStatus.completed)
        .order_by(Syllabus.id, AssessmentRun.completed_at.desc())
        .distinct(Syllabus.id)
    )
    found = {sid: external_model(trigger, model) for sid, trigger, model in rows.all()}
    return {sid: name for sid, name in found.items() if name}


def row_to_dict(row: sa.Row, programs: list[program_links.KnownProgram] | None = None) -> dict:
    s: Syllabus = row[0]
    return {
        "id": s.id,
        "course_id": s.course_id,
        "course_name": row.course_name,
        "course_slug": row.course_slug,
        "course_lead_id": row.lead_id,
        "program_id": row.program_id,
        "program_name": row.program_name,
        "programs": [p._asdict() for p in programs or []],
        "school_id": row.school_id,
        "school_name": row.school_name,
        "professor_id": s.professor_id,
        "professor_name": row.professor_name or (s.authors or {}).get("folder"),
        "language": s.language,
        "semester": s.semester,
        "current_version": s.current_version,
        "ai_status": s.ai_status,
        "approval_stage": s.approval_stage,
        "issues": s.issues,
        "critical_issues": s.critical_issues,
        "major_issues": s.major_issues,
        "folder_path": row.folder_path,
        "updated_at": s.updated_at,
        "discipline": row.discipline,
        "drive_link": drive_link(row.current_drive_file_id),
        "in_drive": row.current_source == VersionSource.drive,
        "drive_missing": s.drive_missing_at is not None,
        "excluded": s.excluded_at is not None,
        "exclusion_reason": s.exclusion_reason,
        "inclusion": s.inclusion,
        "last_checked_version": row.last_checked_version,
        "external_model": external_model(row.latest_trigger, row.latest_model),
        # The file changed in Drive after its last completed check: the current version is not checked yet.
        "drive_changed": row.current_source == VersionSource.drive
        and row.last_checked_version is not None
        and row.last_checked_version < s.current_version,
    }


def drive_link(drive_file_id: str | None) -> str | None:
    from app.services.drive_catalog import drive_link as link

    return link(drive_file_id)


async def list_syllabi(
    session: AsyncSession, principal: Principal, f: SyllabusFilters, *, limit: int, offset: int
) -> tuple[list[dict], int]:
    query = apply_filters(syllabus_rows_query(principal), f, principal)
    if f.program_id:
        query = query.where(await program_links.in_program(session, f.program_id))
    total = await session.scalar(sa.select(sa.func.count()).select_from(query.subquery())) or 0
    rows = (
        await session.execute(query.order_by(Syllabus.updated_at.desc()).limit(limit).offset(offset))
    ).all()
    known = await program_links.known_programs(session, [r[0].course_id for r in rows])
    return [row_to_dict(r, known.get(r[0].course_id)) for r in rows], total


async def syllabus_detail(session: AsyncSession, principal: Principal, syllabus_id: uuid.UUID) -> dict:
    row = (
        await session.execute(syllabus_rows_query(principal).where(Syllabus.id == syllabus_id))
    ).one_or_none()
    if row is None:
        # A teacher the semester's course list names for this course sees it too.
        from app.auth.rbac import names_as_teacher

        syllabus = await session.get(Syllabus, syllabus_id)
        if syllabus is not None and await names_as_teacher(session, principal, syllabus):
            query = syllabus_rows_query(principal, filtered=False).where(Syllabus.id == syllabus_id)
            row = (await session.execute(query)).one_or_none()
    if row is None:
        raise not_found("Syllabus")
    course_id = row[0].course_id
    return row_to_dict(row, (await program_links.known_programs(session, [course_id])).get(course_id))
