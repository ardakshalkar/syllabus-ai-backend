import asyncio
import re
import uuid
from datetime import UTC, datetime
from typing import Annotated

import sqlalchemy as sa
from fastapi import APIRouter, Header, HTTPException, Response, status

from app.auth.rbac import ensure_intake, forbidden, manages_school
from app.config import get_settings
from app.deps import CurrentUser, DbSession
from app.enums import (
    AiStatus,
    ApprovalStage,
    FolderStatus,
    IntakeMode,
    Role,
    RunStatus,
    SessionItemStatus,
    SessionStatus,
    VersionSource,
)
from app.library.config import get_library_config
from app.models import (
    AssessmentRun,
    CatalogEvent,
    CheckSession,
    Course,
    Program,
    RubricVersion,
    School,
    SessionItem,
    Syllabus,
    SyllabusVersion,
    UploadFolder,
    User,
)
from app.models.org import RoleAssignment, course_instructors
from app.schemas.catalog import (
    CatalogEventOut,
    CollectionFolderOut,
    CollectionSchoolOut,
    CourseIn,
    CourseOut,
    DisciplineIn,
    DisciplinePatch,
    ExclusionIn,
    ExclusionOut,
    FolderContentsOut,
    FolderIn,
    FolderOut,
    FolderPatch,
    FolderReadOut,
    IntakeModeIn,
    IntegrationsOut,
    MyCourseIn,
    ProfessorOut,
    ProgramDetailOut,
    ProgramIn,
    ProgramOut,
    ProgramPatch,
    ProgramTitles,
    ResponsibleOut,
    RubricOut,
    SchoolIn,
    SchoolOut,
)
from app.services import catalog_edit, course_list, drive_admin, drive_catalog, notifications
from app.services.sessions import ensure_can_manage, settle_open_sessions
from app.services.syllabus_counts import counted, live, waiting
from app.storage import drive, drive_config
from app.storage.drive import GONE_HINT, explain_folder_error, folder_exists, share_hint
from app.workers import dispatch

router = APIRouter(tags=["catalog"])


@router.get("/schools", response_model=list[SchoolOut])
async def schools(_: CurrentUser, session: DbSession):
    return list(await session.scalars(sa.select(School).order_by(School.name)))


@router.get("/programs", response_model=list[ProgramOut])
async def programs(_: CurrentUser, session: DbSession, school_id: uuid.UUID | None = None):
    query = sa.select(Program).order_by(Program.name)
    if school_id:
        query = query.where(Program.school_id == school_id)
    return [ProgramOut.of(p) for p in await session.scalars(query)]


@router.get("/programs/titles", response_model=list[ProgramTitles])
async def program_titles(_: CurrentUser, session: DbSession):
    """The names of the programs in every language, so any screen that has only `name` can show it in the reader's.
    Columns only: the programs themselves load their outcomes and passports."""
    rows = await session.execute(
        sa.select(Program.name, Program.titles).where(Program.code.is_not(None)).order_by(Program.code)
    )
    return [ProgramTitles(name=name, titles=titles) for name, titles in rows if titles]


@router.get("/programs/{program_id}", response_model=ProgramDetailOut)
async def program(program_id: uuid.UUID, _: CurrentUser, session: DbSession):
    """A program with its learning outcomes and disciplines (imported from narxoz.edu.kz)."""
    found = await session.get(Program, program_id)
    if found is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Program not found")
    return ProgramDetailOut.of(found)


@router.get("/courses", response_model=list[CourseOut])
async def courses(_: CurrentUser, session: DbSession, program_id: uuid.UUID | None = None):
    query = sa.select(Course).order_by(Course.name)
    if program_id:
        query = query.where(Course.program_id == program_id)
    return [
        CourseOut(
            id=c.id,
            slug=c.slug,
            name=c.name,
            program_id=c.program_id,
            credits=c.credits,
            lead_id=c.lead_id,
            instructor_ids=[u.id for u in c.instructors],
        )
        for c in await session.scalars(query)
    ]


@router.get("/professors", response_model=list[ProfessorOut])
async def professors(_: CurrentUser, session: DbSession):
    teaching = sa.select(course_instructors.c.user_id).union(sa.select(Course.lead_id))
    return list(await session.scalars(sa.select(User).where(User.id.in_(teaching)).order_by(User.name)))


@router.get("/rubric", response_model=RubricOut)
async def rubric(_: CurrentUser, session: DbSession, code: str | None = None):
    query = sa.select(RubricVersion).where(RubricVersion.is_draft.is_(False))  # drafts: /admin/rubric only
    query = (
        query.where(RubricVersion.code == code) if code else query.where(RubricVersion.is_active.is_(True))
    )
    found = await session.scalar(query)
    if found is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Rubric not found")
    return found


async def _commit(session: DbSession, conflict: str) -> None:
    """Slugs are unique in the database; turn the violation into a 409 rather than a 500."""
    try:
        await session.commit()
    except sa.exc.IntegrityError as exc:
        raise HTTPException(status.HTTP_409_CONFLICT, conflict) from exc


