"""The schedule runner: makes (and auto-sends) the billing statements that recurring schedules owe.

Run daily by the Cloudflare cron (``POST /api/internal/billing-tick`` -> ``run_all``) and, cheaply, for one firm when
a manager opens the billing lists (``lazy``). Each due schedule is handled under its own row lock
(``FOR UPDATE SKIP LOCKED``), one statement per due occurrence; ``UNIQUE (schedule_id, issue_date)`` makes a repeat
harmless. An occurrence more than ``CATCH_UP_DAYS`` old stays a draft even on auto-send, so no client gets a burst of
old statements unasked.
"""

import logging
import time
import uuid
from datetime import date, timedelta

from sqlalchemy import select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.database import async_session
from app.models.accounting import AABillingSchedule, AABillingStatement, AACompany
from app.models.membership import Membership
from app.models.user import User, UserRole
from app.services import features
from app.services.accounting.billing import statements
from app.services.accounting.compute import billing_schedule as sched
from app.services.accounting.mail import compose, handles, outbox

logger = logging.getLogger(__name__)

CATCH_UP_DAYS = 7
LAZY_MIN_SECONDS = 600
LAZY_SCHEDULES = 5
MAX_SCHEDULES = 200
_ERROR_MAX = 300

_lazy_last: dict[uuid.UUID, float] = {}
_lazy_running: set[uuid.UUID] = set()


def plan_runs(rule: sched.Rule, created_count: int, today: date, auto_send: bool) -> list[tuple[int, date, bool]]:
    """(index, issue_date, send_now) for each occurrence due by ``today``."""
    return [(i, d, auto_send and (today - d).days <= CATCH_UP_DAYS) for i, d in sched.due(rule, created_count, today)]


def _rule(s: AABillingSchedule) -> sched.Rule:
    return sched.Rule(s.frequency, s.anchor_date, s.end_kind, s.end_date, s.end_count, s.occurrence_offset or 0)


def _blocked(s: AABillingSchedule, company: AACompany | None) -> str | None:
    if company is None or company.archived_at is not None:
        return "Client archived"
    if compose.valid_address(company.email or "") is None:
        return "No client email"
    return None


def _advance(s: AABillingSchedule, today: date) -> None:
    upcoming = sched.next_dates(_rule(s), s.created_count, today, 1)
    s.next_run_on = upcoming[0] if upcoming else None


_DUPLICATE = "uq_aa_billing_statement_schedule_date"


def _is_duplicate(exc: IntegrityError) -> bool:
    """True only for the (schedule_id, issue_date) unique: any other violation (a number collision) is a real error."""
    diag = getattr(exc.orig, "diag", None)
    return _DUPLICATE in (getattr(diag, "constraint_name", None) or "") or _DUPLICATE in str(exc.orig)


async def _make(db: AsyncSession, ent: uuid.UUID, s: AABillingSchedule, company: AACompany,
                issue: date) -> AABillingStatement | None:
    """The occurrence's draft, or None when it already exists (a competing run made it)."""
    try:
        async with db.begin_nested():
            return await statements.create(
                db, ent=ent, company=company, lines=s.lines or [], add_vat=s.add_vat, issue_date=issue,
                due_date=issue + timedelta(days=s.due_days), period_label=sched.period_label(s.frequency, issue),
                schedule_id=s.id)
    except IntegrityError as exc:
        if not _is_duplicate(exc):
            raise
        return None


async def _lock_statement(db: AsyncSession, ent: uuid.UUID, statement_id: uuid.UUID) -> AABillingStatement | None:
    return await statements.lock(db, ent, statement_id)


async def _send(db: AsyncSession, ent: uuid.UUID, statement_id: uuid.UUID) -> bool:
    """Send one committed draft: queue it under its row lock and commit (it is then "sending"), call the provider
    with no lock held, then record the answer under the lock again. True when it went out.

    ``send_error`` is written only when the provider refused, or the send was refused before anything was stored.
    A failure after the queue commit leaves the statement "sending", which no automatic run sends again.
    """
    try:
        await handles.ensure_handle(db, ent)   # the firm lock (if the address is new) before any statement lock
        await db.commit()
        stmt = await _lock_statement(db, ent, statement_id)
        if stmt is None or stmt.status != "draft" or stmt.sending_at is not None:
            await db.rollback()
            return False
        try:
            out = await statements.begin_send(db, stmt, user=None)
        except (ValueError, outbox.OutboxError) as exc:
            stmt.send_error = (getattr(exc, "message", None) or str(exc))[:_ERROR_MAX]
            await db.commit()
            return False
        await db.commit()
    except Exception as exc:   # nothing reached the provider; one failing statement never stops the rest
        logger.warning("billing_tick_send_error statement=%s error=%s", statement_id, type(exc).__name__)
        await db.rollback()
        return False
    error = await outbox.deliver(out)
    try:
        statements.finish_send(db, await _lock_statement(db, ent, statement_id), out, error, user=None)
        await db.commit()
    except Exception as exc:   # the provider has answered; leave it "sending" rather than claim it failed
        logger.warning("billing_tick_record_error statement=%s error=%s", statement_id, type(exc).__name__)
        await db.rollback()
        return False
    return error is None


