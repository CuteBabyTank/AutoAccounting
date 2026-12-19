"""Apply a verified Polar webhook event to the firm's `aa_subscriptions` row or page-pack pool.

The firm is `customer.external_id` (the firm owner's user id, set at checkout) and nothing else: aa_subscriptions is
under RLS, so there is no way to find a firm from a Polar id before binding. The session is bound to the owner's own
space (`bind_session_user(db, owner_id, owner_id)`) before any aa_* read or write, and the owner's `users` row is
locked first (the plan lock order, see `plans.allowance`).

Subscription events are never trusted alone: the subscription is fetched again from Polar and that state is applied,
but only when its `modified_at` (else the event's `timestamp`) is newer than what was last applied for the same
Polar subscription (`polar_modified_at`, one entry per subscription key: personal | pro | max, since a Company firm
has one Polar subscription per seat level). A move off Custom writes the new plan but keeps `custom_limits` for
`compute.PENDING_DAYS` via `pending_change`. `order.paid` for the page pack adds its pages to the pool once per order.
Changes are audited as system events (`SYSTEM`).
"""

from __future__ import annotations

import logging
import uuid
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime, timezone
from types import SimpleNamespace

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.dependencies import bind_session_user
from app.models.accounting import AAPagePool, AAPagePoolEntry, AASubscription
from app.models.plans import Plan
from app.models.user import User, UserRole
from app.services import memberships
from app.services.accounting import audit
from app.services.plans import compute
from app.services.polar.client import PolarClient

logger = logging.getLogger(__name__)

SYSTEM = SimpleNamespace(id=None, email="AutoAccounting (Polar billing)")
SUBSCRIPTION_EVENTS = frozenset({
    "subscription.created", "subscription.active", "subscription.updated", "subscription.canceled",
    "subscription.uncanceled", "subscription.revoked",
})
LEVELS = ("pro", "max")
AUDIT_FIELDS = ("plan_key", "status", "interval", "seats", "current_period_start", "current_period_end",
                "cancel_at_period_end", "pending_change", "polar_subscription_ids")


class Unapplied(Exception):
    """The event is fine but names nothing we can apply (`code`: unknown_customer, unknown_product, bad_event)."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


@dataclass(frozen=True)
class Product:
    plan_key: str        # pro | max | company | pack
    interval: str | None  # month | year | None (the pack)
    key: str             # the subscription key: personal | pro | max | pack


def product_map(plans: Iterable[Plan]) -> dict[str, Product]:
    """Polar product id -> what it sells, from `plans.polar_product_ids` (personal `{month, year}`, company
    `{pro: {month, year}, max: {month, year}}`, pack `{once}`)."""
    out: dict[str, Product] = {}
    for plan in plans:
        ids = plan.polar_product_ids or {}
        if plan.kind == "personal":
            for interval in ("month", "year"):
                if ids.get(interval):
                    out[str(ids[interval])] = Product(plan.key, interval, "personal")
        elif plan.kind == "seats":
            for level in LEVELS:
                for interval in ("month", "year"):
                    pid = (ids.get(level) or {}).get(interval)
                    if pid:
                        out[str(pid)] = Product(plan.key, interval, level)
        elif plan.kind == "pack" and ids.get("once"):
            out[str(ids["once"])] = Product(plan.key, None, "pack")
    return out


def parse_time(raw) -> datetime | None:
    if isinstance(raw, datetime):
        return raw if raw.tzinfo else raw.replace(tzinfo=timezone.utc)
    if not isinstance(raw, str) or not raw:
        return None
    try:
        dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def map_status(event_type: str, fresh: dict) -> str | None:
    """Our status for Polar's subscription state; None = nothing to apply yet (checkout not paid)."""
    status = fresh.get("status")
    if event_type == "subscription.revoked" or fresh.get("ended_at"):
        return "lapsed"
    if status in ("trialing", "active"):
        # A scheduled cancel: our `canceled` keeps the plan until the period ends, even if a later event is lost.
        return "canceled" if fresh.get("cancel_at_period_end") else "active"
    if status in ("past_due", "unpaid"):
        return "past_due"
    if status == "canceled":
        return "canceled" if fresh.get("cancel_at_period_end") else "lapsed"
    if status in ("incomplete_expired", "trial_ended", "paused"):
        return "lapsed"
    return None  # incomplete, or a status Polar adds later


