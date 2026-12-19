"""Apply a verified Polar webhook event to the firm's `aa_subscriptions` row or page-pack pool.

The firm is `customer.external_id` (the firm owner's user id, set at checkout) and nothing else: aa_subscriptions is
under RLS, so there is no way to find a firm from a Polar id before binding. The session is bound to the owner's own
space (`bind_session_user(db, owner_id, owner_id)`) before any aa_* read or write, and the owner's `users` row is
locked first (the plan lock order, see `plans.allowance`).

Subscription events are never trusted alone: the subscription is fetched again from Polar and that state is applied,
but only when its `modified_at` (else the event's `timestamp`) is newer than what was last applied for the same
Polar subscription. The row follows one subscription per key (`polar_state`: personal | pro | max, since a Company
firm has one Polar subscription per seat level) and derives its status, period and seats from them; a subscription
it doesn't follow changes nothing unless it is active and newer than all of them (`apply_state`). A move off Custom writes the new plan but keeps `custom_limits` for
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


_RANK = {"active": 3, "past_due": 2, "canceled": 1}
_EPOCH = datetime.min.replace(tzinfo=timezone.utc)


def _when(entry: dict, field: str) -> datetime:
    return parse_time(entry.get(field)) or _EPOCH


def _conflicts(state: dict, key: str) -> list[str]:
    """The followed keys a subscription for `key` would replace: the same key, and the other kind (a personal plan
    and Company seats never run together)."""
    other_kind = list(LEVELS) if key == "personal" else ["personal"]
    return [k for k in state if k == key or k in other_kind]


def apply_state(row: AASubscription, sub_id: str, fresh: dict, product: Product, status: str,
                modified: datetime, now: datetime) -> str:
    """Write one Polar subscription's state into the row (no I/O). Returns applied | stale | superseded.

    The row follows one subscription per key (`polar_state`). A followed subscription is updated when Polar's
    state is newer than what was applied; it is dropped when it ends. A subscription the row doesn't follow may only
    take over its key (or the other kind's keys) when Polar says it is active and it was created after every followed
    one; else it changes nothing (an old plan still billing, its scheduled cancel, its end, a losing parallel
    checkout). The row's own fields are then derived from what is followed (`derive`)."""
    state = {k: dict(v) for k, v in (row.polar_state or {}).items() if isinstance(v, dict)}
    first = not state  # nothing followed before this event: this subscription sets the page cycle
    key = next((k for k, v in state.items() if v.get("id") == sub_id), None)
    if key is None:
        # A row that names the subscription in its ids but has no state for it (written before `polar_state`, or
        # by hand) still follows it: seed the entry from Polar's state.
        key = next((k for k, v in (row.polar_subscription_ids or {}).items() if v == sub_id and k not in state), None)
        if key is not None:
            state[key] = _entry(sub_id, fresh, product, status, _EPOCH, {})
    if key is not None:
        if modified <= _when(state[key], "modified_at"):
            return "stale"
        if key != product.key:  # the same subscription moved to another product kind
            others = [k for k in _conflicts(state, product.key) if k != key]
            if others:
                logger.warning("polar.replaced firm=%s dropped=%s by=%s", row.enterprise_id,
                               ",".join(state[k]["id"] for k in others), sub_id)
            for k in [key, *others]:
                state.pop(k)
    else:
        if status == "lapsed":
            return "superseded"
        conflicts = _conflicts(state, product.key)
        if conflicts:
            created = parse_time(fresh.get("created_at")) or parse_time(fresh.get("started_at"))
            newest = max(_when(v, "created_at") for v in state.values())
            if status != "active" or created is None or created <= newest:
                return "superseded"
            logger.warning("polar.replaced firm=%s dropped=%s by=%s", row.enterprise_id,
                           ",".join(state[k]["id"] for k in conflicts), sub_id)
            for k in conflicts:
                state.pop(k)
    if status == "lapsed":
        state.pop(product.key, None)
    else:
        was_custom = row.status == "custom" or row.plan_key == "custom"
        if was_custom and row.custom_limits and not row.pending_change:
            row.pending_change = compute.pending_change(product.plan_key, now)
        state[product.key] = _entry(sub_id, fresh, product, status, modified, state.get(product.key) or {})
        if isinstance(fresh.get("customer_id"), str):
            row.polar_customer_id = fresh["customer_id"][:100]
    row.polar_state = state
    derive(row, first)
    if row.updated_from_event_at is None or modified > row.updated_from_event_at:
        row.updated_from_event_at = modified
    return "applied"


def _entry(sub_id: str, fresh: dict, product: Product, status: str, modified: datetime, previous: dict) -> dict:
    start, end = parse_time(fresh.get("current_period_start")), parse_time(fresh.get("current_period_end"))
    created = parse_time(fresh.get("created_at")) or parse_time(fresh.get("started_at")) or start or modified
    return {
        "id": sub_id, "plan_key": product.plan_key, "interval": product.interval, "status": status,
        "seats": _seats(fresh), "period_start": start.isoformat() if start else None,
        "period_end": end.isoformat() if end else None,
        "cancel_at_period_end": bool(fresh.get("cancel_at_period_end")),
        "created_at": previous.get("created_at") or created.isoformat(), "modified_at": modified.isoformat(),
        "anchor": bool(previous.get("anchor")),
    }


def derive(row: AASubscription, first: bool = False) -> None:
    """The row's plan, status, period and seats from the followed subscriptions: the best status (active > past_due
    > canceled) and seats per level. The page cycle belongs to the subscription that was followed first (`anchor`):
    its Polar period is the row's while it lives, and `cycle_anchor` is set from it only then. When it ends while
    another level lives, nothing takes its place: the period start is cleared and `compute.cycle_window` keeps
    stepping monthly from the unchanged `cycle_anchor` (no free refill), so buying or cancelling another seat level
    never moves the cycle. When everything followed is cancelled, the latest period end decides when the plan stops
    (`compute.lapse_reason`). Nothing followed = lapsed."""
    state = row.polar_state or {}
    row.polar_subscription_ids = {k: v["id"] for k, v in state.items()}
    if not state:
        row.status = "lapsed"
        row.cancel_at_period_end = False
        return
    entries = list(state.values())
    earliest = min(entries, key=lambda v: (_when(v, "created_at"), v["id"]))
    anchor = next((v for v in entries if v.get("anchor")), None)
    if anchor is None and first:
        anchor = earliest
        anchor["anchor"] = True
    lead = anchor or earliest
    row.plan_key = lead["plan_key"]
    row.interval = lead["interval"]
    row.status = max((v["status"] for v in entries), key=lambda s: _RANK.get(s, 0))
    row.cancel_at_period_end = all(v.get("cancel_at_period_end") for v in entries)
    ends = [e for e in (parse_time(v.get("period_end")) for v in entries) if e is not None]
    latest = max(ends) if ends else None
    if anchor is not None:
        start = parse_time(anchor.get("period_start"))
        row.current_period_start = start
        row.current_period_end = latest if row.status == "canceled" else parse_time(anchor.get("period_end"))
        if first and start is not None:
            row.cycle_anchor = start  # yearly plans (and a later lost anchor) step monthly from here
    else:
        row.current_period_start = None
        row.current_period_end = latest
        if row.cycle_anchor is None:
            row.cycle_anchor = parse_time(earliest.get("period_start"))
    if "personal" in state:
        row.seats = {"pro": 1}
    else:
        row.seats = {k: int(state[k]["seats"]) for k in LEVELS if k in state}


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
                             seats={}, polar_subscription_ids={}, polar_state={}, cancel_at_period_end=False,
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
