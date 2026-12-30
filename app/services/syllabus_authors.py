"""Link a Drive syllabus to the account of the professor who wrote it, from the lecturer row in the file.

A syllabus read from Drive has no course lead, so its author could not reach its review. The file names them
(app.ai.authors): usually with their narxoz.kz address, always with a name. The address is exact, so it decides
when there is one; a name is only a fallback, for a file that gives no narxoz.kz address.

The link is `Syllabus.professor_id` and, until access is built on it, only changes who is shown as the professor.
A syllabus uploaded through the app already names its uploader there and is never touched, and a link an
administrator chose (`author_match == "manual"`) is never replaced by a new match.
"""

import logging
import uuid
from collections import Counter
from collections.abc import Sequence
from dataclasses import dataclass, field

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

from app.ai.authors import Authors, find_authors, same_person
from app.config import get_settings
from app.db.pg import session_scope
from app.documents import ExtractedDocument
from app.enums import VersionSource
from app.models import Syllabus, SyllabusVersion, User

log = logging.getLogger(__name__)

EMAIL, NAME, AMBIGUOUS, UNMATCHED, MANUAL = "email", "name", "ambiguous", "unmatched", "manual"
DOMAIN = "narxoz.kz"


@dataclass(frozen=True)
class Person:
    id: uuid.UUID
    email: str
    name: str


@dataclass
class Decision:
    """`status` None: the file names nobody, so there is nothing to match. `user_id` is the account linked, if any;
    `candidates` the accounts it could be when `status` is ambiguous."""

    status: str | None
    user_id: uuid.UUID | None = None
    candidates: list[uuid.UUID] = field(default_factory=list)


def decide(
    found: Authors, people: Sequence[Person], current: uuid.UUID | None = None, domain: str = DOMAIN
) -> Decision:
    """Which account `found` names. Pure: no database. `current` is the account linked now; it is kept while
    it is still among the candidates, so an account provisioned later does not take the link away from it."""
    if not (found.names or found.emails):
        return Decision(None)
    wanted = set(found.emails)
    by_email = [p for p in people if p.email.lower() in wanted]
    if by_email:
        return _pick(EMAIL, by_email, current)
    if any(e.endswith("@" + domain) for e in found.emails):
        return Decision(UNMATCHED)  # the file says who it is; they have no account yet
    by_name = [p for p in people if any(same_person(n, p.name) for n in found.names)]
    if by_name:
        return _pick(NAME, by_name, current)
    return Decision(UNMATCHED)


def _pick(how: str, hits: list[Person], current: uuid.UUID | None) -> Decision:
    if len(hits) == 1:
        return Decision(how, hits[0].id)
    ids = [p.id for p in hits]
    return Decision(AMBIGUOUS, current if current in ids else None, ids)


async def _people(session: AsyncSession) -> list[Person]:
    rows = await session.execute(sa.select(User.id, User.email, User.name).where(User.is_active))
    return [Person(r.id, r.email, r.name) for r in rows]


async def _link(
    session: AsyncSession, syllabus: Syllabus, found: Authors, people: list[Person]
) -> str | None:
    """Record what the file names and who that is; the status, or None if the syllabus is not ours to link."""
    if syllabus.author_match == MANUAL or (syllabus.professor_id and syllabus.author_match is None):
        return None  # chosen by an administrator, or the uploader of a syllabus uploaded in the app
    domain = get_settings().google_allowed_domain or DOMAIN
    decision = decide(found, people, syllabus.professor_id, domain)
    # "folder": the teacher whose Drive folder holds the file (services/drive_catalog.py); only shown, never matched.
    folder = {k: v for k, v in (syllabus.authors or {}).items() if k == "folder"}
    syllabus.authors = {"names": found.names, "emails": found.emails, **folder}
    syllabus.author_match = decision.status
    syllabus.professor_id = decision.user_id
    return decision.status or "names nobody"


def _stored(syllabus: Syllabus) -> Authors:
    data = syllabus.authors or {}
    return Authors(label_found=True, names=list(data.get("names", [])), emails=list(data.get("emails", [])))


async def _waiting(session: AsyncSession) -> list[Syllabus]:
    """Drive syllabi whose lecturer is not linked to an account yet (none found, or several fit)."""
    rows = await session.scalars(sa.select(Syllabus).where(Syllabus.author_match.in_([UNMATCHED, AMBIGUOUS])))
    return list(rows)


async def waiting_for(session: AsyncSession, email: str) -> bool:
    """Does a Drive syllabus name this address as its lecturer and still wait for an account to link?"""
    email = email.strip().lower()
    return any(email in _stored(s).emails for s in await _waiting(session))


async def relink(session: AsyncSession, email: str) -> int:
    """A new account exists: link the waiting syllabi that name its address, or only a name that may be theirs.
    Returns how many got a professor."""
    email = email.strip().lower()
    people = await _people(session)
    linked = 0
    for syllabus in await _waiting(session):
        found = _stored(syllabus)
        if email in found.emails or not any(e.endswith("@" + DOMAIN) for e in found.emails):
            await _link(session, syllabus, found, people)
            linked += syllabus.professor_id is not None
    return linked


async def record(version: SyllabusVersion, raw_text: str) -> None:
    """Read the lecturers from a checked Drive version's text and link them. Never fails a check."""
    if version.source != VersionSource.drive:
        return
    try:
        async with session_scope() as session:
            syllabus = await session.get(Syllabus, version.syllabus_id)
            if syllabus is not None and syllabus.current_version == version.version:
                await _link(session, syllabus, find_authors(raw_text), await _people(session))
    except Exception:
        log.exception("could not link the lecturers of syllabus %s", version.syllabus_id)


async def link_all(dry_run: bool = False) -> Counter[str]:
    """Match every Drive syllabus from its stored text, without a new check; the count of each status."""
    counts: Counter[str] = Counter()
    async with session_scope() as session:
        people = await _people(session)
        rows = (
            await session.execute(
                sa.select(Syllabus, SyllabusVersion.id)
                .join(
                    SyllabusVersion,
                    sa.and_(
                        SyllabusVersion.syllabus_id == Syllabus.id,
                        SyllabusVersion.version == Syllabus.current_version,
                    ),
                )
                .where(SyllabusVersion.source == VersionSource.drive)
            )
        ).all()
        for syllabus, version_id in rows:
            doc = await ExtractedDocument.find_one(ExtractedDocument.version_id == version_id)
            if doc is None:
                counts["not read yet"] += 1
                continue
            status = await _link(session, syllabus, find_authors(doc.content.raw_text), people)
            counts[status or "kept (manual or uploaded)"] += 1
        if dry_run:
            await session.rollback()
    return counts
