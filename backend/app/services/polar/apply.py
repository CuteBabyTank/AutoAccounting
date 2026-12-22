"""Apply a verified Polar webhook event to the firm's `aa_subscriptions` row or page-pack pool.

The firm is `customer.external_id` (the firm owner's user id, set at checkout) and nothing else: aa_subscriptions is
under RLS, so there is no way to find a firm from a Polar id before binding. The session is bound to the owner's own
space (`bind_session_user(db, owner_id, owner_id)`) before any aa_* read or write, and the owner's `users` row is
locked first (the plan lock order, see `plans.allowance`).

Subscription events are never trusted alone: the subscription is fetched again from Polar and that state is applied,
but only when its `modified_at` (else the event's `timestamp`) is newer than what was last applied for the same
Polar subscription. The row follows one subscription per key (`polar_state`: personal | pro | max, since a Company
firm has one Polar subscription per seat level) and derives its status, period and seats from them; a subscription
it doesn't follow changes nothing unless it is active and newer than all of them (`apply_state`). A paid Polar
subscription ends Custom at once (`derive` clears `pending_change`). A subscription the row drops or never follows
is stored in `polar_state["orphans"]` and cancelled at its period end after the response (`cancel_orphans`). `order.paid` for the page pack adds its pages to the pool once per order.
A refund (`order.refunded`) doesn't end anything in Polar by itself: a full refund of the current period's payment
revokes the subscription here (the `subscription.revoked` that follows lapses the row), and a fully refunded pack
takes back what is left of its pages.
Changes are audited as system events (`SYSTEM`).
"""

from __future__ import annotations

import logging
import uuid
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.dependencies import bind_session_user
from app.models.accounting import AAPagePool, AAPagePoolEntry, AASubscription
from app.models.plans import Plan
from app.models.user import User, UserRole
from app.services import memberships
from app.services.accounting import audit
from app.services.plans import allowance, compute
from app.services.polar import client as polar_client
from app.services.polar.client import PolarClient, PolarRejected, PolarUnavailable, has_credit

logger = logging.getLogger(__name__)

SYSTEM = SimpleNamespace(id=None, email="AutoAccounting (Polar billing)")
SUBSCRIPTION_EVENTS = frozenset({
    "subscription.created", "subscription.active", "subscription.updated", "subscription.canceled",
    "subscription.uncanceled", "subscription.revoked",
})
# Orders that pay for a period; `subscription_update` does only when it started
# the period (an upgrade); otherwise it is a part of one (prorated seats).
PERIOD_ORDERS = frozenset({"subscription_create", "subscription_cycle"})
UPGRADE_SLACK = timedelta(seconds=1)  # an upgrade's charge starts the period it pays for
ORDER_SLACK = timedelta(days=1)  # an order may be created a little before the period it pays for starts
RENEWAL_WAIT = timedelta(days=1)  # how long a renewal's payment may take before changes are allowed anyway
LEVELS = ("pro", "max")
FOLLOWED_KEYS = ("personal", *LEVELS)
ORPHANS = "orphans"  # polar_state key: dropped / superseded Polar subscriptions not yet seen cancelled
BILLING_STATUSES = ("active", "trialing", "past_due")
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
    if status == "past_due":
        return "past_due"
    if status == "unpaid":
        return "lapsed"  # Polar gave up collecting: no more service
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


def _restarts(previous: dict, start: datetime) -> bool:
    """Whether a period starting at `start` cuts the previous one short (a renewal starts at its end)."""
    return _when(previous, "period_start") < start < _when(previous, "period_end")


def _conflicts(state: dict, key: str) -> list[str]:
    """The followed keys a subscription for `key` would replace: the same key, and the other kind (a personal plan
    and Company seats never run together)."""
    other_kind = list(LEVELS) if key == "personal" else ["personal"]
    return [k for k in state if k == key or k in other_kind]