@router.post("/schools", response_model=SchoolOut, status_code=status.HTTP_201_CREATED)
async def create_school(body: SchoolIn, principal: CurrentUser, session: DbSession):
    if not principal.university_wide:
        raise forbidden("Only an administrator, the Provost Office or KOK can add a School")
    school = School(slug=body.slug, name=body.name.strip())
    session.add(school)
    await _commit(session, "A School with this slug already exists")
    return school


@router.post("/programs", response_model=ProgramOut, status_code=status.HTTP_201_CREATED)
async def create_program(
    body: ProgramIn,
    principal: CurrentUser,
    session: DbSession,
    x_client: Annotated[str | None, Header()] = None,
):
    # The Provost Office, KOK, or the administrator of the School the program belongs to.
    ensure_can_manage(principal, body.school_id)
    if await session.get(School, body.school_id) is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "School not found")
    program = Program(
        id=uuid.uuid4(),  # now, not at the insert: the change log below names it
        slug=body.slug,
        name=body.name.strip(),
        school_id=body.school_id,
        degree_level=body.degree_level.strip(),
        passport_text=body.passport_text,
        code=catalog_edit.clean_code(body.code),
        details_edited_at=datetime.now(UTC),
        outcomes=[],  # set, so ProgramOut.of does not lazy-load them (no implicit IO under asyncio)
        disciplines=[],
    )
    session.add(program)
    catalog_edit.record(
        session,
        user_id=principal.id,
        channel=catalog_edit.channel_of(x_client),
        program=program,
        entity="program",
        action="create",
        summary=f"Created program {program.code or program.slug} {program.name}",
    )
    await _commit(session, "A program with this slug or code already exists")
    return ProgramOut.of(program)


MAY = "Only the Provost Office, KOK, an administrator or the program's School administrator can do this"


async def _managed_program(session: DbSession, principal, program_id: uuid.UUID) -> Program:
    program = await session.get(Program, program_id)
    if program is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Program not found")
    if not manages_school(principal, program.school_id):
        raise forbidden(MAY)
    return program


@router.patch("/programs/{program_id}", response_model=ProgramDetailOut)
async def update_program(
    program_id: uuid.UUID,
    body: ProgramPatch,
    principal: CurrentUser,
    session: DbSession,
    x_client: Annotated[str | None, Header()] = None,
):
    """Changes the name, level, passport or code. An import then leaves these fields as they are."""
    program = await _managed_program(session, principal, program_id)
    await catalog_edit.update_program(
        session,
        program,
        body.model_dump(exclude_unset=True),
        user_id=principal.id,
        channel=catalog_edit.channel_of(x_client),
    )
    await _commit(session, "A program with this code already exists")
    await session.refresh(program)
    return ProgramDetailOut.of(program)


@router.delete("/programs/{program_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_program(
    program_id: uuid.UUID,
    principal: CurrentUser,
    session: DbSession,
    x_client: Annotated[str | None, Header()] = None,
) -> Response:
    """Deletes a program no course is filed under. An imported program comes back with the next import."""
    program = await _managed_program(session, principal, program_id)
    await catalog_edit.delete_program(
        session, program, user_id=principal.id, channel=catalog_edit.channel_of(x_client)
    )
    await session.commit()
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.post(
    "/programs/{program_id}/disciplines", response_model=ProgramDetailOut, status_code=status.HTTP_201_CREATED
)
async def add_discipline(
    program_id: uuid.UUID,
    body: DisciplineIn,
    principal: CurrentUser,
    session: DbSession,
    x_client: Annotated[str | None, Header()] = None,
):
    """Adds a course to the program's list. It is kept through later imports."""
    program = await _managed_program(session, principal, program_id)
    await catalog_edit.add_discipline(
        session,
        program,
        body.name,
        body.is_profile,
        user_id=principal.id,
        channel=catalog_edit.channel_of(x_client),
    )
    await session.commit()
    await session.refresh(program)
    return ProgramDetailOut.of(program)


@router.patch("/programs/{program_id}/disciplines/{number}", response_model=ProgramDetailOut)
async def edit_discipline(
    program_id: uuid.UUID,
    number: int,
    body: DisciplinePatch,
    principal: CurrentUser,
    session: DbSession,
    x_client: Annotated[str | None, Header()] = None,
):
    """Changes a course name or whether it is a profile subject. An imported course keeps the change."""
    program = await _managed_program(session, principal, program_id)
    await catalog_edit.edit_discipline(
        session,
        program,
        number,
        body.name,
        body.is_profile,
        user_id=principal.id,
        channel=catalog_edit.channel_of(x_client),
    )
    await session.commit()
    await session.refresh(program)
    return ProgramDetailOut.of(program)


@router.delete("/programs/{program_id}/disciplines/{number}", response_model=ProgramDetailOut)
async def delete_discipline(
    program_id: uuid.UUID,
    number: int,
    principal: CurrentUser,
    session: DbSession,
    x_client: Annotated[str | None, Header()] = None,
):
    """Removes a course added by hand. One from narxoz.edu.kz is edited instead (409)."""
    program = await _managed_program(session, principal, program_id)
    await catalog_edit.remove_discipline(
        session, program, number, user_id=principal.id, channel=catalog_edit.channel_of(x_client)
    )
    await session.commit()
    await session.refresh(program)
    return ProgramDetailOut.of(program)


