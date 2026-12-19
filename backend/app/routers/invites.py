"""The invitee's side of invites, mounted at /api/invites (outside /api/team and /api/accounting, so no feature
gate: there is no firm context until the invite is accepted).

* ``GET /{token}`` is public (the invite page before signing in): firm, inviter, role, the masked address and
  whether the invite can still be used. One 404 for anything that isn't a stored token. Per-IP limited.
* ``POST /{token}/accept``, ``GET /mine`` and ``POST /mine/{id}/accept`` need a signed-in account and answer a
  token for the joined space.
"""

import uuid
from datetime import datetime, timezone

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth.security import RateLimiter
from app.config import settings
from app.dependencies import get_current_user, get_db
from app.edge import client_ip
from app.models.user import User
from app.routers.spaces import _token_response
from app.schemas.auth import TokenResponse
from app.services import invites

router = APIRouter()

invite_ip_limiter = RateLimiter(max_attempts=30, window_seconds=600)
_NO_STORE = {"Cache-Control": "no-store", "Referrer-Policy": "no-referrer"}


def _now() -> datetime:
    return datetime.now(timezone.utc)


# Declared before /{token} so "mine" is never read as a token.
@router.get("/mine")
async def my_invites(user: User = Depends(get_current_user), db: AsyncSession = Depends(get_db)) -> list[dict]:
    return await invites.mine(db, user, _now())


@router.get("/paused")
async def paused(user: User = Depends(get_current_user), db: AsyncSession = Depends(get_db)) -> dict:
    """Firms where this person's access is turned off: `{"paused_in": [firm names]}`."""
    return {"paused_in": await invites.paused_in(db, user)}


@router.post("/mine/{invite_id}/accept", response_model=TokenResponse)
async def accept_mine(invite_id: uuid.UUID, user: User = Depends(get_current_user),
                      db: AsyncSession = Depends(get_db)):
    membership = await invites.accept_mine(db, invite_id, user, _now())
    await db.commit()
    return await _token_response(db, user, membership.firm_id)


@router.get("/{token}")
async def get_invite(token: str, request: Request, response: Response, db: AsyncSession = Depends(get_db)) -> dict:
    response.headers.update(_NO_STORE)
    ip = client_ip(request.headers, request.client.host if request.client else None, settings.origin_secret)
    if not invite_ip_limiter.check_and_record(ip):
        raise HTTPException(429, "Too many requests. Please try again in a few minutes.",
                            headers={"Retry-After": "600", **_NO_STORE})
    return await invites.lookup(db, token, _now())


@router.post("/{token}/accept", response_model=TokenResponse)
async def accept_invite(token: str, user: User = Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    membership = await invites.accept(db, token, user, _now())
    await db.commit()
    return await _token_response(db, user, membership.firm_id)
