"""Page allowance: which seat a page counts against, whether a drop can be admitted, and the per-seat charge.

Every firm reads pages against its plan: each seat has a monthly page limit, and pages beyond a seat's limit come out
of the firm's page-pack pool. The plan's seats (`compute.seat_capacity`, per level) go to the owner first, then to
live members (removed_at IS NULL) by `memberships.created_at`; anyone past the capacity has limit 0 (pool only). A file's seat is its uploader (an upload's
`uploaded_by`, an Extract run's `created_by`) while that person is a live member of the firm; files that came by
email, or whose person has left, count against the owner's seat. A platform-admin space is never refused or charged.

On top of the per-seat limits, the firm's seat-funded pages in a cycle (every usage row's `pages - pool_pages`,
people who have left or changed level included) never pass `compute.paid_capacity`: removing someone and filling the
seat, or moving a person to a freed level, never refills pages already read this cycle. The rest comes from the pool.

Locks: the firm owner's `users` row first (`assert_admission`, `charge_pages`), then the seat's usage row and the
pool row. `upload_refusal` / `refusal` take no lock and write nothing: `assert_admission` is the authoritative check.
A seat's first charge in a cycle inserts its `aa_page_usage` row, whose `user_id` FK takes FOR KEY SHARE on that
person's `users` row. If another transaction holds FOR UPDATE on that row (the person owns their own firm and it is
mid-admission there) while waiting on this firm's owner row, the two deadlock; Postgres aborts one, which is rare and
harmless (the job's file-level retry handles it).
"""

from __future__ import annotations

import logging
import math
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

from sqlalchemy import case, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.accounting import (
    EXTRACT_FILE_PENDING, AAExtractFile, AAExtractRun, AAFile, AAPagePool, AAPagePoolEntry, AAPageUsage, AAUpload,
    AASubscription,
)
from app.models.membership import Membership
from app.models.plans import Plan
from app.models.user import User, UserRole
from app.services.plans.compute import (
    PlanView, SeatUse, SubView, old_custom_applies, admission_ok, cycle_window, lapse_reason, only_level, paid_capacity,
    plan_state, seat_capacity, seat_limits, split_debit,
)

logger = logging.getLogger(__name__)

MANILA = ZoneInfo("Asia/Manila")
TRIAL_OVER_COPY = "Your trial has ended. Choose a plan to keep reading documents."
PLAN_ENDED_COPY = "Your plan has ended. Choose a plan to keep reading documents."
TRIAL_PAGES_COPY = "You've used your trial's pages. Choose a plan to keep reading documents."
UPLOAD_PENDING_STATUSES = ("uploaded", "detected", "extracting")
_NO_SUB = SubView(plan_key="", status="lapsed")  # cycle maths for a firm with no subscription row


class PageRefused(ValueError):
    """A drop can't be read. `reason` is the mail hold reason: `plan_lapsed` (lapsed) or `pages_used`."""

    def __init__(self, message: str, reason: str) -> None:
        super().__init__(message)
        self.reason = reason


@dataclass(frozen=True)
class Allowance:
    limit: int
    used: int
    pending: int
    pool: int
    resets_at: datetime
    state: str           # active | trial | custom | lapsed
    reason: str | None   # lapse_reason: trial_over | ended | no_plan | None


def limit_copy(resets_at: datetime) -> str:
    d = resets_at.astimezone(MANILA)
    return f"You've used this month's pages. They refill on {d:%b} {d.day}, or buy a page pack."


def _limit_copy(sub: SubView, resets_at: datetime) -> str:
    return TRIAL_PAGES_COPY if sub.status == "trial" else limit_copy(resets_at)


def lapsed_copy(reason: str) -> str:
    return TRIAL_OVER_COPY if reason == "trial_over" else PLAN_ENDED_COPY


def billed(owner: User | None) -> bool:
    """Only a firm space is billed; a platform-admin space never is. Only the platform admin carries the ADMIN role,
    and admin spaces take no members and admins can't join other spaces, so ADMIN here means the admin's own space."""
    return owner is not None and owner.role != UserRole.ADMIN


def sub_view(row: AASubscription) -> SubView:
    return SubView(
        plan_key=row.plan_key, status=row.status, trial_ends_at=row.trial_ends_at, cycle_anchor=row.cycle_anchor,
        current_period_start=row.current_period_start, current_period_end=row.current_period_end,
        cancel_at_period_end=bool(row.cancel_at_period_end), seats=row.seats, interval=row.interval,
        custom_limits=row.custom_limits, pending_change=row.pending_change, created_at=row.created_at)