@router.get("/programs/{program_id}/events", response_model=list[CatalogEventOut])
async def program_events(program_id: uuid.UUID, principal: CurrentUser, session: DbSession, limit: int = 100):
    """Who changed the program, its outcomes or its courses, newest first. Stays after the program is deleted."""
    program = await session.get(Program, program_id)
    if program is not None and not manages_school(principal, program.school_id):
        raise forbidden(MAY)
    if program is None and not principal.university_wide:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Program not found")
    rows = await session.scalars(
        sa.select(CatalogEvent)
        .where(CatalogEvent.program_id == program_id)
        .order_by(CatalogEvent.created_at.desc())
        .limit(min(max(limit, 1), 500))
    )
    return list(rows)


@router.post("/courses", response_model=CourseOut, status_code=status.HTTP_201_CREATED)
async def create_course(body: CourseIn, principal: CurrentUser, session: DbSession):
    program = await session.get(Program, body.program_id)
    if program is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Program not found")
    may_add = manages_school(principal, program.school_id) or (
        principal.has(Role.program_head) and program.id in principal.program_ids
    )
    if not may_add:
        raise forbidden(
            "Only the Provost Office, KOK, the School administrator or the program head can add a course"
        )
    # The lead teaches the course, so they join the instructors whether or not they were listed.
    wanted = list(dict.fromkeys([body.lead_id, *body.instructor_ids]))
    people = {u.id: u for u in await session.scalars(sa.select(User).where(User.id.in_(wanted)))}
    if missing := [str(i) for i in wanted if i not in people]:
        raise HTTPException(status.HTTP_404_NOT_FOUND, f"Unknown user: {', '.join(missing)}")
    course = Course(
        slug=body.slug,
        name=body.name.strip(),
        program_id=body.program_id,
        credits=body.credits,
        lead_id=body.lead_id,
    )
    course.instructors = [people[i] for i in wanted]
    session.add(course)
    await _commit(session, "A course with this slug already exists")
    return CourseOut(
        id=course.id,
        slug=course.slug,
        name=course.name,
        program_id=course.program_id,
        credits=course.credits,
        lead_id=course.lead_id,
        instructor_ids=wanted,
    )


@router.put("/schools/{school_id}/intake-mode", response_model=SchoolOut)
async def set_intake_mode(
    school_id: uuid.UUID, body: IntakeModeIn, principal: CurrentUser, session: DbSession
):
    """Switch how this School takes syllabi: collected from Drive, or uploaded by its professors. Syllabi
    already in the system stay; only the way new ones arrive changes."""
    ensure_can_manage(principal, school_id)
    school = await session.get(School, school_id)
    if school is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "School not found")
    school.intake_mode = body.intake_mode.value
    await session.commit()
    return school


def _course_slug(school: School, name: str) -> str:
    """A url-safe slug from the school's and the course's name; the random tail keeps two courses apart."""
    words = re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-") or "course"
    return f"{school.slug}-{words[: 59 - len(school.slug) - 7].strip('-') or 'course'}-{uuid.uuid4().hex[:6]}"


@router.post("/my-courses", response_model=CourseOut, status_code=status.HTTP_201_CREATED)
async def create_my_course(body: MyCourseIn, principal: CurrentUser, session: DbSession, response: Response):
    """A professor adds the course they will upload a syllabus for, in a School whose professors upload.
    They lead it. The same name under the same program is returned again (200) instead of added twice."""
    if not principal.has(Role.professor):
        raise forbidden("Only a professor can add a course to upload a syllabus for")
    school = await session.get(School, body.school_id)
    if school is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "School not found")
    await ensure_intake(session, school.id, IntakeMode.upload)
    programs = sa.select(Program).where(Program.school_id == school.id)
    if body.program_id is not None:
        program = await session.scalar(programs.where(Program.id == body.program_id))
        if program is None:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "This School has no such program")
    else:  # the School's placeholder program, the same one Drive courses are filed under
        program = await session.scalar(programs.order_by(Program.code.is_not(None), Program.name).limit(1))
        if program is None:
            raise HTTPException(
                status.HTTP_409_CONFLICT, "This School has no program yet: ask its administrator"
            )
    name = " ".join(body.name.split())
    course = await session.scalar(
        sa.select(Course).where(
            Course.program_id == program.id,
            sa.func.lower(Course.name) == name.lower(),
            Course.lead_id == principal.id,
        )
    )
    if course is None:
        me = await session.get(User, principal.id)
        assert me is not None
        course = Course(
            slug=_course_slug(school, name),
            name=name,
            program_id=program.id,
            credits=body.credits,
            lead_id=principal.id,
        )
        course.instructors = [me]
        session.add(course)
        await session.commit()
    else:
        response.status_code = status.HTTP_200_OK
    return CourseOut(
        id=course.id,
        slug=course.slug,
        name=course.name,
        program_id=course.program_id,
        credits=course.credits,
        lead_id=course.lead_id,
        instructor_ids=[principal.id],
    )