def _seats(fresh: dict) -> int:
    value = fresh.get("seats")
    return value if isinstance(value, int) and not isinstance(value, bool) and value > 0 else 1


def apply_state(row: AASubscription, sub_id: str, fresh: dict, product: Product, status: str,
                modified: datetime, now: datetime) -> str:
    """Write Polar's state into the row (no I/O). Returns applied | stale | superseded."""
    key = product.key
    ids = dict(row.polar_subscription_ids or {})
    times = dict(row.polar_modified_at or {})
    last = parse_time(times.get(key))
    if ids.get(key) == sub_id and last is not None and modified <= last:
        return "stale"
    if status == "lapsed":
        if ids.get(key) != sub_id:
            return "superseded"  # a subscription we no longer follow has ended
        ids.pop(key, None)
        times.pop(key, None)
        seats = dict(row.seats or {})
        if key in LEVELS:
            seats.pop(key, None)
        if row.plan_key == product.plan_key and key in LEVELS and any(k in ids for k in LEVELS):
            row.seats = seats  # the other seat level carries on
        else:
            row.status = "lapsed"
            row.cancel_at_period_end = False
    else:
        leaving_custom = row.status == "custom" or row.plan_key == "custom"
        if leaving_custom and row.custom_limits and not row.pending_change:
            row.pending_change = compute.pending_change(product.plan_key, now)
        # One kind at a time: a personal subscription replaces seat subscriptions and the other way round
        # (the old one is billed until the owner cancels it in the portal; logged).
        other_kind = list(LEVELS) if key == "personal" else ["personal"]
        replaced = [k for k in other_kind if k in ids] + ([key] if ids.get(key) not in (None, sub_id) else [])
        for k in replaced:
            logger.warning("polar.overlap firm=%s replaced=%s by=%s", row.enterprise_id, k, sub_id)
            ids.pop(k, None)
            times.pop(k, None)
        if key == "personal":
            seats = {"pro": 1}
        else:
            kept = row.seats if row.plan_key == product.plan_key else {}
            seats = {k: v for k, v in (kept or {}).items() if k in LEVELS and k in ids}
            seats[key] = _seats(fresh)
        ids[key] = sub_id
        times[key] = modified.isoformat()
        row.plan_key = product.plan_key
        row.status = status
        row.interval = product.interval
        row.seats = seats
        start, end = parse_time(fresh.get("current_period_start")), parse_time(fresh.get("current_period_end"))
        row.current_period_start, row.current_period_end = start, end
        if start is not None:
            row.cycle_anchor = start  # yearly plans reset monthly from here (compute.cycle_window)
        row.cancel_at_period_end = bool(fresh.get("cancel_at_period_end"))
        if isinstance(fresh.get("customer_id"), str):
            row.polar_customer_id = fresh["customer_id"][:100]
    row.polar_subscription_ids = ids
    row.polar_modified_at = times
    if row.updated_from_event_at is None or modified > row.updated_from_event_at:
        row.updated_from_event_at = modified
    return "applied"


async def _plans(db: AsyncSession) -> list[Plan]:
    return list((await db.execute(select(Plan))).scalars().all())


async def _firm_owner(db: AsyncSession, external_id) -> User:
    """The firm owner named by `customer.external_id`: a user whose own space is live (and not the admin's)."""
    try:
        firm_id = uuid.UUID(str(external_id))
    except (TypeError, ValueError):
        raise Unapplied("unknown_customer") from None
    owner = (await db.execute(select(User).where(User.id == firm_id))).scalar_one_or_none()
    if owner is None or owner.role == UserRole.ADMIN:
        raise Unapplied("unknown_customer")
    if await memberships.membership_or_none(db, firm_id, firm_id) is None:
        raise Unapplied("unknown_customer")
    return owner


async def _bind_and_lock(db: AsyncSession, owner: User) -> None:
    await bind_session_user(db, str(owner.id), str(owner.id))
    await db.refresh(owner, with_for_update=True)


async def _subscription_row(db: AsyncSession, firm_id: uuid.UUID) -> AASubscription | None:
    return (await db.execute(select(AASubscription).where(AASubscription.enterprise_id == firm_id)
                             .with_for_update().execution_options(populate_existing=True))).scalar_one_or_none()