def plan_view(row: Plan) -> PlanView:
    return PlanView(key=row.key, kind=row.kind, pages=row.pages or 0, casper_tokens=row.casper_tokens or 0,
                    seat_levels=row.seat_levels, min_seats=row.min_seats or 1, max_seats=row.max_seats)


async def load(db: AsyncSession, firm_id: uuid.UUID) -> tuple[SubView | None, PlanView | None]:
    """The firm's subscription and its plan (None, None without a subscription row)."""
    row = (await db.execute(select(AASubscription).where(AASubscription.enterprise_id == firm_id)
                            .execution_options(populate_existing=True))).scalar_one_or_none()
    if row is None:
        return None, None
    sub = sub_view(row)
    plan = (await db.execute(select(Plan).where(Plan.key == sub.plan_key))).scalar_one_or_none()
    if plan is None:
        logger.warning("plans.plan_missing firm=%s plan=%s", firm_id, sub.plan_key)
        return sub, PlanView(key=sub.plan_key, kind="custom" if sub.status == "custom" else "personal")
    return sub, plan_view(plan)


def lapse(sub: SubView | None, firm_id: uuid.UUID, now: datetime) -> str | None:
    """`lapse_reason`, logging a firm with no subscription row (treated as lapsed)."""
    if sub is None:
        logger.warning("plans.no_subscription firm=%s", firm_id)
    return lapse_reason(sub, now)


async def seat_levels(db: AsyncSession, firm_id: uuid.UUID) -> dict[uuid.UUID, str]:
    """Every live person of the firm with their seat level: the owner first, then live memberships (removed_at IS
    NULL, inactive ones included: they hold a seat) oldest first."""
    rows = (await db.execute(select(Membership.user_id, Membership.seat_level).where(
        Membership.firm_id == firm_id, Membership.removed_at.is_(None))
        .order_by(Membership.created_at, Membership.user_id))).all()
    found = {r[0]: (r[1] or "pro") for r in rows}
    levels = {firm_id: found.pop(firm_id, "pro")}
    levels.update(found)
    return levels


def seat_limit_table(sub: SubView, plan: PlanView, levels: dict[uuid.UUID, str],
                     now: datetime) -> dict[uuid.UUID, tuple[int, int]]:
    """Each person's (pages, Casper tokens a day). `levels` is in seat order (owner first, then members oldest
    first); per level only the first `seat_capacity` people get the level's limits, the rest (0, 0). Personal and
    Custom plans (and the notice after leaving Custom) have one kind of seat, so levels don't matter there."""
    capacity = seat_capacity(sub, plan, now)
    per_level = plan.kind == "seats" and not old_custom_applies(sub, plan, now)
    only = only_level(sub, plan, now)
    taken: dict[str, int] = {}
    out: dict[uuid.UUID, tuple[int, int]] = {}
    for person, level in levels.items():
        level = only or level
        key = level if per_level else "pro"
        if taken.get(key, 0) < capacity.get(key, 0):
            taken[key] = taken.get(key, 0) + 1
            out[person] = seat_limits(sub, plan, level, now)
        else:
            out[person] = (0, 0)
    return out


def seat_table(sub: SubView, plan: PlanView, levels: dict[uuid.UUID, str], now: datetime) -> dict[uuid.UUID, int]:
    """Each person's page limit (see `seat_limit_table`)."""
    return {person: limits[0] for person, limits in seat_limit_table(sub, plan, levels, now).items()}


def casper_table(sub: SubView, plan: PlanView, levels: dict[uuid.UUID, str], now: datetime) -> dict[uuid.UUID, int]:
    """Each person's Casper tokens a day (see `seat_limit_table`)."""
    return {person: limits[1] for person, limits in seat_limit_table(sub, plan, levels, now).items()}


def _pages(col):
    """A file's pages as reserved: unknown or zero counts as one page."""
    return func.coalesce(func.sum(case((func.coalesce(col, 0) < 1, 1), else_=col)), 0)


def upload_pending_query(firm_id: uuid.UUID):
    """Unread upload pages by (uploader, source), live (not failed) uploads only."""
    return (select(AAUpload.uploaded_by, AAUpload.source, _pages(AAFile.page_count))
            .join(AAUpload, AAUpload.id == AAFile.upload_id)
            .where(AAFile.enterprise_id == firm_id, AAFile.pages_charged.is_(False),
                   AAFile.status.in_(UPLOAD_PENDING_STATUSES),
                   AAUpload.enterprise_id == firm_id, AAUpload.status != "failed")
            .group_by(AAUpload.uploaded_by, AAUpload.source))


