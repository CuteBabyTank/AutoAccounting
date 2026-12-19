"""Spaces: list the firms a sign-in belongs to, switch between them, leave one, start your own.

Mounted under /api/auth. A space is a firm (its id is the owner's user id); `memberships` has no RLS, so each
query here filters by user or firm itself.
"""

import logging
import uuid
from collections.abc import Awaitable, Callable
from datetime import datetime, timezone

from fastapi import APIRouter, Depends, HTTPException, Response
from pydantic import BaseModel
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth.jwt import create_access_token
from app.auth.security import RateLimiter
from app.config import settings
from app.dependencies import SPACE_GONE, apply_space, bind_session_user, get_current_user, get_current_user_any_space, get_db
from app.models.membership import Membership
from app.models.user import User, UserRole
from app.schemas.auth import TokenResponse, UserResponse
from app.services import memberships
from app.services.accounting import audit
from app.services.auth_service import user_to_response

logger = logging.getLogger("auth.audit")
router = APIRouter()

_MEMBERSHIP_FIELDS = ("firm_id", "user_id", "role", "is_active")
switch_limiter = RateLimiter(max_attempts=60, window_seconds=600)


class SwitchRequest(BaseModel):
    firm_id: uuid.UUID


def _gone() -> HTTPException:
    return HTTPException(status_code=403, detail=dict(SPACE_GONE))


async def _token_response(db: AsyncSession, user: User, firm_id: uuid.UUID) -> TokenResponse:
    """A fresh token for `firm_id`, with the user shown as they act there."""
    await apply_space(db, user, str(firm_id))  # 403 space_gone unless a live, active membership
    token = create_access_token(str(user.id), ws=str(firm_id), password_changed_at=user.password_changed_at)
    await db.refresh(user, ["avatar"])
    return TokenResponse(token=token, user=UserResponse(**user_to_response(user)))


@router.get("/spaces")
async def list_spaces(user: User = Depends(get_current_user_any_space), db: AsyncSession = Depends(get_db)):
    live = [m for m in await memberships.live_memberships(db, user.id) if m.is_active]
    if not live:
        return []
    firm_ids = [m.firm_id for m in live]
    owners = {u.id: u for u in (await db.execute(select(User).where(User.id.in_(firm_ids)))).scalars().all()}
    counts = dict((await db.execute(
        select(Membership.firm_id, func.count()).where(
            Membership.firm_id.in_(firm_ids), Membership.removed_at.is_(None), Membership.is_active.is_(True))
        .group_by(Membership.firm_id))).all())
    live = [m for m in live if m.firm_id in owners and memberships.owner_available(owners[m.firm_id])]
    current = getattr(user, "space_id", None)
    live.sort(key=lambda m: (m.firm_id != user.id, m.created_at))
    return [
        {"firm_id": str(m.firm_id), "name": memberships.firm_name(owners[m.firm_id]) if m.firm_id in owners else "",
         "kind": memberships.space_kind(user.id, m), "role": m.role.value, "current": m.firm_id == current,
         "members": int(counts.get(m.firm_id, 0))}
        for m in live
    ]


@router.post("/switch", response_model=TokenResponse)
async def switch_space(body: SwitchRequest, user: User = Depends(get_current_user_any_space),
                       db: AsyncSession = Depends(get_db)):
    if switch_limiter.is_rate_limited(str(user.id)):
        raise HTTPException(429, "Too many switches. Please wait a few minutes.", headers={"Retry-After": "300"})
    switch_limiter.check_and_record(str(user.id))
    response = await _token_response(db, user, body.firm_id)
    logger.info("space.switch user=%s firm=%s", user.id, body.firm_id)
    return response


@router.delete("/spaces/{firm_id}", status_code=204)
async def leave_space(firm_id: uuid.UUID, user: User = Depends(get_current_user),
                      db: AsyncSession = Depends(get_db)):
    if firm_id == user.id:
        raise HTTPException(400, "You can't leave your own space.")
    row = await memberships.membership_or_none(db, firm_id, user.id, lock=True)
    if row is None or not row.is_active:  # an inactive row can't write the audit event (RLS), so it isn't leavable
        raise _gone()
    before = audit.snapshot(row, _MEMBERSHIP_FIELDS)
    # The audit row belongs to the space being left: write it while still a member there, then restore the bind.
    prev_firm = getattr(user, "space_id", None)
    await db.flush()  # nothing pending may be written under the space being left
    await bind_session_user(db, str(user.id), str(firm_id))
    audit.record(db, ent=firm_id, company_id=None, user=user, entity="team_member", entity_id=user.id,
                 action="delete", before=before, after=None, reason="left", label=user.email)
    await db.flush()
    await memberships.remove_member(db, row, datetime.now(timezone.utc))
    await bind_session_user(db, str(user.id), str(prev_firm) if prev_firm else None)
    await memberships.sync_user_row(db, user)
    await db.commit()
    logger.info("space.leave user=%s firm=%s", user.id, firm_id)
    return Response(status_code=204)


@router.post("/spaces/own", status_code=201, response_model=TokenResponse)
async def start_own_space(user: User = Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    if not settings.self_serve_spaces:
        raise HTTPException(404, "Not found")
    if user.role == UserRole.ADMIN:
        raise HTTPException(400, "Platform admins don't start spaces.")
    if user.email_verified_at is None:
        raise HTTPException(403, "Confirm your email first.")
    if await memberships.membership_or_none(db, user.id, user.id, lock=True) is not None:
        raise HTTPException(409, "You already have your own space.")
    return await open_own_space(db, user)


async def open_own_space(db: AsyncSession, user: User,
                         also: Callable[[], Awaitable[None]] | None = None) -> TokenResponse:
    """Create the person's own space, audit it, commit, and return a token for it. `also` writes more rows into
    the new space (e.g. its trial subscription) while the session is bound to it."""
    row = await memberships.create_own_space(db, user)
    # Written while bound to the new firm (the audit table only takes rows for the bound space).
    prev_firm = getattr(user, "space_id", None)
    await db.flush()  # nothing pending may be written under the new space's binding
    await bind_session_user(db, str(user.id), str(user.id))
    audit.record(db, ent=user.id, company_id=None, user=user, entity="team_member", entity_id=user.id,
                 action="create", before=None, after=audit.snapshot(row, _MEMBERSHIP_FIELDS), label=user.email)
    if also is not None:
        await also()
    await db.flush()
    await bind_session_user(db, str(user.id), str(prev_firm) if prev_firm else None)
    await db.commit()
    logger.info("space.own_created user=%s", user.id)
    return await _token_response(db, user, user.id)