def apply_state(row: AASubscription, sub_id: str, fresh: dict, product: Product, status: str,
                modified: datetime, now: datetime, dropped: list[str] | None = None) -> str:
    """Write one Polar subscription's state into the row (no I/O). Returns applied | stale | superseded.

    The row follows one subscription per key (`polar_state`). A followed subscription is updated when Polar's
    state is newer than what was applied; it is dropped when it ends. A subscription the row doesn't follow may only
    take over its key (or the other kind's keys) when Polar says it is active and it was created after every followed
    one; else it changes nothing (an old plan still billing, its scheduled cancel, its end, a losing parallel
    checkout). The row's own fields are then derived from what is followed (`derive`)."""
    state = followed(row.polar_state)
    restarted = False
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
            _drop(state, others, dropped)
            state[product.key] = state.pop(key)  # the same subscription: its creation date and page cycle go along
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
            _drop(state, conflicts, dropped)
    if status == "lapsed":
        state.pop(product.key, None)
    else:
        previous = state.get(product.key) or {}
        entry = state[product.key] = _entry(sub_id, fresh, product, status, modified, previous)
        # An upgrade restarts the billing date in the middle of a period: the page cycle restarts with it.
        restarted = bool(previous.get("anchor")) and _restarts(previous, _when(entry, "period_start"))
        if isinstance(fresh.get("customer_id"), str):
            row.polar_customer_id = fresh["customer_id"][:100]
    follow_ids = {v["id"] for v in state.values()}
    row.polar_state = with_orphans(state, [i for i in orphan_ids(row.polar_state) if i not in follow_ids])
    derive(row, first, now)
    if restarted and row.current_period_start is not None:
        row.cycle_anchor = row.current_period_start
    if row.updated_from_event_at is None or modified > row.updated_from_event_at:
        row.updated_from_event_at = modified
    return "applied"


def _drop(state: dict, keys: list[str], dropped: list[str] | None) -> None:
    """Stop following `keys`; every dropped id goes into `dropped` (whatever its stored status: the cancel's own
    GET decides whether Polar still bills it)."""
    for k in keys:
        entry = state.pop(k)
        if dropped is not None:
            dropped.append(entry["id"])


def still_billing(fresh: dict) -> bool:
    """Polar's subscription is running and nothing will stop it (no scheduled cancel, not ended)."""
    return fresh.get("status") in BILLING_STATUSES and not fresh.get("cancel_at_period_end") \
        and not fresh.get("ended_at")


def _entry(sub_id: str, fresh: dict, product: Product, status: str, modified: datetime, previous: dict) -> dict:
    start, end = parse_time(fresh.get("current_period_start")), parse_time(fresh.get("current_period_end"))
    created = parse_time(fresh.get("created_at")) or parse_time(fresh.get("started_at")) or start or modified
    return {
        "id": sub_id, "plan_key": product.plan_key, "interval": product.interval, "status": status,
        "seats": _seats(fresh), "period_start": start.isoformat() if start else None,
        "period_end": end.isoformat() if end else None,
        "cancel_at_period_end": bool(fresh.get("cancel_at_period_end")),
        "created_at": previous.get("created_at") or created.isoformat(), "modified_at": modified.isoformat(),
        "anchor": bool(previous.get("anchor")), "next": scheduled(fresh), "unpaid_since": _unpaid_since(previous, start),
    }


def _unpaid_since(previous: dict, start: datetime | None) -> str | None:
    """When the period began by a renewal whose payment we haven't seen (`order.paid` clears it)."""
    if start is None or not previous.get("period_start"):
        return None
    if start == _when(previous, "period_start"):
        return previous.get("unpaid_since")
    return start.isoformat() if start >= _when(previous, "period_end") else None


def renewing(entry: dict, fresh: dict, now: datetime) -> bool:
    """Whether the current period is a renewal Polar hasn't charged yet. It does so about 15 minutes after the
    period starts (sandbox, 2026-12-23), and a change made before then drops that charge: an upgrade would credit
    money never paid. Given up after a day, so a lost event can't block the firm for good (a failed payment makes
    the subscription past due, which earns no credit)."""
    since = parse_time(entry.get("unpaid_since"))
    start = parse_time(fresh.get("current_period_start"))
    if start is not None and entry.get("period_end") and start >= _when(entry, "period_end"):
        since = start  # renewed a moment ago: the event isn't here yet
    return since is not None and now < since + RENEWAL_WAIT