def extract_pending_query(firm_id: uuid.UUID):
    """Unread Extract pages by run creator, live runs only."""
    return (select(AAExtractRun.created_by, _pages(AAExtractFile.page_count))
            .join(AAExtractRun, AAExtractRun.id == AAExtractFile.run_id)
            .where(AAExtractFile.enterprise_id == firm_id, AAExtractFile.pages_charged.is_(False),
                   AAExtractFile.status.in_(EXTRACT_FILE_PENDING), AAExtractRun.enterprise_id == firm_id,
                   AAExtractRun.deleted_at.is_(None))
            .group_by(AAExtractRun.created_by))


def seat_of(person: uuid.UUID | None, firm_id: uuid.UUID, seats, email: bool = False) -> uuid.UUID:
    """The seat a file counts against: its person while a live member, else the owner (and always for email)."""
    return person if person is not None and not email and person in seats else firm_id


async def _pending(db: AsyncSession, firm_id: uuid.UUID, seats) -> dict[uuid.UUID, int]:
    out: dict[uuid.UUID, int] = {}
    for person, source, pages in (await db.execute(upload_pending_query(firm_id))).all():
        seat = seat_of(person, firm_id, seats, email=source == "email")
        out[seat] = out.get(seat, 0) + int(pages or 0)
    for person, pages in (await db.execute(extract_pending_query(firm_id))).all():
        seat = seat_of(person, firm_id, seats)
        out[seat] = out.get(seat, 0) + int(pages or 0)
    return out


async def _used(db: AsyncSession, firm_id: uuid.UUID, cycle_start: datetime) -> dict[uuid.UUID, int]:
    """Seat-funded pages (read minus paid from the pool) per person this cycle, people who left included."""
    rows = (await db.execute(select(AAPageUsage.user_id,
                                    AAPageUsage.pages - func.coalesce(AAPageUsage.pool_pages, 0)).where(
        AAPageUsage.enterprise_id == firm_id, AAPageUsage.cycle_start == cycle_start))).all()
    return {r[0]: max(0, int(r[1] or 0)) for r in rows}


async def carry_used(db: AsyncSession, firm_id: uuid.UUID, old: tuple[datetime, datetime], start: datetime) -> int:
    """An upgrade restarted the page cycle at `start`, inside `old`: the share of the seat-funded pages that matches
    the unused time it was credited for counts in the new cycle (all of them on the first day, none on the last).
    Otherwise a downgrade and upgrade loop would refill the seat for next to nothing. The caller holds the owner's
    row lock."""
    if not old[0] < start < old[1]:
        return 0
    left = (old[1] - start) / (old[1] - old[0])
    carried = 0
    for user_id, pages in (await _used(db, firm_id, old[0])).items():
        n = math.ceil(pages * left)
        if n > 0:
            db.add(AAPageUsage(enterprise_id=firm_id, user_id=user_id, cycle_start=start, pages=n, pool_pages=0))
            carried += n
    await db.flush()
    return carried


def _room(sub: SubView, plan: PlanView, used: dict[uuid.UUID, int], now: datetime) -> int:
    """What is left of the firm's paid seat capacity this cycle."""
    return max(0, paid_capacity(sub, plan, now) - sum(used.values()))


async def _pool(db: AsyncSession, firm_id: uuid.UUID) -> int:
    pages = (await db.execute(select(AAPagePool.pages).where(AAPagePool.enterprise_id == firm_id))).scalar_one_or_none()
    return max(0, int(pages or 0))


async def _seat_uses(db: AsyncSession, firm_id: uuid.UUID, sub: SubView, plan: PlanView,
                     now: datetime) -> tuple[dict[uuid.UUID, SeatUse], datetime, int]:
    """Every live seat's use, when the cycle ends, and the firm's paid capacity left (`_room`)."""
    start, end = cycle_window(sub, now)
    levels = await seat_levels(db, firm_id)
    used = await _used(db, firm_id, start)
    pending = await _pending(db, firm_id, levels)
    limits = seat_table(sub, plan, levels, now)
    seats = {person: SeatUse(limits[person], used.get(person, 0), pending.get(person, 0)) for person in levels}
    return seats, end, _room(sub, plan, used, now)


