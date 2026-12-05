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

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.database import async_session
from app.models.accounting import AABillingSchedule, AACompany
from app.models.user import User, UserRole
from app.services.accounting.billing import statements
from app.services.accounting.compute import billing_schedule as sched
from app.services.accounting.mail import compose, outbox

logger = logging.getLogger(__name__)

CATCH_UP_DAYS = 7
LAZY_MIN_SECONDS = 600
LAZY_SCHEDULES = 5
_ERROR_MAX = 300

_lazy_last: dict[uuid.UUID, float] = {}
_lazy_running: set[uuid.UUID] = set()


def plan_runs(rule: sched.Rule, created_count: int, today: date, auto_send: bool) -> list[tuple[int, date, bool]]:
    """(index, issue_date, send_now) for each occurrence due by ``today``."""
    return [(i, d, auto_send and (today - d).days <= CATCH_UP_DAYS) for i, d in sched.due(rule, created_count, today)]


def _rule(s: AABillingSchedule) -> sched.Rule:
    return sched.Rule(s.frequency, s.anchor_date, s.end_kind, s.end_date, s.end_count)


def _blocked(s: AABillingSchedule, company: AACompany | None) -> str | None:
    if company is None or company.archived_at is not None:
        return "Client archived"
    if compose.valid_address(company.email or "") is None:
        return "No client email"
    return None


def _advance(s: AABillingSchedule, today: date) -> None:
    upcoming = sched.next_dates(_rule(s), s.created_count, today, 1)
    s.next_run_on = upcoming[0] if upcoming else None


async def _make(db: AsyncSession, ent: uuid.UUID, s: AABillingSchedule, company: AACompany, index: int,
                issue: date) -> statements.AABillingStatement | None:
    """The occurrence's draft, or None when it already exists (a competing run made it)."""
    try:
        async with db.begin_nested():
            return await statements.create(
                db, ent=ent, company=company, lines=s.lines or [], add_vat=s.add_vat, issue_date=issue,
                due_date=issue + timedelta(days=s.due_days), period_label=sched.period_label(s.frequency, issue),
                schedule_id=s.id)
    except IntegrityError:
        return None


async def _send(db: AsyncSession, stmt) -> bool:
    stmt_id = stmt.id   # read now: a rolled-back savepoint may expire the row
    try:
        async with db.begin_nested():
            await statements.send(db, stmt, user=None)
    except (ValueError, outbox.OutboxError) as exc:
        stmt.send_error = (getattr(exc, "message", None) or str(exc))[:_ERROR_MAX]
        return False
    except Exception as exc:   # one failing statement never stops the rest
        logger.warning("billing_tick_send_error statement=%s error=%s", stmt_id, type(exc).__name__)
        stmt.send_error = "The email didn't go out. Try again later."
        return False
    return stmt.status == "sent"


async def run_firm(db: AsyncSession, ent: uuid.UUID, *, limit: int | None = None) -> dict:
    """Make what the firm's due schedules owe. The session must already be bound to the firm. Commits as it goes."""
    today = statements.today()
    q = select(AABillingSchedule).where(
        AABillingSchedule.enterprise_id == ent, AABillingSchedule.active.is_(True),
        AABillingSchedule.next_run_on.is_not(None), AABillingSchedule.next_run_on <= today,
    ).order_by(AABillingSchedule.next_run_on).with_for_update(skip_locked=True).execution_options(
        populate_existing=True)
    if limit:
        q = q.limit(limit)
    due = (await db.execute(q)).scalars().all()
    out = {"created": 0, "sent": 0, "held": 0, "failed": 0}
    for s in due:
        company = (await db.execute(select(AACompany).where(
            AACompany.id == s.company_id, AACompany.enterprise_id == ent))).scalar_one_or_none()
        reason = _blocked(s, company)
        if reason is not None:
            s.last_error = reason
            await db.commit()
            continue
        for index, issue, send_now in plan_runs(_rule(s), s.created_count, today, s.auto_send):
            stmt = await _make(db, ent, s, company, index, issue)
            s.created_count = index + 1
            if stmt is not None:
                out["created"] += 1
                if send_now and await _send(db, stmt):
                    out["sent"] += 1
                elif send_now:
                    out["failed"] += 1
                else:
                    out["held"] += 1
            await db.commit()
        s.last_error = ""
        _advance(s, today)
        await db.commit()
    return out


async def firm_owner_ids() -> list[uuid.UUID]:
    """Active firm owners (the ``users`` table is outside accounting RLS)."""
    async with async_session() as db:
        return list((await db.execute(select(User.id).where(
            User.role == UserRole.ENTERPRISE, User.is_active.is_(True), User.platform_disabled_at.is_(None)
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