def scheduled(fresh: dict) -> dict | None:
    """The product change Polar will make when the period ends (`pending_update`). Scheduling one doesn't move
    Polar's `modified_at`, so the change route writes it into the row itself; later events keep it in step."""
    pending = fresh.get("pending_update")
    if not isinstance(pending, dict) or not pending.get("product_id"):
        return None
    return {"product_id": str(pending["product_id"]), "at": pending.get("applies_at")}


def followed(polar_state: dict | None) -> dict[str, dict]:
    """The followed subscriptions in `polar_state` (personal | pro | max), without the `orphans` list."""
    return {k: dict(v) for k, v in (polar_state or {}).items() if k in FOLLOWED_KEYS and isinstance(v, dict)}


def orphan_ids(polar_state: dict | None) -> list[str]:
    """Polar subscriptions we dropped but couldn't cancel (`polar_state["orphans"]`)."""
    raw = (polar_state or {}).get(ORPHANS)
    return [str(v) for v in raw if isinstance(v, str)] if isinstance(raw, list) else []


def with_orphans(state: dict, orphans: list[str]) -> dict:
    out = dict(state)
    if orphans:
        out[ORPHANS] = list(dict.fromkeys(orphans))
    return out


def live(entry: dict, now: datetime | None) -> bool:
    """A followed subscription still running: active / past_due, or canceled with no end or an end ahead."""
    if entry.get("status") in ("active", "past_due"):
        return True
    if entry.get("status") != "canceled":
        return False
    end = parse_time(entry.get("period_end"))
    return end is None or now is None or end > now


def derive(row: AASubscription, first: bool = False, now: datetime | None = None) -> None:
    """The row's plan, status, period and seats from the followed subscriptions: the best status (active > past_due
    > canceled) and seats per level. The page cycle belongs to the subscription that was followed first (`anchor`):
    its Polar period is the row's while it lives, and `cycle_anchor` is set from it only then. When it ends while
    another level lives, nothing takes its place: the period start is cleared and `compute.cycle_window` keeps
    stepping monthly from the unchanged `cycle_anchor` (no free refill), so buying or cancelling another seat level
    never moves the cycle. When everything followed is cancelled, the latest period end decides when the plan stops
    (`compute.lapse_reason`). Nothing followed = lapsed. A live Polar subscription (active, past due, or cancelled
    but not yet ended) ends any notice after a move off Custom (`pending_change`): the paid plan applies at once,
    and `custom_limits` go inert because the status is no longer custom. Nothing else ends Custom: with no live
    entry a custom row keeps its status, plan and period (a late revoke of an old plan can't lapse it)."""
    state = followed(row.polar_state)
    row.polar_subscription_ids = {k: v["id"] for k, v in state.items()}
    running = any(live(v, now) for v in state.values())
    if running:
        row.pending_change = None
    elif row.status == "custom":
        return  # only a running Polar plan ends Custom; a late event for an ended one changes nothing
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
        row.polar_state = with_orphans(state, orphan_ids(row.polar_state))  # `state` is a copy: store the mark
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
    if not polar_client.firm_allowed(firm_id):  # sandbox in production: only the listed test firms
        logger.info("polar.sandbox_not_allowed firm=%s", firm_id)
        raise Unapplied("sandbox_not_allowed")
    return owner


async def _bind_and_lock(db: AsyncSession, owner: User) -> None:
    await bind_session_user(db, str(owner.id), str(owner.id))
    await db.refresh(owner, with_for_update=True)