async def _note_error(db: AsyncSession, ent: uuid.UUID, schedule_id: uuid.UUID, exc: Exception) -> None:
    text = str(exc)[:_ERROR_MAX] if isinstance(exc, ValueError) and str(exc) else "Couldn't make this statement."
    try:
        await db.execute(update(AABillingSchedule).where(
            AABillingSchedule.id == schedule_id, AABillingSchedule.enterprise_id == ent).values(last_error=text))
        await db.commit()
    except Exception:
        await db.rollback()


async def _one_schedule(db: AsyncSession, ent: uuid.UUID, s: AABillingSchedule, today: date,
                        out: dict) -> list[tuple[uuid.UUID, bool]]:
    """One locked schedule: its drafts, created_count and next_run_on. Returns (statement id, send now) to send
    after the commit."""
    company = (await db.execute(select(AACompany).where(
        AACompany.id == s.company_id, AACompany.enterprise_id == ent))).scalar_one_or_none()
    reason = _blocked(s, company)
    if reason is not None:
        s.last_error = reason
        return []
    to_send: list[tuple[uuid.UUID, bool]] = []
    for index, issue, send_now in plan_runs(_rule(s), s.created_count, today, s.auto_send):
        stmt = await _make(db, ent, s, company, issue)
        s.created_count = index + 1
        if stmt is not None:
            out["created"] += 1
            to_send.append((stmt.id, send_now))
    s.last_error = ""
    _advance(s, today)
    return to_send


async def run_firm(db: AsyncSession, ent: uuid.UUID, *, limit: int | None = None) -> dict:
    """Make what the firm's due schedules owe. The session must already be bound to the firm.

    One schedule per transaction (locked with SKIP LOCKED, re-read fresh), committed before any email goes out.
    """
    out = {"created": 0, "sent": 0, "held": 0, "failed": 0}
    owner = await db.get(User, ent)
    if owner is None:
        return out
    on = await features.firm_switches(db, owner.id)
    if not on.get("billing", False):
        return out
    can_send = on.get("mail", False)
    today = statements.today()
    seen: list[uuid.UUID] = []
    for _ in range(min(limit or MAX_SCHEDULES, MAX_SCHEDULES)):
        q = select(AABillingSchedule).where(
            AABillingSchedule.enterprise_id == ent, AABillingSchedule.active.is_(True),
            AABillingSchedule.next_run_on.is_not(None), AABillingSchedule.next_run_on <= today,
        ).order_by(AABillingSchedule.next_run_on).limit(1).with_for_update(skip_locked=True).execution_options(
            populate_existing=True)
        if seen:
            q = q.where(AABillingSchedule.id.not_in(seen))
        s = (await db.execute(q)).scalars().first()
        if s is None:
            await db.rollback()
            break
        sid = s.id
        seen.append(sid)
        try:
            to_send = await _one_schedule(db, ent, s, today, out)
            await db.commit()
        except Exception as exc:
            logger.warning("billing_tick_schedule_error schedule=%s error=%s", sid, type(exc).__name__)
            await db.rollback()
            await _note_error(db, ent, sid, exc)
            continue
        for statement_id, send_now in to_send:
            if send_now and can_send:
                if await _send(db, ent, statement_id):
                    out["sent"] += 1
                else:
                    out["failed"] += 1
            else:
                out["held"] += 1
    return out


async def firm_owner_ids() -> list[uuid.UUID]:
    """Active firm owners, admins aside (``users`` / ``memberships`` are outside accounting RLS). Ownership is the
    own-space membership: the users row only mirrors a person's default space."""
    own = select(Membership.user_id).where(Membership.firm_id == Membership.user_id, Membership.removed_at.is_(None))
    async with async_session() as db:
        return list((await db.execute(select(User.id).where(
            User.id.in_(own), User.role != UserRole.ADMIN, User.is_active.is_(True),
            User.platform_disabled_at.is_(None),
        ))).scalars().all())


async def run_all() -> dict:
    """Every firm in turn (own session each, bound to the firm); one firm failing doesn't stop the others."""
    from app.services.accounting.pipeline import _bind_job_firm
    total = {"created": 0, "sent": 0, "held": 0, "failed": 0}
    for firm_id in await firm_owner_ids():
        try:
            async with async_session() as db:
                await _bind_job_firm(db, firm_id)
                got = await run_firm(db, firm_id)
        except Exception as exc:
            logger.warning("billing_tick_firm_error firm=%s error=%s", firm_id, type(exc).__name__)
            continue
        if got["created"] or got["failed"]:
            logger.info("billing_tick firm=%s created=%d sent=%d held=%d", firm_id, got["created"], got["sent"],
                        got["held"])
        for k, v in got.items():
            total[k] += v
    return total


async def lazy(db: AsyncSession, ent: uuid.UUID) -> None:
    """Run the firm's due schedules from a page read: once per 10 minutes per instance, never twice at once, a few
    schedules at most, and never an error for the reader."""
    now = time.monotonic()
    if ent in _lazy_running or now - _lazy_last.get(ent, -LAZY_MIN_SECONDS) < LAZY_MIN_SECONDS:
        return
    _lazy_running.add(ent)
    _lazy_last[ent] = now
    try:
        got = await run_firm(db, ent, limit=LAZY_SCHEDULES)
        if got["created"]:
            logger.info("billing_tick firm=%s created=%d sent=%d held=%d", ent, got["created"], got["sent"],
                        got["held"])
    except Exception as exc:
        logger.warning("billing_tick_lazy_error firm=%s error=%s", ent, type(exc).__name__)
        await db.rollback()
    finally:
        _lazy_running.discard(ent)
