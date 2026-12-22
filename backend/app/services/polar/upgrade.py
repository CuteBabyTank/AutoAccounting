"""Upgrades: one Polar subscription moved to a higher plan, charged today, billed from today on, less the unused time
of the plan it replaces.

Polar's `reset` proration charges the full new price now and restarts the billing date, but gives no credit for the
unused time, so the credit goes along as a one-time discount. Checked in the sandbox (2026-12-23):
- a discount sent with the `reset` product change comes off that charge, and `amount` is the price less the discount;
- Polar then keeps taking it off every renewal although it is a `once` discount, so it MUST be cleared after the
  charge (`clear_credit`; the webhook clears one left behind by a crash);
- the product and the seat count can't change in one request, so a move to Company is two charges: one seat, then
  all the seats less the seat just paid;
- a subscription set to cancel refuses changes, so the cancel is lifted first and put back if the upgrade fails.
A discount the subscription already had is dropped (it has one discount slot)."""

from __future__ import annotations

import logging
from datetime import datetime, timedelta

from app.services.polar.apply import parse_time
from app.services.polar.client import CREDIT_KEY, PolarClient, PolarRejected, PolarUnavailable, has_credit

logger = logging.getLogger(__name__)

RANK = {"pro": 1, "max": 2, "company": 3}
MIN_CHARGE_CENTS = 100  # card networks refuse near-zero charges


class SeatsUnpaid(Exception):
    """Company started with one seat, but the charge for the other seats failed. `credit` cents of the unused time
    weren't used: Polar has nowhere to keep them, so the owner is told and the audit log holds the amount. None when
    Polar never said whether the charge went through: no credit is promised until someone checks in Polar."""

    def __init__(self, credit: int | None) -> None:
        super().__init__(credit)
        self.credit = credit


def is_upgrade(plan: str, interval: str | None, new_plan: str, new_interval: str, level: str | None = None,
               new_level: str | None = None) -> bool:
    """A higher plan, Company from Pro to Max seats, or from monthly to yearly on the same kind of plan (more is due,
    so it is paid today and the next credit rests on money already collected)."""
    if (plan == "company") == (new_plan == "company") and interval == "month" and new_interval == "year":
        return True
    if plan == new_plan:
        return RANK.get(new_level or "", 0) > RANK.get(level or "", 0)
    return RANK.get(new_plan, 0) > RANK.get(plan, 0)


def rest_of_period(fresh: dict, cents: int, now: datetime) -> int:
    """`cents` a period, for the part of the current one still ahead (what Polar charges for a seat added now)."""
    start, end = parse_time(fresh.get("current_period_start")), parse_time(fresh.get("current_period_end"))
    if start is None or end is None or end <= start:
        return cents
    left = min(max((end - now).total_seconds(), 0), (end - start).total_seconds())
    return round(cents * left / (end - start).total_seconds())


def paid_value(fresh: dict) -> int:
    """What the current period is worth in cents. Polar's `amount` is already less any discount; an upgrade credit of
    ours still attached is added back (the firm paid that part with its previous plan)."""
    amount = fresh.get("amount")
    if not isinstance(amount, int) or isinstance(amount, bool) or fresh.get("currency") != "usd":
        return 0
    if has_credit(fresh):
        amount += int((fresh["discount"].get("amounts") or {}).get("usd") or 0)
    return max(amount, 0)


def unused_credit(fresh: dict, now: datetime) -> int:
    """Cents for the part of the current period still ahead, to the second (15 of 30 days left of $25 = $12.50).
    Nothing for a period that isn't paid (past due) or a subscription that ended."""
    start, end = parse_time(fresh.get("current_period_start")), parse_time(fresh.get("current_period_end"))
    if fresh.get("status") != "active" or fresh.get("ended_at") or start is None or end is None or end <= start:
        return 0
    left = min(max((end - now).total_seconds(), 0), (end - start).total_seconds())
    return int(paid_value(fresh) * left / (end - start).total_seconds())


def fits(credit: int, unit_cents: int, seats: int) -> bool:
    """Whether every charge of the upgrade stays at or above the smallest one a card takes."""
    return unit_cents * seats - credit >= MIN_CHARGE_CENTS * (2 if seats > 1 else 1)


async def run(c: PolarClient, fresh: dict, product_id: str, unit_cents: int, seats: int, credit: int,
              now: datetime) -> None:
    """Charge the upgrade. `PolarRejected` / `PolarUnavailable` before the plan moved (a declined card is Polar's
    402); `SeatsUnpaid` when only the first Company seat was paid. The caller holds the firm owner's row lock, so no
    webhook touches the discount in between."""
    sub_id = str(fresh["id"])
    expires = (now + timedelta(hours=1)).isoformat()

    async def discount(cents: int) -> str | None:
        return await c.create_credit(cents, product_id, expires, {CREDIT_KEY: "1"}) if cents > 0 else None

    first = min(credit, unit_cents - MIN_CHARGE_CENTS)
    first_id = await discount(first)
    # Made before anything is charged, so a failure here costs nothing.
    rest_id = await discount(unit_cents + credit - first) if seats > 1 else None
    cancelling = bool(fresh.get("cancel_at_period_end"))
    if cancelling:
        await c.cancel_at_period_end(sub_id, False)
    try:
        await c.upgrade_product(sub_id, product_id, first_id)
    except PolarUnavailable as e:
        if not await went_through(c, sub_id, e, "product_id", product_id):
            if cancelling:
                await _quietly(c.cancel_at_period_end(sub_id, True), "recancel", sub_id)
            raise
    try:
        if seats > 1:
            try:
                await c.set_discount(sub_id, rest_id)
            except PolarUnavailable as e:  # no charge was tried yet
                raise _unpaid(sub_id, seats, credit - first) from e
            try:
                await c.reset_seats(sub_id, seats)
            except PolarUnavailable as e:
                if not await went_through(c, sub_id, e, "seats", seats):
                    refused = isinstance(e, PolarRejected)
                    raise _unpaid(sub_id, seats, credit - first if refused else None) from e
    finally:
        await _quietly(c.set_discount(sub_id, None), "clear_credit", sub_id)


def _unpaid(sub_id: str, seats: int, credit: int | None) -> SeatsUnpaid:
    logger.error("polar.upgrade_seats_unpaid sub=%s seats=%d unused_credit=%s", sub_id, seats,
                 "unconfirmed" if credit is None else credit)
    return SeatsUnpaid(credit)


async def went_through(c: PolarClient, sub_id: str, error: PolarUnavailable, field: str, wanted) -> bool:
    """After a charge that failed without a refusal (a timeout, a 5xx): whether Polar made the change anyway."""
    if isinstance(error, PolarRejected):
        return False
    try:
        done = (await c.get_subscription(sub_id)).get(field) == wanted
    except PolarUnavailable:
        done = False
    logger.warning("polar.upgrade_unclear sub=%s field=%s applied=%s", sub_id, field, done)
    return done


async def _quietly(call, what: str, sub_id: str) -> None:
    try:
        await call
    except PolarUnavailable as e:
        logger.error("polar.upgrade_cleanup_failed what=%s sub=%s status=%s", what, sub_id, e.status)