async def _subscription_row(db: AsyncSession, firm_id: uuid.UUID) -> AASubscription | None:
    return (await db.execute(select(AASubscription).where(AASubscription.enterprise_id == firm_id)
                             .with_for_update().execution_options(populate_existing=True))).scalar_one_or_none()


async def _subscription_event(db: AsyncSession, event: dict, client: PolarClient, now: datetime,
                              orphans: list) -> str:
    sub_id = (event.get("data") or {}).get("id")
    if not isinstance(sub_id, str) or not sub_id:
        raise Unapplied("bad_event")
    fresh = await client.get_subscription(sub_id)
    owner = await _firm_owner(db, (fresh.get("customer") or {}).get("external_id"))
    products = product_map(await _plans(db))
    if products.get(str(fresh.get("product_id"))) is None:
        raise Unapplied("unknown_product")
    await _bind_and_lock(db, owner)
    # Read again now that it is our turn: a plan change holds the lock through several Polar calls, and the first
    # read may be from the middle of it (Company with one of its seats paid).
    fresh = await client.get_subscription(sub_id)
    product = products.get(str(fresh.get("product_id")))
    if product is None or product.key == "pack":
        raise Unapplied("unknown_product")
    status = map_status(str(event.get("type")), fresh)
    if status is None:
        logger.info("polar.not_yet firm=%s subscription=%s", owner.id, sub_id)
        return "not_yet"
    modified = parse_time(fresh.get("modified_at")) or parse_time(event.get("timestamp")) or now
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
    known = orphan_ids(row.polar_state)
    if sub_id in known and not still_billing(fresh):  # cancelled at last (by us later, or in the portal)
        row.polar_state = with_orphans(followed(row.polar_state), [i for i in known if i != sub_id])
        logger.info("polar.orphan_cleared firm=%s subscription=%s", owner.id, sub_id)
    window = None if created else compute.cycle_window(allowance.sub_view(row), now)
    held = next((v for v in followed(row.polar_state).values() if v.get("id") == sub_id and v.get("anchor")), None)
    dropped: list[str] = []
    outcome = apply_state(row, sub_id, fresh, product, status, modified, now, dropped)
    if outcome == "superseded" and still_billing(fresh):
        dropped.append(sub_id)
    if dropped:  # stored in this transaction, so a crash before the cancel can't lose them
        row.polar_state = with_orphans(followed(row.polar_state), orphan_ids(row.polar_state) + dropped)
        logger.info("polar.orphan_candidates firm=%s count=%d", owner.id, len(dropped))
    if orphan_ids(row.polar_state):
        orphans.append((owner.id, bool(dropped)))
    if has_credit(fresh) and still_billing(fresh):
        # An upgrade that died after its charge: left on, Polar would take the credit off every renewal. (While an
        # upgrade runs it holds the owner lock, so this waits for it.)
        try:
            await client.set_discount(sub_id, None)
        except PolarRejected as e:
            logger.error("polar.credit_not_cleared firm=%s subscription=%s status=%s", owner.id, sub_id, e.status)
    start = row.current_period_start
    if outcome == "applied" and window and held and start and _restarts(held, start):
        carried = await allowance.carry_used(db, owner.id, window, start)
        logger.info("polar.cycle_restarted firm=%s carried_pages=%d", owner.id, carried)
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
    if product is None:
        # Not one of our products: possibly a page pack paid under a product id `plans` no longer lists. Kept as an
        # error (Platform admin → Plans "Billing events with errors") so paid pages aren't lost unseen.
        raise Unapplied("unknown_product")
    if product.key != "pack":
        if order.get("billing_reason") == "subscription_cycle":
            return await _renewal_paid(db, order)
        return "ignored"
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


async def _renewal_paid(db: AsyncSession, order: dict) -> str:
    """The renewal is paid: the plan may be changed again (`renewing`)."""
    owner = await _firm_owner(db, (order.get("customer") or {}).get("external_id"))
    await _bind_and_lock(db, owner)
    row = await _subscription_row(db, owner.id)
    state = followed(row.polar_state) if row is not None else {}
    entry = next((v for v in state.values() if v.get("id") == order.get("subscription_id")), None)
    if entry is None or not entry.get("unpaid_since"):
        return "ignored"
    entry["unpaid_since"] = None
    row.polar_state = with_orphans(state, orphan_ids(row.polar_state))
    await db.flush()
    logger.info("polar.renewal_paid firm=%s subscription=%s", owner.id, entry["id"])
    return "applied"


