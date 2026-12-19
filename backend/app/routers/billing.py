"""Plans and billing for the firm's own AutoAccounting subscription (mounted at /api/billing).

Outside /api/accounting, so no feature gate. `POST /trial` starts a free 30-day trial in a new own space; it opens
together with "Start your own space" behind `SELF_SERVE_SPACES` (404 while that is off).
"""

import logging
from datetime import datetime, timezone

from fastapi import APIRouter, Depends, HTTPException, Request
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.dependencies import get_current_user, get_db
from app.edge import client_ip
from app.models.user import User, UserRole
from app.routers.spaces import open_own_space
from app.schemas.auth import TokenResponse
from app.services import memberships
from app.services.plans import trials

logger = logging.getLogger("auth.audit")
router = APIRouter()


def _refuse(code: str) -> HTTPException:
    return HTTPException(409, {"code": code, "message": trials.MESSAGES[code]})


@router.post("/trial", status_code=201, response_model=TokenResponse)
async def start_trial(request: Request, user: User = Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    if not settings.self_serve_spaces:
        raise HTTPException(404, "Not found")
    if user.email_verified_at is None:
        raise _refuse("unverified")
    # The future firm owner's row first (as every plan write), so one person's double click runs one at a time.
    await db.execute(select(User.id).where(User.id == user.id).with_for_update())
    if user.role == UserRole.ADMIN or await memberships.membership_or_none(db, user.id, user.id, lock=True):
        raise _refuse("already_owner")
    now = datetime.now(timezone.utc)
    ip = client_ip(request.headers, request.client.host if request.client else None, settings.origin_secret)
    code = await trials.can_start(user.email, ip, db, now)
    if code:
        logger.info("trial.refused user=%s reason=%s", user.id, code)
        raise _refuse(code)
    db.add(trials.claim(user.id, user.email, ip, now))
    try:
        await db.flush()  # the unique address: a second account racing for the same address loses here
    except IntegrityError:
        await db.rollback()
        raise _refuse("trial_used")

    async def subscription() -> None:
        # Checked bound to the new space (RLS shows the firm's rows only there). A former owner's firm keeps its
        # subscription row: no trial for it, and nothing is written (claim and space roll back).
        if await trials.add_trial(db, user.id, user, now, label=user.email) is None:
            raise _refuse("already_owner")

    try:
        response = await open_own_space(db, user, also=subscription)
    except HTTPException:
        await db.rollback()
        logger.info("trial.refused user=%s reason=has_subscription", user.id)
        raise
    logger.info("trial.started user=%s", user.id)
    return response