@router.get("/integrations", response_model=IntegrationsOut)
async def integrations(_: CurrentUser) -> IntegrationsOut:
    """What each connection is backed by, for the Settings screen: read from the settings (and for Drive the
    key uploaded in the app), so the screen cannot drift from what the app really does."""
    s = get_settings()
    return IntegrationsOut(
        auth=s.auth_provider,  # stub, google or http
        drive=(await drive_config.refresh()).provider,  # stub or google
        email=s.email_backend,
        llm=s.llm_provider,
        library=get_library_config().provider,
    )


# A School registers its folder by pasting the link out of the Drive address bar, so the id is taken from
# whatever they paste: ".../folders/<id>", an "id=<id>" query, or the bare id itself.
_DRIVE_ID = re.compile(r"(?:/folders/|[?&]id=)([A-Za-z0-9_-]{10,})")


def drive_folder_id_from(text: str) -> str:
    cleaned = text.strip()
    found = _DRIVE_ID.search(cleaned)
    if found:
        return found.group(1)
    # A bare id: anything else is a link we failed to read, and saying so beats storing it and finding out later.
    if re.fullmatch(r"[A-Za-z0-9_-]{10,}", cleaned):
        return cleaned
    raise HTTPException(
        status.HTTP_422_UNPROCESSABLE_CONTENT,
        "This does not look like a Drive folder link. Open the folder in Google Drive and copy its address.",
    )


async def _folder_out(session: DbSession, folder: UploadFolder) -> FolderOut:
    files, checked = (
        await session.execute(
            sa.select(
                sa.func.count(Syllabus.id),
                sa.func.count(Syllabus.id).filter(
                    Syllabus.ai_status.in_([AiStatus.checked, AiStatus.needs_revision])
                ),
            ).where(Syllabus.folder_id == folder.id)
        )
    ).one()
    last_synced_at = await session.scalar(
        sa.select(sa.func.max(SyllabusVersion.drive_synced_at)).where(SyllabusVersion.folder_id == folder.id)
    )
    return FolderOut(
        id=folder.id,
        school_id=folder.school_id,
        path=folder.path,
        semester=folder.semester,
        drive_folder_id=folder.drive_folder_id,
        last_synced_at=last_synced_at,
        files=files,
        checked=checked,
        status=folder.status,
        declared_at=folder.declared_at,
        declared_by=folder.declared_by.name if folder.declared_by else None,
    )


DUPLICATE_FOLDER_NAME = (
    "This School already has a folder with this name for this semester. "
    "Give the new folder a different name, for example add the department to it."
)


async def _checked_drive_folder(drive_folder_id: str | None) -> str | None:
    cleaned = (drive_folder_id or "").strip()
    if not cleaned:
        return None
    folder_id = drive_folder_id_from(cleaned)
    await drive_config.refresh()
    if not await asyncio.to_thread(drive.get_drive().folder_accessible, folder_id):
        # Much the commonest cause is a folder that was never shared, which otherwise reads as an empty one;
        # the other is a link to a folder that no longer exists, which sharing would not fix.
        if await asyncio.to_thread(folder_exists, folder_id) is False:
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, GONE_HINT)
        account = (await drive_admin.status()).get("client_email")
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, share_hint(account))
    return folder_id


@router.get("/schools/{school_id}/folders", response_model=list[FolderOut])
async def list_folders(school_id: uuid.UUID, principal: CurrentUser, session: DbSession):
    if not (principal.university_wide or school_id in principal.school_ids):
        raise HTTPException(status.HTTP_404_NOT_FOUND, "School not found")
    folders = await session.scalars(
        sa.select(UploadFolder).where(UploadFolder.school_id == school_id).order_by(UploadFolder.path)
    )
    return [await _folder_out(session, f) for f in folders]


@router.post("/schools/{school_id}/folders", response_model=FolderOut, status_code=status.HTTP_201_CREATED)
async def create_folder(school_id: uuid.UUID, body: FolderIn, principal: CurrentUser, session: DbSession):
    ensure_can_manage(principal, school_id)
    if await session.get(School, school_id) is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "School not found")
    await ensure_intake(session, school_id, IntakeMode.drive)
    await course_list.ensure_writable(session, body.semester)
    folder = UploadFolder(
        school_id=school_id,
        path=body.path.strip(),
        semester=body.semester,
        drive_folder_id=await _checked_drive_folder(body.drive_folder_id),
        status=body.status,
        declared_at=datetime.now(UTC),
        declared_by_id=principal.id,
    )
    session.add(folder)
    try:
        await session.commit()
    except sa.exc.IntegrityError as exc:
        raise HTTPException(status.HTTP_409_CONFLICT, DUPLICATE_FOLDER_NAME) from exc
    return await _folder_out(session, folder)


