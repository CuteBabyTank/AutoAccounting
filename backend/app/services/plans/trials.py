"""Free trials: who may start one, and the trial subscription row.

A trial needs a verified email, one per normalized address (`compute.normalize_email`, kept in `trial_claims`), no
disposable domain (`app/data/disposable_domains.txt`, a domain also covers its subdomains) and at most 3 per client
network a day (`ip_hash` = SHA-256 of the IP + JWT_SECRET, never the IP itself). `trial_claims` is a platform table
(no RLS); `aa_subscriptions` is firm data, so the trial row is written while bound to the new firm. Logs carry ids
only, never addresses.
"""

from __future__ import annotations

import hashlib
import uuid
from datetime import datetime, timedelta
from functools import lru_cache
from pathlib import Path

from sqlalchemy import func, select, text

from app.config import settings
from app.dependencies import _SESSION_FIRM_KEY, _SESSION_USER_KEY, bind_session_user
from app.models.accounting import AASubscription
from app.models.plans import TrialClaim
from app.services.accounting import audit
from app.services.plans.compute import TRIAL_DAYS, normalize_email

DISPOSABLE_FILE = Path(__file__).resolve().parents[2] / "data" / "disposable_domains.txt"
IP_TRIALS_PER_DAY = 3
SUB_FIELDS = ("plan_key", "status", "trial_ends_at", "cycle_anchor", "seats")
MESSAGES = {
    "unverified": "Verify your email first.",
    "already_owner": "You already have your own space.",
    "trial_used": "You've already had a free trial.",
    "disposable": "Use a work or personal email to start a trial",
    "ip_limit": "Too many trials from this network today. Try again tomorrow.",
}


@lru_cache(maxsize=1)
def disposable_domains() -> frozenset[str]:
    lines = DISPOSABLE_FILE.read_text(encoding="utf-8").splitlines()
    return frozenset(s.strip().lower() for s in lines if s.strip() and not s.strip().startswith("#"))


def is_disposable(email: str) -> bool:
    """The address's domain, or any parent domain of it, is on the list (a bare TLD never is)."""
    domain = email.rsplit("@", 1)[-1].strip().lower().rstrip(".")
    parts = domain.split(".")
    listed = disposable_domains()
    return any(".".join(parts[i:]) in listed for i in range(len(parts) - 1))


def ip_hash(ip: str) -> str:
    return hashlib.sha256(((ip or "") + settings.jwt_secret).encode()).hexdigest()


async def _claimed(db, normalized: str) -> bool:
    found = await db.execute(select(TrialClaim.id).where(TrialClaim.normalized_email == normalized).limit(1))
    return found.scalar_one_or_none() is not None


async def _claims_from_ip(db, digest: str, since: datetime) -> int:
    found = await db.execute(select(func.count()).select_from(TrialClaim).where(
        TrialClaim.ip_hash == digest, TrialClaim.created_at > since))
    return int(found.scalar_one() or 0)


async def can_start(email: str, ip: str, db, now: datetime) -> str | None:
    """The refusal code for this address and network (`trial_used`, `disposable`, `ip_limit`), or None. The
    account checks (`unverified`, `already_owner`) are the route's."""
    if await _claimed(db, normalize_email(email)):
        return "trial_used"
    if is_disposable(email):
        return "disposable"
    if await _claims_from_ip(db, ip_hash(ip), now - timedelta(days=1)) >= IP_TRIALS_PER_DAY:
        return "ip_limit"
    return None


def claim(user_id: uuid.UUID, email: str, ip: str, now: datetime) -> TrialClaim:
    return TrialClaim(id=uuid.uuid4(), normalized_email=normalize_email(email), user_id=user_id, ip_hash=ip_hash(ip),
                      created_at=now)


async def _subscription(db, firm_id: uuid.UUID) -> AASubscription | None:
    return (await db.execute(select(AASubscription).where(AASubscription.enterprise_id == firm_id))
            ).scalar_one_or_none()


async def add_trial(db, firm_id: uuid.UUID, actor, now: datetime, label: str = "") -> AASubscription | None:
    """A 30-day trial subscription for the firm, audited; None (nothing written) when it already has one. The
    session must be bound to the firm; the caller flushes and commits."""
    if await _subscription(db, firm_id) is not None:
        return None
    row = AASubscription(id=uuid.uuid4(), enterprise_id=firm_id, plan_key="trial", status="trial",
                         trial_ends_at=now + timedelta(days=TRIAL_DAYS), cycle_anchor=now, seats={"pro": 1},
                         polar_subscription_ids={}, cancel_at_period_end=False, created_at=now, updated_at=now)
    db.add(row)
    audit.record(db, ent=firm_id, company_id=None, user=actor, entity="subscription", entity_id=row.id,
                 action="create", before=None, after=audit.snapshot(row, SUB_FIELDS), label=label or "Trial")
    return row


async def grant_trial(db, firm_id: uuid.UUID, actor, now: datetime) -> None:
    """`add_trial` from another space (the platform admin's "Make firm"): bind to the firm for the insert and its
    audit row, then put the caller's binding back."""
    await db.flush()  # nothing pending may be written under the firm's binding
    info = db.sync_session.info
    previous = (info.get(_SESSION_USER_KEY), info.get(_SESSION_FIRM_KEY))
    await bind_session_user(db, str(firm_id), str(firm_id))
    try:
        await add_trial(db, firm_id, actor, now)
        await db.flush()
    finally:
        await _restore(db, previous)


async def _restore(db, previous: tuple[str | None, str | None]) -> None:
    """Put back the binding read from `sync_session.info`; with none before, clear it (an unbound session: RLS
    reads the empty settings as NULL and admits nothing)."""
    if previous[0] is not None:
        await bind_session_user(db, previous[0], previous[1])
        return
    info = db.sync_session.info
    info.pop(_SESSION_USER_KEY, None)
    info.pop(_SESSION_FIRM_KEY, None)
    await db.execute(text("SELECT set_config('app.current_user_id', '', true), "
                          "set_config('app.current_firm_id', '', true)"))