async def _order_refunded(db: AsyncSession, event: dict, client: PolarClient, now: datetime) -> str:
    order = event.get("data") or {}
    order_id = order.get("id")
    if not isinstance(order_id, str) or not order_id or len(order_id) > 90:
        raise Unapplied("bad_event")
    if order.get("status") != "refunded":
        return "partial_refund"  # goodwill: the plan / pages stay
    if order.get("subscription_id"):
        return await _subscription_refunded(db, order, client)
    return await _pack_refunded(db, order, order_id, now)


async def _subscription_refunded(db: AsyncSession, order: dict, client: PolarClient) -> str:
    """Revoke the subscription whose current period was refunded in full. No row is written and no lock is held:
    Polar answers with `subscription.revoked`, which lapses the plan like any other end."""
    reason = order.get("billing_reason")
    if reason not in PERIOD_ORDERS and reason != "subscription_update":
        return "ignored"
    created = parse_time(order.get("created_at"))
    if created is None:
        raise Unapplied("bad_event")
    sub_id = str(order["subscription_id"])
    fresh = await client.get_subscription(sub_id)
    owner = await _firm_owner(db, (fresh.get("customer") or {}).get("external_id"))
    product = product_map(await _plans(db)).get(str(fresh.get("product_id")))
    if product is None or product.key == "pack":
        raise Unapplied("unknown_product")
    if fresh.get("ended_at"):
        return "already_ended"
    start = parse_time(fresh.get("current_period_start"))
    if start is not None and created < start - ORDER_SLACK:
        return "earlier_period"  # an old payment refunded: this period is still paid for
    if reason == "subscription_update" and (start is None or not start - UPGRADE_SLACK <= created <= start
                                            + timedelta(minutes=5)):
        return "ignored"  # prorated seats, or the first of a Company upgrade's two charges
    if start is not None and created < start - UPGRADE_SLACK and order.get("product_id") != fresh.get("product_id"):
        return "earlier_plan"  # the plan before today's upgrade
    await client.revoke(sub_id)
    logger.info("polar.refund_revoked firm=%s subscription=%s", owner.id, sub_id)
    return "revoked"


async def _pack_refunded(db: AsyncSession, order: dict, order_id: str, now: datetime) -> str:
    """Take a refunded pack's pages back, down to 0 (pages already read are not owed), once per order."""
    product = product_map(await _plans(db)).get(str(order.get("product_id")))
    if product is None or product.key != "pack":
        raise Unapplied("unknown_product")
    owner = await _firm_owner(db, (order.get("customer") or {}).get("external_id"))
    await _bind_and_lock(db, owner)  # the owner row first, then the pool (plans.allowance lock order)
    refund_id = f"refund:{order_id}"
    seen = (await db.execute(select(AAPagePoolEntry.id).where(
        AAPagePoolEntry.enterprise_id == owner.id, AAPagePoolEntry.order_id == refund_id))).scalar_one_or_none()
    if seen is not None:
        return "duplicate_order"
    bought = (await db.execute(select(AAPagePoolEntry.pages).where(
        AAPagePoolEntry.enterprise_id == owner.id, AAPagePoolEntry.order_id == order_id))).scalar_one_or_none()
    if bought is None:  # refunded before its `order.paid` arrived: hold the order id so that adds nothing
        refund_id, bought = order_id, 0
    pool = (await db.execute(select(AAPagePool).where(AAPagePool.enterprise_id == owner.id)
                             .with_for_update().execution_options(populate_existing=True))).scalar_one_or_none()
    pages = min(bought, max(pool.pages or 0, 0)) if pool is not None else 0
    if pages:
        pool.pages -= pages
    db.add(AAPagePoolEntry(id=uuid.uuid4(), enterprise_id=owner.id, pages=-pages, reason="refund",
                           order_id=refund_id, created_by=None, created_at=now))
    audit.record(db, ent=owner.id, company_id=None, user=SYSTEM, entity="subscription", entity_id=order_id,
                 action="page_pack_refund", before={"pages": None}, after={"pages": -pages}, label="Page pack",
                 always=True)
    await db.flush()
    logger.info("polar.page_pack_refund firm=%s order=%s pages=%d", owner.id, order_id, pages)
    return "applied"