async def _visible_folder(session, principal, folder_id: uuid.UUID) -> UploadFolder:
    """A folder of a School this person answers for or reads: the university-wide roles, its School's
    administrators, and the Heads of its programs."""
    folder = await session.get(UploadFolder, folder_id)
    if folder is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Folder not found")
    if principal.university_wide or folder.school_id in principal.school_ids:
        return folder
    if principal.program_ids and folder.school_id in set(
        (
            await session.scalars(sa.select(Program.school_id).where(Program.id.in_(principal.program_ids)))
        ).all()
    ):
        return folder
    raise HTTPException(status.HTTP_404_NOT_FOUND, "Folder not found")


@router.get("/folders/{folder_id}/contents", response_model=FolderContentsOut)
async def folder_contents(
    folder_id: uuid.UUID, principal: CurrentUser, session: DbSession, refresh: bool = False
):
    """What is inside the folder: course folders, their files, and which the app has read. From the listing
    saved at the last look into Drive; `refresh=true` lists Drive again."""
    folder = await _visible_folder(session, principal, folder_id)
    try:
        return await drive_catalog.folder_contents(session, folder, refresh=refresh)
    except ValueError as exc:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, str(exc)) from exc
    except Exception as exc:
        account = (await drive_admin.status()).get("client_email")
        message = await explain_folder_error(exc, account, folder.drive_folder_id)
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, message) from exc


@router.post("/folders/{folder_id}/read", response_model=FolderReadOut)
async def read_folder(folder_id: uuid.UUID, principal: CurrentUser, session: DbSession, reuse: bool = False):
    """Read this one folder from Drive now and map its syllabi into the app: a course per syllabus file.
    The outcome, error included, is also kept on the folder for Syllabus collection."""
    folder = await _visible_folder(session, principal, folder_id)
    ensure_can_manage(principal, folder.school_id)
    await ensure_intake(session, folder.school_id, IntakeMode.drive)
    # reuse=true: a listing taken in the last few minutes (by "Choose files") is used instead of a new one.
    report = await drive_catalog.sync_folder(
        folder.id, reuse_listing_s=drive_catalog.LISTING_REUSE_S if reuse else 0
    )
    if report.added or report.updated:
        # Start opening the new files now, so the cost window before a check finds them counted.
        await dispatch.count_new_files()
    return FolderReadOut(
        folder_id=folder.id,
        disciplines=report.disciplines,
        files=report.files,
        added=report.added,
        updated=report.updated,
        unchanged=report.unchanged,
        missing=report.missing,
        error=report.error,
    )


@router.put("/folders/{folder_id}/exclusions", response_model=ExclusionOut)
async def set_exclusion(folder_id: uuid.UUID, body: ExclusionIn, principal: CurrentUser, session: DbSession):
    """Exclude files and course folders from being read in, or include them again, in one go. Who manages
    the School does."""
    folder = await _visible_folder(session, principal, folder_id)
    ensure_can_manage(principal, folder.school_id)
    ids = list(folder.excluded_drive_ids or [])
    for item, excluded in [(i, True) for i in body.exclude] + [(i, False) for i in body.include]:
        ids = await drive_catalog.set_excluded(session, folder, item.drive_id, item.name, excluded)
    await session.commit()
    return ExclusionOut(excluded_drive_ids=ids)


@router.patch("/folders/{folder_id}", response_model=FolderOut)
async def update_folder(folder_id: uuid.UUID, body: FolderPatch, principal: CurrentUser, session: DbSession):
    folder = await session.get(UploadFolder, folder_id)
    if folder is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Folder not found")
    ensure_can_manage(principal, folder.school_id)
    await course_list.ensure_writable(session, folder.semester)
    # Sending null for drive_folder_id disconnects the folder; other fields ignore null.
    if "drive_folder_id" in body.model_fields_set:
        folder.drive_folder_id = await _checked_drive_folder(body.drive_folder_id)
    said = "status" in body.model_fields_set
    # Folders of a School are often marked ready together, in requests that run side by side: one waits for the
    # other here, so the last of them sees every folder ready and the Provost Office is told once.
    if body.status == FolderStatus.ready:
        await session.get(School, folder.school_id, with_for_update=True)
        await session.refresh(folder, ["status"])
    became_ready = body.status == FolderStatus.ready and folder.status != FolderStatus.ready
    for key, value in body.model_dump(exclude_none=True, exclude={"drive_folder_id"}).items():
        setattr(folder, key, value.strip() if isinstance(value, str) else value)
    # Record who last spoke for the School, so the Provost Office can see whose claim it is reading.
    if said:
        folder.declared_at = datetime.now(UTC)
        folder.declared_by_id = principal.id
    try:
        await session.flush()
        if became_ready:
            await notifications.school_ready(session, folder.school_id, folder.semester, by=principal.id)
        await session.commit()
    except sa.exc.IntegrityError as exc:
        raise HTTPException(status.HTTP_409_CONFLICT, DUPLICATE_FOLDER_NAME) from exc
    return await _folder_out(session, folder)