async def seat_usage(db: AsyncSession, firm_id: uuid.UUID,
                     now: datetime) -> tuple[dict[uuid.UUID, SeatUse], dict[uuid.UUID, int], datetime, int]:
    """Every seat's pages this cycle, every seat's Casper tokens a day (0 for all while lapsed), when the page cycle
    resets, and the pool: the usage page's figures. Takes no lock."""
    sub, plan = await load(db, firm_id)
    pool = await _pool(db, firm_id)
    levels = await seat_levels(db, firm_id)
    if sub is None or plan is None:
        _, end = cycle_window(_NO_SUB, now)
        return {p: SeatUse(0, 0, 0) for p in levels}, {p: 0 for p in levels}, end, pool
    seats, end, _ = await _seat_uses(db, firm_id, sub, plan, now)
    casper = ({p: 0 for p in levels} if lapse_reason(sub, now) is not None
              else casper_table(sub, plan, levels, now))
    return seats, casper, end, pool


async def page_allowance(db: AsyncSession, firm_id: uuid.UUID, user_id: uuid.UUID) -> Allowance:
    """One person's page allowance this cycle (their seat; the owner's when they aren't a live member)."""
    now = datetime.now(timezone.utc)
    sub, plan = await load(db, firm_id)
    reason = lapse_reason(sub, now)
    state = plan_state(sub, now)
    if sub is None or plan is None:
        _, end = cycle_window(_NO_SUB, now)
        return Allowance(0, 0, 0, await _pool(db, firm_id), end, state, reason)
    seats, end, _ = await _seat_uses(db, firm_id, sub, plan, now)
    seat = seats[seat_of(user_id, firm_id, seats)]
    return Allowance(seat.limit, seat.used, seat.pending, await _pool(db, firm_id), end, state, reason)


async def refusal(db: AsyncSession, owner: User, seat_id: uuid.UUID | None) -> PageRefused | None:
    """Cheap pre-check before files are streamed: the refusal when the plan has lapsed, or when this seat has no
    room left and the pool is empty; else None. No lock, no writes."""
    if not billed(owner):
        return None
    now = datetime.now(timezone.utc)
    sub, plan = await load(db, owner.id)
    reason = lapse(sub, owner.id, now)
    if reason is not None or sub is None or plan is None:
        return PageRefused(lapsed_copy(reason or "no_plan"), "plan_lapsed")
    seats, end, room = await _seat_uses(db, owner.id, sub, plan, now)
    key = seat_of(seat_id, owner.id, seats)
    s = seats[key]
    with_one = {**seats, key: SeatUse(s.limit, s.used, s.pending + 1)}  # room for at least one more page?
    if not admission_ok(with_one, await _pool(db, owner.id), room):
        return PageRefused(_limit_copy(sub, end), "pages_used")
    return None


async def upload_refusal(db: AsyncSession, owner: User, seat_id: uuid.UUID | None) -> str | None:
    found = await refusal(db, owner, seat_id)
    return str(found) if found else None


async def assert_admission(db: AsyncSession, owner: User) -> None:
    """The authoritative check, under the firm owner's row lock (kept until the caller's commit): every seat's used
    + pending pages (the caller's new files flushed first) must fit its limit, the overflow the pool. Raises
    `PageRefused` (a ValueError) with the copy to show."""
    await db.refresh(owner, with_for_update=True)
    if not billed(owner):
        return
    now = datetime.now(timezone.utc)
    sub, plan = await load(db, owner.id)
    reason = lapse(sub, owner.id, now)
    if reason is not None or sub is None or plan is None:
        raise PageRefused(lapsed_copy(reason or "no_plan"), "plan_lapsed")
    seats, end, room = await _seat_uses(db, owner.id, sub, plan, now)
    # Only pending pages may still need the pool (pages read beyond a limit were paid when charged, and a limit can
    # drop below `used` mid-cycle); seat-funded pending pages must also fit what is left of the paid capacity.
    if not admission_ok(seats, await _pool(db, owner.id), room):
        raise PageRefused(_limit_copy(sub, end), "pages_used")