async def handle(db: AsyncSession, event: dict, client: PolarClient, now: datetime,
                 orphans: list | None = None) -> str:
    """Apply one verified event; the caller commits. Raises `Unapplied` for events naming nothing of ours.
    `orphans` collects (firm id, new candidates?) for firms with stored orphans to cancel after the commit
    (`cancel_orphans`)."""
    etype = event.get("type")
    if etype in SUBSCRIPTION_EVENTS:
        return await _subscription_event(db, event, client, now, orphans if orphans is not None else [])
    if etype == "order.paid":
        return await _order_paid(db, event, now)
    if etype == "order.refunded":
        return await _order_refunded(db, event, client, now)
    return "ignored"


async def _locked_row(db: AsyncSession, firm_id: uuid.UUID) -> AASubscription | None:
    owner = (await db.execute(select(User).where(User.id == firm_id))).scalar_one_or_none()
    if owner is None:
        return None
    await _bind_and_lock(db, owner)
    return await _subscription_row(db, firm_id)


async def _forget_orphans(session_factory, firm_id: uuid.UUID, ids: set[str]) -> None:
    """Remove `ids` from the firm's stored orphans (owner row lock first, short transaction)."""
    async with session_factory() as db:
        row = await _locked_row(db, firm_id)
        if row is not None:
            row.polar_state = with_orphans(followed(row.polar_state),
                                           [i for i in orphan_ids(row.polar_state) if i not in ids])
            await db.flush()
        await db.commit()


async def cancel_orphans(client: PolarClient, firms: list, session_factory) -> None:
    """Cancel, at their period end, the Polar subscriptions stored in each firm's `polar_state["orphans"]` (written
    by the apply that dropped or superseded them). Runs after the webhook's response, holding no lock during the
    Polar calls, and is resumable: the ids stay stored until done (the next status read or event retries).

    Per firm: re-read the row (bound, owner row locked, short transaction) and forget any id the row follows again;
    then per id GET Polar's state and PATCH `cancel_at_period_end` only if it still bills. An id is forgotten once
    cancelled or seen not billing; a failure keeps it (the Plans page tells the owner to cancel it in the portal)."""
    for firm_id in dict.fromkeys(firms):
        async with session_factory() as db:
            row = await _locked_row(db, firm_id)
            if row is None:
                await db.commit()
                continue
            follow_ids = {v["id"] for v in followed(row.polar_state).values()}
            stored = orphan_ids(row.polar_state)
            pending = [i for i in stored if i not in follow_ids]
            if pending != stored:
                logger.info("polar.orphan_followed firm=%s count=%d", firm_id, len(stored) - len(pending))
                row.polar_state = with_orphans(followed(row.polar_state), pending)
                await db.flush()
            await db.commit()
        done: set[str] = set()
        for sub_id in pending:
            ok = True
            try:
                if still_billing(await client.get_subscription(sub_id)):
                    await client.cancel_at_period_end(sub_id, True)
                done.add(sub_id)
            except PolarRejected as e:
                ok = e.status == 404  # Polar has no such subscription: nothing bills
                if ok:
                    done.add(sub_id)
            except PolarUnavailable:
                ok = False
            logger.info("polar.orphan_cancel sub=%s ok=%s", sub_id, ok)
        if done:
            await _forget_orphans(session_factory, firm_id, done)