@router.delete("/folders/{folder_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_folder(folder_id: uuid.UUID, principal: CurrentUser, session: DbSession) -> Response:
    """Remove a folder a School registered, with what was read in from it.

    Syllabi read from Drive go with the folder (and the course its file created, if nothing else uses it);
    one uploaded in the app is only detached, since it is a professor's own file and not the folder's.
    """
    folder = await session.get(UploadFolder, folder_id)
    if folder is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Folder not found")
    ensure_can_manage(principal, folder.school_id)

    in_folder = sa.select(Syllabus.id).where(Syllabus.folder_id == folder.id)
    syllabi = (await session.scalars(sa.select(Syllabus).where(Syllabus.folder_id == folder.id))).all()
    # A syllabus with any version uploaded in the app is a professor's own: detach it, never delete it.
    uploaded = set(
        (
            await session.scalars(
                sa.select(SyllabusVersion.syllabus_id).where(
                    SyllabusVersion.syllabus_id.in_(in_folder),
                    SyllabusVersion.source != VersionSource.drive,
                )
            )
        ).all()
    )
    gone = [s for s in syllabi if s.id not in uploaded]
    for s in syllabi:
        if s.id in uploaded:
            s.folder_id = None
    await session.execute(
        sa.update(SyllabusVersion).where(SyllabusVersion.folder_id == folder.id).values(folder_id=None)
    )
    await session.flush()
    if gone:
        gone_ids = [s.id for s in gone]
        await session.execute(sa.delete(Syllabus).where(Syllabus.id.in_(gone_ids)))
        # A Drive file creates its own course (drive_catalog._apply); drop the ones left with no syllabus.
        await session.execute(
            sa.delete(Course).where(
                Course.id.in_({s.course_id for s in gone}),
                Course.slug.like("drive-%"),
                ~sa.exists().where(Syllabus.course_id == Course.id),
            )
        )
        await session.flush()
        # A check of this folder, or of a School still waiting on these files, lost its items with them.
        await settle_open_sessions(session)
    await session.delete(folder)
    await session.commit()
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.get("/collection", response_model=list[CollectionSchoolOut])
async def collection(semester: str, principal: CurrentUser, session: DbSession):
    """Where each School stands in collecting its syllabi for a semester.

    A School registers as many Drive folders as it likes, so each row carries all of them. A School that
    has registered none still gets a row: that is precisely what this screen exists to show, and anything
    counted from the files alone can only describe the Schools that already uploaded something.
    """
    schools = (await session.scalars(sa.select(School).order_by(School.name))).all()
    if not principal.university_wide:
        # A Head of Program is scoped to a program, not a School, but collection is reported per School:
        # resolve the Schools their programs belong to, so a Head can see where their own stands.
        visible = set(principal.school_ids)
        if principal.program_ids:
            visible |= set(
                (
                    await session.scalars(
                        sa.select(Program.school_id).where(Program.id.in_(principal.program_ids))
                    )
                ).all()
            )
        # A professor reads their School's row too, to know which folder their syllabus belongs in.
        teaching = (
            sa.select(course_instructors.c.course_id)
            .where(course_instructors.c.user_id == principal.id)
            .union(sa.select(Course.id).where(Course.lead_id == principal.id))
        )
        visible |= set(
            (
                await session.scalars(
                    sa.select(Program.school_id)
                    .join(Course, Course.program_id == Program.id)
                    .where(Course.id.in_(teaching))
                )
            ).all()
        )
        schools = [s for s in schools if s.id in visible]

    by_school: dict[uuid.UUID, list[UploadFolder]] = {}
    for f in await session.scalars(
        sa.select(UploadFolder).where(UploadFolder.semester == semester).order_by(UploadFolder.path)
    ):
        by_school.setdefault(f.school_id, []).append(f)

    checked_status = sa.and_(counted(), Syllabus.ai_status.in_([AiStatus.checked, AiStatus.needs_revision]))
    # How far each syllabus has come: found, checked by the AI, waiting on a Head, waiting on KOK, approved.
    counts = (
        sa.func.count(Syllabus.id).filter(live()),
        sa.func.count(Syllabus.id).filter(checked_status),
        sa.func.count(Syllabus.id).filter(live(), Syllabus.approval_stage == ApprovalStage.head_review),
        sa.func.count(Syllabus.id).filter(live(), Syllabus.approval_stage == ApprovalStage.kok_review),
        sa.func.count(Syllabus.id).filter(live(), Syllabus.approval_stage == ApprovalStage.approved),
        # Of the found ones, those no check takes until the School says which file of the course counts.
        sa.func.count(Syllabus.id).filter(waiting()),
    )
    zero = (0, 0, 0, 0, 0, 0)
    # Per folder: the syllabi that arrived through it.
    per_folder = {
        row[0]: tuple(row[1:])
        for row in (
            await session.execute(
                sa.select(Syllabus.folder_id, *counts)
                .where(Syllabus.semester == semester, Syllabus.folder_id.is_not(None))
                .group_by(Syllabus.folder_id)
            )
        ).all()
    }
    # Per folder: every syllabus kept for it, also one whose file left Drive or was left out.
    held: dict[uuid.UUID | None, int] = dict(
        (
            await session.execute(
                sa.select(Syllabus.folder_id, sa.func.count(Syllabus.id))
                .where(Syllabus.semester == semester, Syllabus.folder_id.is_not(None))
                .group_by(Syllabus.folder_id)
            )
        )
        .tuples()
        .all()
    )
    # Per folder: what the AI made of its syllabi, and how many it is checking right now.
    ai_per_folder = {
        row[0]: tuple(row[1:])
        for row in (
            await session.execute(
                sa.select(
                    Syllabus.folder_id,
                    sa.func.count(Syllabus.id).filter(checked_status, Syllabus.issues > 0),
                    sa.func.count(Syllabus.id).filter(counted(), Syllabus.ai_status == AiStatus.cannot_check),
                    sa.func.count(Syllabus.id).filter(counted(), Syllabus.ai_status == AiStatus.processing),
                    sa.func.count(Syllabus.id).filter(checked_status, Syllabus.critical_issues > 0),
                )
                .where(Syllabus.semester == semester, Syllabus.folder_id.is_not(None))
                .group_by(Syllabus.folder_id)
            )
        ).all()
    }
    # Per folder: the AI's last finished check and how many of its syllabi that check took. A check is one
    # checking session (one press of "Check"), so its count is the folder's syllabi that session finished; a
    # syllabus checked on its own has no session and counts alone. Newest first, so the first seen is the last.
    last_check: dict[uuid.UUID, tuple[datetime, int]] = {}
    last_session: dict[uuid.UUID, uuid.UUID | None] = {}
    # And how many checks the folder has had in all: each checking session once, each syllabus checked alone once.
    sessions_seen: dict[uuid.UUID, set[uuid.UUID]] = {}
    check_count: dict[uuid.UUID, int] = {}
    for folder_id, session_id, completed_at in (
        await session.execute(
            sa.select(Syllabus.folder_id, AssessmentRun.session_id, AssessmentRun.completed_at)
            .join(SyllabusVersion, SyllabusVersion.id == AssessmentRun.version_id)
            .join(Syllabus, Syllabus.id == SyllabusVersion.syllabus_id)
            .where(
                AssessmentRun.status == RunStatus.completed,
                AssessmentRun.completed_at.is_not(None),
                Syllabus.semester == semester,
                Syllabus.folder_id.is_not(None),
            )
            .order_by(AssessmentRun.completed_at.desc())
        )
    ).all():
        if (
            folder_id is None or completed_at is None
        ):  # the query filters these out; this tells the type checker
            continue
        seen_sessions = sessions_seen.setdefault(folder_id, set())
        if session_id is None or session_id not in seen_sessions:
            check_count[folder_id] = check_count.get(folder_id, 0) + 1
            if session_id is not None:
                seen_sessions.add(session_id)
        if folder_id not in last_check:
            last_check[folder_id] = (completed_at, 0)
            last_session[folder_id] = session_id
        if session_id is not None and session_id == last_session[folder_id]:
            seen = last_check[folder_id]
            last_check[folder_id] = (seen[0], seen[1] + 1)
        elif session_id is None and last_session[folder_id] is None and last_check[folder_id][1] == 0:
            last_check[folder_id] = (completed_at, 1)
    synced = dict(
        (
            await session.execute(
                sa.select(SyllabusVersion.folder_id, sa.func.max(SyllabusVersion.drive_synced_at))
                .where(SyllabusVersion.folder_id.is_not(None))
                .group_by(SyllabusVersion.folder_id)
            )
        ).all()
    )
    # Per School: every syllabus of its courses this semester, whichever way it arrived (a folder, or an
    # upload in the app), since both paths are in use.
    per_school = {
        row[0]: tuple(row[1:])
        for row in (
            await session.execute(
                sa.select(Program.school_id, *counts)
                .join(Course, Course.program_id == Program.id)
                .join(Syllabus, sa.and_(Syllabus.course_id == Course.id, Syllabus.semester == semester))
                .group_by(Program.school_id)
            )
        ).all()
    }
    # What the AI made of each School's syllabi, beyond checked: how many have findings, how many it could not read.
    # "Remaining" is counted exactly as a session with only_unchecked selects (app/services/sessions.py),
    # so the number offered beside "Check remaining" is the number that check will take.
    unchecked = sa.and_(counted(), Syllabus.ai_status == AiStatus.not_checked)
    results = {
        school_id: (findings, unreadable, remaining, critical)
        for school_id, findings, unreadable, remaining, critical in (
            await session.execute(
                sa.select(
                    Program.school_id,
                    sa.func.count(Syllabus.id).filter(checked_status, Syllabus.issues > 0),
                    sa.func.count(Syllabus.id).filter(counted(), Syllabus.ai_status == AiStatus.cannot_check),
                    sa.func.count(Syllabus.id).filter(unchecked),
                    sa.func.count(Syllabus.id).filter(checked_status, Syllabus.critical_issues > 0),
                )
                .join(Course, Course.program_id == Program.id)
                .join(Syllabus, sa.and_(Syllabus.course_id == Course.id, Syllabus.semester == semester))
                .group_by(Program.school_id)
            )
        ).all()
    }
    # Who answers for each School: its School administrators.
    responsible: dict[uuid.UUID, list[ResponsibleOut]] = {}
    for school_id, name, email in (
        await session.execute(
            sa.select(RoleAssignment.school_id, User.name, User.email)
            .join(User, User.id == RoleAssignment.user_id)
            .where(RoleAssignment.role == Role.school_admin, RoleAssignment.school_id.is_not(None))
            .where(User.is_active.is_(True))
            .order_by(User.name)
        )
    ).all():
        if school_id:
            responsible.setdefault(school_id, []).append(ResponsibleOut(name=name, email=email))
    running: dict[uuid.UUID, set[uuid.UUID]] = {}
    for school_id, session_id in (
        await session.execute(
            sa.select(Program.school_id, SessionItem.session_id)
            .distinct()
            .join(CheckSession, CheckSession.id == SessionItem.session_id)
            .join(Syllabus, Syllabus.id == SessionItem.syllabus_id)
            .join(Course, Course.id == Syllabus.course_id)
            .join(Program, Program.id == Course.program_id)
            .where(CheckSession.status == SessionStatus.running, CheckSession.semester == semester)
        )
    ).all():
        running.setdefault(school_id, set()).add(session_id)
    # A check running now, whichever scope started it, reported as the share of this School it covers.
    checking = {
        school_id: (total, done)
        for school_id, total, done in (
            await session.execute(
                sa.select(
                    Program.school_id,
                    sa.func.count(SessionItem.id),
                    sa.func.count(SessionItem.id).filter(
                        SessionItem.status.in_([SessionItemStatus.done, SessionItemStatus.failed])
                    ),
                )
                .join(CheckSession, CheckSession.id == SessionItem.session_id)
                .join(Syllabus, Syllabus.id == SessionItem.syllabus_id)
                .join(Course, Course.id == Syllabus.course_id)
                .join(Program, Program.id == Course.program_id)
                .where(CheckSession.status == SessionStatus.running, CheckSession.semester == semester)
                .group_by(Program.school_id)
            )
        ).all()
    }

    lists = {
        s.school_id: s
        for s in (await course_list.build(session, principal, semester, schools=list(schools))).schools
    }
    rows = []
    for school in schools:
        folders = []
        for f in by_school.get(school.id, []):
            found, checked, at_head, at_kok, approved, undecided = per_folder.get(f.id, zero)
            with_findings, cannot_check, processing, with_critical = ai_per_folder.get(f.id, (0, 0, 0, 0))
            folders.append(
                CollectionFolderOut(
                    folder_id=f.id,
                    path=f.path,
                    drive_folder_id=f.drive_folder_id,
                    drive_link=f"https://drive.google.com/drive/folders/{f.drive_folder_id}"
                    if f.drive_folder_id
                    else None,
                    status=f.status,
                    found=found,
                    waiting=undecided,
                    held=held.get(f.id, 0),
                    checked=checked,
                    at_head=at_head,
                    at_kok=at_kok,
                    approved=approved,
                    declared_at=f.declared_at,
                    declared_by=f.declared_by.name if f.declared_by else None,
                    last_synced_at=synced.get(f.id),
                    read_at=f.read_at,
                    read_error=f.read_error,
                    with_findings=with_findings,
                    with_critical=with_critical,
                    cannot_check=cannot_check,
                    processing=processing,
                    last_checked_at=last_check.get(f.id, (None, 0))[0],
                    last_checked_count=last_check.get(f.id, (None, 0))[1],
                    check_count=check_count.get(f.id, 0),
                )
            )
        found, checked, at_head, at_kok, approved, undecided = per_school.get(school.id, zero)
        checking_total, checking_done = checking.get(school.id, (0, 0))
        rows.append(
            CollectionSchoolOut(
                school_id=school.id,
                school_name=school.name,
                folders=folders,
                found=found,
                waiting=undecided,
                checked=checked,
                at_head=at_head,
                at_kok=at_kok,
                approved=approved,
                checking_total=checking_total,
                checking_done=checking_done,
                with_findings=results.get(school.id, (0, 0, 0, 0))[0],
                with_critical=results.get(school.id, (0, 0, 0, 0))[3],
                cannot_check=results.get(school.id, (0, 0, 0, 0))[1],
                remaining=results.get(school.id, (0, 0, 0, 0))[2],
                responsible=responsible.get(school.id, []),
                checking_session_ids=sorted(running.get(school.id, set())),
                **_list_counts(lists.get(school.id)),
            )
        )
    return rows


def _list_counts(school) -> dict:
    if school is None:
        return {}
    return {
        "expected": school.expected,
        "missing": school.missing,
        "not_in_list": len(school.not_in_list),
        "list_loaded": school.loaded,
        "list_programs": len(school.programs),
        "list_programs_loaded": school.programs_loaded,
    }