async def _subscription_event(db: AsyncSession, event: dict, client: PolarClient, now: datetime) -> str:
    sub_id = (event.get("data") or {}).get("id")
    if not isinstance(sub_id, str) or not sub_id:
        raise Unapplied("bad_event")
    fresh = await client.get_subscription(sub_id)
    owner = await _firm_owner(db, (fresh.get("customer") or {}).get("external_id"))
    product = product_map(await _plans(db)).get(str(fresh.get("product_id")))
    if product is None or product.key == "pack":
        raise Unapplied("unknown_product")
    status = map_status(str(event.get("type")), fresh)
    if status is None:
        logger.info("polar.not_yet firm=%s subscription=%s", owner.id, sub_id)
        return "not_yet"
    modified = parse_time(fresh.get("modified_at")) or parse_time(event.get("timestamp")) or now
    await _bind_and_lock(db, owner)
    row = await _subscription_row(db, owner.id)
    created = row is None
    if created:
        if status == "lapsed":
            return "superseded"
        row = AASubscription(id=uuid.uuid4(), enterprise_id=owner.id, plan_key=product.plan_key, status=status,
                             seats={}, polar_subscription_ids={}, polar_modified_at={}, cancel_at_period_end=False,
                             created_at=now, updated_at=now)
        db.add(row)
    before = None if created else audit.snapshot(row, AUDIT_FIELDS)
    outcome = apply_state(row, sub_id, fresh, product, status, modified, now)
    if outcome == "applied":
        audit.record(db, ent=owner.id, company_id=None, user=SYSTEM, entity="subscription", entity_id=row.id,
                     action="create" if created else "polar_sync", before=before,
                     after=audit.snapshot(row, AUDIT_FIELDS), label=product.plan_key)
    await db.flush()
    logger.info("polar.subscription firm=%s subscription=%s status=%s outcome=%s", owner.id, sub_id, status, outcome)
    return outcome


def _quantity(order: dict) -> int:
    for key in ("units", "seats", "quantity"):
        value = order.get(key)
        if isinstance(value, int) and not isinstance(value, bool) and value > 0:
            return value
    return 1


async def _order_paid(db: AsyncSession, event: dict, now: datetime) -> str:
    order = event.get("data") or {}
    plans = await _plans(db)
    product = product_map(plans).get(str(order.get("product_id")))
    if product is None or product.key != "pack":
        return "ignored"  # subscription renewals are orders too
    order_id = order.get("id")
    if not isinstance(order_id, str) or not order_id or len(order_id) > 100:
        raise Unapplied("bad_event")
    owner = await _firm_owner(db, (order.get("customer") or {}).get("external_id"))
    pack = next(p for p in plans if p.key == product.plan_key)
    pages = (pack.pages or 0) * _quantity(order)
    await _bind_and_lock(db, owner)  # the owner row first, then the pool (plans.allowance lock order)
    seen = (await db.execute(select(AAPagePoolEntry.id).where(
        AAPagePoolEntry.enterprise_id == owner.id, AAPagePoolEntry.order_id == order_id))).scalar_one_or_none()
    if seen is not None:
        return "duplicate_order"
    pool = (await db.execute(select(AAPagePool).where(AAPagePool.enterprise_id == owner.id)
                             .with_for_update().execution_options(populate_existing=True))).scalar_one_or_none()
    if pool is None:
        pool = AAPagePool(enterprise_id=owner.id, pages=0)
        db.add(pool)
    pool.pages = (pool.pages or 0) + pages
    db.add(AAPagePoolEntry(id=uuid.uuid4(), enterprise_id=owner.id, pages=pages, reason="pack", order_id=order_id,
                           created_by=None, created_at=now))
    audit.record(db, ent=owner.id, company_id=None, user=SYSTEM, entity="subscription", entity_id=order_id,
                 action="page_pack", before={"pages": None}, after={"pages": pages}, label="Page pack",
                 always=True)
    await db.flush()
    logger.info("polar.page_pack firm=%s order=%s pages=%d", owner.id, order_id, pages)
    return "applied"


async def handle(db: AsyncSession, event: dict, client: PolarClient, now: datetime) -> str:
    """Apply one verified event; the caller commits. Raises `Unapplied` for events naming nothing of ours."""
    etype = event.get("type")
    if etype in SUBSCRIPTION_EVENTS:
        return await _subscription_event(db, event, client, now)
    if etype == "order.paid":
        return await _order_paid(db, event, now)
    return "ignored"
