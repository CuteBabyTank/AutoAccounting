"""Client email replies, posted by the Cloudflare Worker (``Authorization: Inbound <secret>``, body = raw MIME).

Not user-authenticated and outside ``/api/accounting`` (no feature gate): the secret proves the Worker sent it.
Every email it decides about, drops included, answers 200 so Email Routing doesn't retry; only real failures are
5xx, which make the sending server try again later.
"""

import asyncio
import hmac

from fastapi import APIRouter, HTTPException, Request, status

from app.config import settings
from app.services.accounting.mail import ingest as mail_ingest
from app.services.accounting.mail.parse import parse

router = APIRouter()
internal_router = APIRouter()


def secret_ok(authorization: str) -> bool:
    """``Inbound <secret>`` with the configured secret (constant time). Never true while the secret is unset."""
    secret = settings.inbound_secret
    scheme, _, sent = (authorization or "").partition(" ")
    if not secret or scheme != "Inbound" or not sent:
        return False
    return hmac.compare_digest(sent.encode(), secret.encode())


@router.post("/email")
async def inbound_email(request: Request):
    if not settings.inbound_secret:
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, "Inbound email is not set up")
    if not secret_ok(request.headers.get("authorization", "")):
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Unauthorized")
    if settings.environment == "production" and not settings.accounting_dir:
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, "AutoAccounting storage is not configured yet")
    raw = await request.body()
    parsed = await asyncio.to_thread(parse, raw)
    decided = await mail_ingest.receive(raw, parsed, request.headers.get("x-aa-envelope-to", ""))
    return {"ok": True, "outcome": decided.outcome}


@internal_router.post("/billing-tick")
async def billing_tick(request: Request):
    """The daily cron (Cloudflare Worker, same secret): make what every firm's billing schedules owe."""
    if not settings.inbound_secret:
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, "Scheduled jobs are not set up")
    if not secret_ok(request.headers.get("authorization", "")):
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Unauthorized")
    from app.services.accounting.billing import tick
    return await tick.run_all()