async def charge_pages(db: AsyncSession, owner: User, seat_id: uuid.UUID | None, pages: int) -> int:
    """Record a read file's pages on its seat for the cycle at read time; pages beyond the seat's limit, or beyond
    the firm's paid capacity left this cycle, come out of the pool (never below 0; `pool_pages` records what the pool
    paid). Never refuses: the pages were admitted before they were read, even if the plan has lapsed since.
    Returns the pages the pool paid."""
    if pages <= 0 or not billed(owner):
        return 0
    await db.refresh(owner, with_for_update=True)  # the firm owner row first, then usage and pool rows
    now = datetime.now(timezone.utc)
    sub, plan = await load(db, owner.id)
    start, _ = cycle_window(sub or _NO_SUB, now)
    levels = await seat_levels(db, owner.id)
    seat = seat_of(seat_id, owner.id, levels)
    used = await _used(db, owner.id, start)
    row = (await db.execute(select(AAPageUsage).where(
        AAPageUsage.enterprise_id == owner.id, AAPageUsage.user_id == seat, AAPageUsage.cycle_start == start,
    ).with_for_update().execution_options(populate_existing=True))).scalar_one_or_none()
    if row is None:
        row = AAPageUsage(enterprise_id=owner.id, user_id=seat, cycle_start=start, pages=0, pool_pages=0)
        db.add(row)
    billable = sub is not None and plan is not None
    limit = seat_table(sub, plan, levels, now)[seat] if billable else 0
    seat_part, _ = split_debit(limit, max(0, (row.pages or 0) - (row.pool_pages or 0)), pages)
    seat_part = min(seat_part, _room(sub, plan, used, now) if billable else 0)
    from_pool = pages - seat_part
    row.pages = (row.pages or 0) + pages
    debit = 0
    if from_pool > 0:
        pool = (await db.execute(select(AAPagePool).where(AAPagePool.enterprise_id == owner.id)
                                 .with_for_update().execution_options(populate_existing=True))).scalar_one_or_none()
        debit = min(from_pool, max(0, pool.pages or 0)) if pool is not None else 0
        if debit > 0:
            pool.pages -= debit
            row.pool_pages = (row.pool_pages or 0) + debit
            db.add(AAPagePoolEntry(enterprise_id=owner.id, pages=-debit, reason="debit"))
        if debit < from_pool:
            logger.info("plans.pool_short firm=%s seat=%s pages=%d", owner.id, seat, from_pool - debit)
    await db.flush()
    return debit


async def admit_and_charge(db: AsyncSession, owner: User, seat_id: uuid.UUID | None, pages: int) -> int:
    """For a read charged before it runs (an Extract sample): under the firm owner's row lock, refuse
    (`PageRefused`) unless `pages` more on this seat fit, by the same test as `assert_admission`, then charge them.
    The caller commits before the read, so overlapping samples each see the others' pages. Returns the pages the
    pool paid (for `refund_pages`)."""
    if pages <= 0 or not billed(owner):
        return 0
    await db.refresh(owner, with_for_update=True)
    now = datetime.now(timezone.utc)
    sub, plan = await load(db, owner.id)
    reason = lapse(sub, owner.id, now)
    if reason is not None or sub is None or plan is None:
        raise PageRefused(lapsed_copy(reason or "no_plan"), "plan_lapsed")
    seats, end, room = await _seat_uses(db, owner.id, sub, plan, now)
    key = seat_of(seat_id, owner.id, seats)
    s = seats[key]
    seats[key] = SeatUse(s.limit, s.used, s.pending + pages)
    if not admission_ok(seats, await _pool(db, owner.id), room):
        raise PageRefused(_limit_copy(sub, end), "pages_used")
    return await charge_pages(db, owner, seat_id, pages)


async def refund_pages(db: AsyncSession, owner: User, seat_id: uuid.UUID | None, pages: int, from_pool: int) -> None:
    """Undo `admit_and_charge` when the read failed: the pages come off the seat's row for this cycle and the
    pool's share goes back to the pool. Same lock order as `charge_pages`."""
    if pages <= 0 or not billed(owner):
        return
    await db.refresh(owner, with_for_update=True)
    now = datetime.now(timezone.utc)
    sub, _ = await load(db, owner.id)
    start, _ = cycle_window(sub or _NO_SUB, now)
    seat = seat_of(seat_id, owner.id, await seat_levels(db, owner.id))
    row = (await db.execute(select(AAPageUsage).where(
        AAPageUsage.enterprise_id == owner.id, AAPageUsage.user_id == seat, AAPageUsage.cycle_start == start,
    ).with_for_update().execution_options(populate_existing=True))).scalar_one_or_none()
    if row is None:
        return  # the cycle turned meanwhile: nothing of this cycle to give back
    back = min(pages, row.pages or 0)
    pool_back = min(from_pool, back, row.pool_pages or 0)
    row.pages = (row.pages or 0) - back
    row.pool_pages = (row.pool_pages or 0) - pool_back
    if pool_back > 0:
        pool = (await db.execute(select(AAPagePool).where(AAPagePool.enterprise_id == owner.id)
                                 .with_for_update().execution_options(populate_existing=True))).scalar_one_or_none()
        if pool is not None:
            pool.pages = (pool.pages or 0) + pool_back
            db.add(AAPagePoolEntry(enterprise_id=owner.id, pages=pool_back, reason="refund"))
    await db.flush()
