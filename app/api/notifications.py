import uuid
from datetime import UTC, datetime

import sqlalchemy as sa
from fastapi import APIRouter, HTTPException, Query, status

from app.deps import CurrentUser, DbSession
from app.enums import SessionScope
from app.models import Notification, Syllabus
from app.schemas.work import NotificationOut
from app.services import sessions

router = APIRouter(tags=["notifications"])


@router.get("/notifications", response_model=list[NotificationOut])
async def list_notifications(
    principal: CurrentUser, session: DbSession, unread: bool = False, limit: int = Query(30, ge=1, le=100)
):
    query = sa.select(Notification).where(Notification.user_id == principal.id)
    if unread:
        query = query.where(Notification.read_at.is_(None))
    rows = list(await session.scalars(query.order_by(Notification.created_at.desc()).limit(limit)))
    return await _with_targets(session, principal, rows)


def _ref(notification: Notification, key: str) -> uuid.UUID | None:
    value = notification.payload.get(key)
    return uuid.UUID(value) if value else None


async def _with_targets(
    session: DbSession, principal: CurrentUser, rows: list[Notification]
) -> list[NotificationOut]:
    """Say which notifications still lead somewhere: a syllabus or an AI check can be deleted after its notice.

    Whoever administers a School is told of a check of the whole university but may not open it, so that notice
    leads to its semester, where the School's own results are."""
    syllabus_ids = {ref for n in rows if (ref := _ref(n, "syllabus_id"))}
    syllabi = (
        set(await session.scalars(sa.select(Syllabus.id).where(Syllabus.id.in_(syllabus_ids))))
        if syllabus_ids
        else set()
    )
    checks = await sessions.readable(
        session, principal, {ref for n in rows if (ref := _ref(n, "session_id"))}
    )
    out = []
    for n in rows:
        item = NotificationOut.model_validate(n)
        syllabus_id, session_id = _ref(n, "syllabus_id"), _ref(n, "session_id")
        if syllabus_id:
            item.available = syllabus_id in syllabi
        elif session_id:
            check, may_open = checks.get(session_id, (None, False))
            if check is not None and not may_open and check.scope_type == SessionScope.university:
                item.payload = {"semester": check.semester}
            else:
                item.available = may_open
        out.append(item)
    return out


@router.post("/notifications/{notification_id}/read", status_code=status.HTTP_204_NO_CONTENT)
async def mark_read(notification_id: uuid.UUID, principal: CurrentUser, session: DbSession) -> None:
    notification = await session.get(Notification, notification_id)
    if notification is None or notification.user_id != principal.id:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Notification not found")
    notification.read_at = notification.read_at or datetime.now(UTC)
    await session.commit()
