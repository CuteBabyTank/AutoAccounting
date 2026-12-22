"""Plans and billing for the firm's own AutoAccounting subscription (mounted at /api/billing), and Polar's webhook
(`webhook_router`, mounted at /api/polar).

Outside /api/accounting, so no feature gate. `POST /trial` starts a free 30-day trial in a new own space; it opens
together with "Start your own space" behind `SELF_SERVE_SPACES` (404 while that is off).

Polar routes (checkout, seats, change, portal, pack) are for the owner of the current space only (403 otherwise);
with no `POLAR_ACCESS_TOKEN` (or no product ids yet) they answer 503 "Billing isn't set up yet", and Polar trouble is
502 "Billing is unavailable right now". `GET /status` is for any member. The app owns who sits in a seat; Polar only
holds the counts, and the subscription row changes only when Polar's webhook says so.

The webhook stores the event id first (its own transaction; a repeat id answers 200 without applying, unless it
never finished: see `claim_event`), then applies it (`services.polar.apply`). Only a finished event answers 200: an apply failure is kept on the event row
and answers 503, as does a repeat that another delivery is still applying, and a failure to store the event is a 500
(Polar retries all of these).
"""

import asyncio
import logging
import uuid
from datetime import datetime, timedelta, timezone
from typing import Literal

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Request
from pydantic import BaseModel, Field
from sqlalchemy import func, or_, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.exc import DBAPIError, IntegrityError, OperationalError
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.database import async_session
from app.dependencies import get_current_user, get_db
from app.edge import client_ip
from app.models.accounting import AAAssistantUsage, AASubscription
from app.models.plans import Plan, PolarEvent
from app.models.user import User, UserRole
from app.routers.accounting_scope import MANAGER_ROLES, scope_for
from app.routers.spaces import open_own_space
from app.schemas.auth import TokenResponse
from app.services import memberships
from app.services.accounting import audit
from app.services.accounting.assistant import usage as casper_usage
from app.services.plans import allowance, trials
from app.services.plans.compute import below_min_seats, only_level, plan_state, used_pct
from app.services.polar import apply as polar_apply
from app.services.polar import client as polar_client
from app.services.polar import upgrade as polar_upgrade
from app.services.polar import webhook as polar_webhook
from app.services.polar.client import PolarRejected, PolarUnavailable

logger = logging.getLogger("auth.audit")
billing_log = logging.getLogger("billing")
router = APIRouter()
webhook_router = APIRouter()

NOT_SET_UP = "Billing isn't set up yet"
UNAVAILABLE = "Billing is unavailable right now"
PLANS_PATH = "/accounting/plans"


def _refuse(code: str) -> HTTPException:
    return HTTPException(409, {"code": code, "message": trials.MESSAGES[code]})


@router.post("/trial", status_code=201, response_model=TokenResponse)
async def start_trial(request: Request, user: User = Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    if not settings.self_serve_spaces:
        raise HTTPException(404, "Not found")
    if user.email_verified_at is None:
        raise _refuse("unverified")
    # The future firm owner's row first (as every plan write), so one person's double click runs one at a time.
    await db.execute(select(User.id).where(User.id == user.id).with_for_update())
    if user.role == UserRole.ADMIN or await memberships.membership_or_none(db, user.id, user.id, lock=True):
        raise _refuse("already_owner")
    now = datetime.now(timezone.utc)
    ip = client_ip(request.headers, request.client.host if request.client else None, settings.origin_secret)
    code = await trials.can_start(user.email, ip, db, now)
    if code:
        logger.info("trial.refused user=%s reason=%s", user.id, code)
        raise _refuse(code)
    db.add(trials.claim(user.id, user.email, ip, now))
    try:
        await db.flush()  # the unique address: a second account racing for the same address loses here
    except IntegrityError:
        await db.rollback()
        raise _refuse("trial_used")

    async def subscription() -> None:
        # Checked bound to the new space (RLS shows the firm's rows only there). A former owner's firm keeps its
        # subscription row: no trial for it, and nothing is written (claim and space roll back).
        if await trials.add_trial(db, user.id, user, now, label=user.email) is None:
            raise _refuse("already_owner")

    try:
        response = await open_own_space(db, user, also=subscription)
    except HTTPException:
        await db.rollback()
        logger.info("trial.refused user=%s reason=has_subscription", user.id)
        raise
    logger.info("trial.started user=%s", user.id)
    return response


# --- Polar: owner routes -----------------------------------------------------------------------------------------

def _owner_firm(user: User) -> uuid.UUID:
    """The current space's firm id when the caller owns it; 403 for anyone else (managers, employees, the admin)."""
    if user.role != UserRole.ENTERPRISE or scope_for(user) != user.id:
        raise HTTPException(403, "Only the firm owner can change the plan")
    return user.id


def _client(firm: uuid.UUID) -> polar_client.PolarClient:
    """503 "Billing isn't set up yet" without a token, and for firms outside `POLAR_SANDBOX_FIRMS` while the sandbox
    runs in production."""
    if not polar_client.configured_for(firm):
        raise HTTPException(503, NOT_SET_UP)
    return polar_client.get_client()


def _conflict(code: str, message: str) -> HTTPException:
    return HTTPException(409, {"code": code, "message": message})


def _invalid(code: str, message: str) -> HTTPException:
    return HTTPException(422, {"code": code, "message": message})


def _unavailable(e: PolarUnavailable, firm: uuid.UUID, action: str) -> HTTPException:
    billing_log.warning("polar.call_failed firm=%s action=%s error=%s", firm, action, type(e).__name__)
    return HTTPException(502, UNAVAILABLE)


async def _plans(db: AsyncSession) -> dict[str, Plan]:
    return {p.key: p for p in (await db.execute(select(Plan))).scalars().all()}


def product_id(plan: Plan | None, interval: str | None, level: str | None = None) -> str:
    """The plan's Polar product id (`polar_product_ids`); 503 until `scripts.polar_setup` has written it."""
    ids = (plan.polar_product_ids if plan else None) or {}
    if level:
        ids = ids.get(level) or {}
    found = ids.get(interval or "once")
    if not isinstance(found, str) or not found:
        raise HTTPException(503, NOT_SET_UP)
    return found


async def _subscription(db: AsyncSession, firm: uuid.UUID) -> AASubscription | None:
    return (await db.execute(select(AASubscription).where(AASubscription.enterprise_id == firm)
                             .execution_options(populate_existing=True))).scalar_one_or_none()


def _success_url() -> str:
    return f"{settings.public_app_url}{PLANS_PATH}?checkout={{CHECKOUT_ID}}"


def _return_url() -> str:
    return f"{settings.public_app_url}{PLANS_PATH}"


def _paid(row: AASubscription | None, now: datetime) -> bool:
    """A Polar plan is live: active, past due, or cancelled but still running to its period end."""
    if row is None or not row.polar_subscription_ids:
        return False
    if row.status in ("active", "past_due"):
        return True
    end = row.current_period_end
    return row.status == "canceled" and end is not None and (end if end.tzinfo else end.replace(
        tzinfo=timezone.utc)) > now


def _audit(db: AsyncSession, user: User, row: AASubscription | None, action: str, after: dict) -> None:
    audit.record(db, ent=user.id, company_id=None, user=user, entity="subscription",
                 entity_id=row.id if row is not None else user.id, action=action, before={}, after=after,
                 always=True)


class SeatCounts(BaseModel):
    pro: int = Field(0, ge=0, le=10000)
    max: int = Field(0, ge=0, le=10000)


class CheckoutIn(BaseModel):
    plan: Literal["pro", "max", "company"]
    interval: Literal["month", "year"]
    seats: SeatCounts | None = None


class SeatsIn(BaseModel):
    level: Literal["pro", "max"]
    add: int | None = Field(None, ge=1, le=1000)
    remove: int | None = Field(None, ge=1, le=1000)
    charge_cents: int | None = Field(None, ge=0)  # adding: today's charge as the owner confirmed it


class ChangeIn(BaseModel):
    plan: Literal["pro", "max", "company"]
    interval: Literal["month", "year"]
    seats: SeatCounts | None = None  # moving up to Company
    level: Literal["pro", "max"] | None = None  # on Company: the kind of seat to have (none = as it is)
    charge_cents: int | None = Field(None, ge=0)  # an upgrade: today's charge as the owner confirmed it


def _company_order(plan: Plan | None, interval: str, seats: SeatCounts, people: int) -> tuple[str, int, str]:
    """(product id, seats, level) for a new Company plan; 422 when the seats don't fit the plan or the people. One
    seat level per firm: a second level would be a second Polar subscription."""
    if seats.pro and seats.max:
        raise _invalid("one_level", "Choose Pro seats or Max seats, not both.")
    level = "max" if seats.max else "pro"
    count = seats.pro + seats.max
    need = max(plan.min_seats if plan else 2, 1)
    if count < need:
        raise _invalid("min_seats", f"Company needs at least {need} seats.")
    if count < people:
        raise _invalid("seats_short", f"Company needs a seat for each of your {people} people.")
    return product_id(plan, interval, level), count, level


@router.post("/checkout")
async def checkout(body: CheckoutIn, user: User = Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    """A Polar checkout for a new plan."""
    firm = _owner_firm(user)
    c = _client(firm)
    plans = await _plans(db)
    row = await _subscription(db, firm)
    if _paid(row, datetime.now(timezone.utc)):
        raise _conflict("has_plan", "You already have a plan. Change it on the Plans page.")
    people = len(await allowance.seat_levels(db, firm))
    plan = plans.get(body.plan)
    if body.plan == "company":
        pid, seat_count, level = _company_order(plan, body.interval, body.seats or SeatCounts(), people)
        products = [pid]
        meta = {"firm_id": str(firm), "plan_key": "company", "level": level}
    else:
        if people > 1:
            raise _invalid("has_members", f"Your space has {people} people. Choose Company to keep them.")
        products, seat_count = [product_id(plan, body.interval)], None
        meta = {"firm_id": str(firm), "plan_key": body.plan}
    try:
        url = await c.create_checkout(products, str(firm), meta, _success_url(), seat_count, user.email or None)
    except PolarUnavailable as e:
        raise _unavailable(e, firm, "checkout") from None
    billing_log.info("polar.checkout firm=%s plan=%s interval=%s seats=%s", firm, body.plan, body.interval,
                     seat_count)
    return {"url": url}


@router.post("/seats")
async def change_seats(body: SeatsIn, user: User = Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    """Add or remove Company seats of the level the firm has (409 `one_level` for the other one). Added seats are
    charged now for the days left: the first call answers `{confirm: {charge_cents}}` and charges nothing until the
    owner sends that `charge_cents` back."""
    firm = _owner_firm(user)
    if (body.add is None) == (body.remove is None):
        raise _invalid("add_or_remove", "Add or remove seats, one at a time.")
    c = _client(firm)
    # The firm owner's row first (as every plan write): two seat changes at once run one after the other.
    await db.execute(select(User.id).where(User.id == firm).with_for_update())
    plans = await _plans(db)
    row = await _subscription(db, firm)
    if row is None or row.plan_key != "company" or row.status not in ("active", "past_due", "canceled"):
        raise _conflict("not_company", "Seats are part of the Company plan.")
    sub_id = (row.polar_subscription_ids or {}).get(body.level)
    try:
        if body.add is not None:
            if not sub_id:
                raise _conflict("one_level", "Your firm has one kind of seat. Add more of the same kind.")
            fresh = await _changeable(c, row, sub_id)
            if fresh.get("cancel_at_period_end"):
                raise _conflict("cancelling", "Your plan is set to end. Resume it in Manage billing first.")
            seats = _seat_count(fresh) + body.add
            unit = ((plans["company"].seat_levels or {}).get(body.level) or {}).get(f"price_{row.interval}_cents")
            if not unit:
                raise HTTPException(503, NOT_SET_UP)
            charge = polar_upgrade.rest_of_period(fresh, unit * body.add, datetime.now(timezone.utc))
            if body.charge_cents is None or charge - body.charge_cents > CONFIRM_DRIFT_CENTS:
                return {"confirm": {"charge_cents": charge}}
            try:  # cards refuse near-zero charges: those go on the next bill
                await c.update_seats(sub_id, seats, charge_now=charge >= polar_upgrade.MIN_CHARGE_CENTS)
            except PolarUnavailable as e:
                if isinstance(e, PolarRejected) and e.status == 402:
                    raise _declined() from None
                if not await polar_upgrade.went_through(c, sub_id, e, "seats", seats):
                    raise
            _record_seats(row, body.level, seats)
            action = "seats_add"
        else:
            if not sub_id:
                raise _conflict("no_seats", f"There are no {body.level.capitalize()} seats to remove.")
            seats = _seat_count(await _changeable(c, row, sub_id)) - body.remove
            levels = await allowance.seat_levels(db, firm)
            only = set(row.seats or {}) == {body.level}  # then everyone sits on it (`compute.only_level`)
            occupied = sum(1 for lvl in levels.values() if only or (lvl or "pro") == body.level)
            if seats < occupied:
                raise _conflict("seats_in_use", f"{occupied} {body.level.capitalize()} seats are in use. Remove "
                                "someone or move them to another level first.")
            others = sum(int(v) for k, v in (row.seats or {}).items() if k != body.level)
            need = (plans["company"].min_seats if "company" in plans else 2)
            if seats + others < need:
                raise _conflict("min_seats", f"Company needs at least {need} seats.")
            if seats == 0:
                await c.cancel_at_period_end(sub_id, True)
            else:
                await c.update_seats(sub_id, seats)
                _record_seats(row, body.level, seats)
            action = "seats_remove"
    except PolarUnavailable as e:
        raise _unavailable(e, firm, "seats") from None
    _audit(db, user, row, action, {"level": body.level, "seats": seats})
    await db.commit()
    billing_log.info("polar.seats firm=%s level=%s seats=%d", firm, body.level, seats)
    return {"level": body.level, "seats": seats}


async def _changeable(c: polar_client.PolarClient, row: AASubscription, sub_id: str) -> dict:
    """Polar's state of the subscription; 409 while its renewal isn't paid yet (`apply.renewing`)."""
    fresh = await c.get_subscription(sub_id)
    entry = next((v for v in polar_apply.followed(row.polar_state).values() if v.get("id") == sub_id), {})
    if polar_apply.renewing(entry, fresh, datetime.now(timezone.utc)):
        raise _conflict("renewing", "Your plan just renewed and the payment is still going through. Try again in "
                        "about 20 minutes.")
    return fresh


def _declined() -> HTTPException:
    return _conflict("payment_failed", "Your card was declined, so your plan hasn't changed. In Manage billing, "
                     "add a new card and delete the old one, then try again.")


def _record_seats(row: AASubscription, level: str, seats: int) -> None:
    """Polar accepted a new seat count: write it now, so an invite right after sees the seat (the webhook later
    re-fetches Polar's state and overwrites this with Polar's truth). A cancel to 0 changes nothing here: the seats
    run to the period end."""
    row.seats = {**(row.seats or {}), level: seats}
    state = polar_apply.followed(row.polar_state)
    if level in state:
        state[level]["seats"] = seats
        row.polar_state = polar_apply.with_orphans(state, polar_apply.orphan_ids(row.polar_state))


def _seat_count(fresh: dict) -> int:
    value = fresh.get("seats")
    return value if isinstance(value, int) and not isinstance(value, bool) and value > 0 else 1


@router.post("/change")
async def change_plan(body: ChangeIn, user: User = Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    """Change a live plan. An upgrade (`upgrade.is_upgrade`) charges the card today, less the unused time of the
    current plan, and bills from today on; it answers `{confirm: {charge_cents, credit_cents}}` and charges nothing
    until the owner sends that `charge_cents` back. A downgrade waits for the end of the paid period (Polar's
    `next_period`), and asking for the current plan again drops it. Company can't become a personal plan while it runs (409)."""
    firm = _owner_firm(user)
    c = _client(firm)
    # The firm owner's row first (as every plan write): a double click upgrades once, and a webhook waits for the end.
    await db.execute(select(User.id).where(User.id == firm).with_for_update())
    plans = await _plans(db)
    row = await _subscription(db, firm)
    ids = (row.polar_subscription_ids if row else None) or {}
    if row is None or not ids or row.status not in ("active", "past_due", "canceled"):
        raise _conflict("no_subscription", "Choose a plan first.")
    current_company = row.plan_key == "company"
    level = next((lvl for lvl in ("pro", "max") if ids.get(lvl)), None) if current_company else None
    new_level = (body.level or level) if current_company else None
    if row.plan_key == body.plan and row.interval == body.interval and level == new_level:
        return await _keep_plan(c, db, user, firm, row)
    if current_company and body.plan != "company":
        people = len(await allowance.seat_levels(db, firm))
        if people > 1:
            raise _conflict("has_members", f"Your space has {people} people. Remove them before moving to a "
                            "personal plan.")
        raise _conflict("company_running", "Cancel Company in Manage billing first. You can choose a personal plan "
                        "when it ends.")
    if not current_company and not ids.get("personal"):
        raise _conflict("no_subscription", "Choose a plan first.")
    try:
        if current_company and (level is None or len(ids) > 1):  # a firm with both kinds of seat (none sold now)
            raise _conflict("two_levels", "Contact AutoAccounting to change this plan.")
        sub_id = ids[level or "personal"]
        fresh = await _changeable(c, row, sub_id)
        if polar_upgrade.is_upgrade(row.plan_key, row.interval, body.plan, body.interval, level, new_level):
            return await _upgrade(c, db, user, firm, row, plans, body, fresh, new_level)
        if row.cancel_at_period_end:  # Polar refuses, and a cancel shouldn't turn into renewals unasked
            raise _conflict("cancelling", "Your plan is set to end. Resume it in Manage billing first, or choose a "
                            "new plan when it ends.")
        pid = product_id(plans.get(body.plan), body.interval, new_level)
        _record_next(row, sub_id, polar_apply.scheduled(await c.schedule_product(sub_id, pid)))
    except PolarUnavailable as e:
        raise _unavailable(e, firm, "change") from None
    _audit(db, user, row, "change_request", {"plan_key": body.plan, "interval": body.interval,
                                             **({"level": new_level} if new_level else {})})
    await db.commit()
    billing_log.info("polar.change firm=%s plan=%s interval=%s level=%s", firm, body.plan, body.interval, new_level)
    return {"ok": True}


async def _keep_plan(c: polar_client.PolarClient, db: AsyncSession, user: User, firm: uuid.UUID,
                     row: AASubscription) -> dict:
    """Stay on the current plan: drop a scheduled downgrade, if there is one."""
    waiting = [v["id"] for v in polar_apply.followed(row.polar_state).values() if v.get("next")]
    if not waiting:
        return {"ok": True}
    try:
        for sub_id in waiting:
            await c.clear_scheduled(sub_id)
            _record_next(row, sub_id, None)
    except PolarUnavailable as e:
        raise _unavailable(e, firm, "keep_plan") from None
    _audit(db, user, row, "change_request", {"plan_key": row.plan_key, "interval": row.interval})
    await db.commit()
    billing_log.info("polar.keep_plan firm=%s plan=%s", firm, row.plan_key)
    return {"ok": True}


def _record_next(row: AASubscription, sub_id: str, change: dict | None) -> None:
    """Write a scheduled change (or none) on the followed subscription: no webhook would (`apply.scheduled`)."""
    state = polar_apply.followed(row.polar_state)
    for entry in state.values():
        if entry.get("id") == sub_id:
            entry["next"] = change
    row.polar_state = polar_apply.with_orphans(state, polar_apply.orphan_ids(row.polar_state))


def _scheduled(row: AASubscription | None, plans: dict[str, Plan]) -> dict | None:
    """The downgrade waiting for the end of the period, for the Plans page. A cancelled plan ends instead."""
    if row is None or row.cancel_at_period_end or row.status not in ("active", "past_due"):
        return None
    products = polar_apply.product_map(plans.values())
    for entry in polar_apply.followed(row.polar_state).values():
        change = entry.get("next") or {}
        product = products.get(str(change.get("product_id")))
        if product is not None:
            return {"plan_key": product.plan_key, "plan_name": plans[product.plan_key].name,
                    "interval": product.interval, "at": change.get("at"),
                    "level": product.key if product.plan_key == "company" else None}
    return None


CONFIRM_DRIFT_CENTS = 100  # the credit shrinks by the second: past this the owner confirms the new amount


async def _upgrade(c: polar_client.PolarClient, db: AsyncSession, user: User, firm: uuid.UUID, row: AASubscription,
                   plans: dict[str, Plan], body: ChangeIn, fresh: dict, level: str | None) -> dict:
    """Quote or run an upgrade (`polar.upgrade`). The credit comes from `fresh`, Polar's own state of the current
    plan; `level` is the kind of seat wanted by a firm already on Company."""
    now = datetime.now(timezone.utc)
    plan = plans.get(body.plan)
    seats = 1  # charged after the first one (`upgrade.run`): only a move up to Company changes the seat count
    if row.plan_key == "company":  # the seats stay, so it is one charge for all of them
        pid = product_id(plan, body.interval, level)
        unit = (((plan.seat_levels or {}).get(level) or {}).get(f"price_{body.interval}_cents") or 0) * _seat_count(fresh)
    elif body.plan == "company":
        people = len(await allowance.seat_levels(db, firm))
        pid, seats, level = _company_order(plan, body.interval, body.seats or SeatCounts(), people)
        unit = ((plan.seat_levels or {}).get(level) or {}).get(f"price_{body.interval}_cents")
    else:
        pid = product_id(plan, body.interval)
        unit = getattr(plan, f"price_{body.interval}_cents")
    if not unit:
        raise HTTPException(503, NOT_SET_UP)
    if fresh.get("product_id") == pid:
        return {"ok": True}  # already upgraded; the webhook is on its way
    credit = polar_upgrade.unused_credit(fresh, now)
    if not polar_upgrade.fits(credit, unit, seats):
        raise _conflict("credit_exceeds", "The unused time on your current plan is worth more than this one. Choose "
                        "yearly billing or more seats, or switch when your plan ends.")
    charge = unit * seats - credit
    if body.charge_cents is None or charge - body.charge_cents > CONFIRM_DRIFT_CENTS:
        return {"confirm": {"charge_cents": charge, "credit_cents": credit}}
    unpaid: dict = {}
    try:
        await polar_upgrade.run(c, fresh, pid, unit, seats, credit, now)
    except polar_upgrade.SeatsUnpaid as e:
        unpaid = {"seats_unpaid": True, "unused_credit_cents": e.credit}
    except PolarRejected as e:
        if e.status != 402:
            raise
        billing_log.info("polar.upgrade_declined firm=%s plan=%s", firm, body.plan)
        raise _declined() from None
    _audit(db, user, row, "change_request", {"plan_key": body.plan, "interval": body.interval,
                                             **({"level": level} if level else {}), "charge_cents": charge, "credit_cents": credit, **unpaid})
    await db.commit()
    billing_log.info("polar.upgrade firm=%s plan=%s interval=%s seats=%d credit=%d seats_unpaid=%s", firm, body.plan,
                     body.interval, seats, credit, bool(unpaid))
    return {"ok": True, **unpaid}


@router.get("/portal")
async def portal(user: User = Depends(get_current_user)):
    firm = _owner_firm(user)
    c = _client(firm)
    try:
        return {"url": await c.customer_portal(str(firm), _return_url())}
    except PolarUnavailable as e:
        raise _unavailable(e, firm, "portal") from None


@router.post("/pack")
async def buy_pack(user: User = Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    """A checkout for one page pack (500 pages into the firm's pool once Polar says the order is paid)."""
    firm = _owner_firm(user)
    c = _client(firm)
    plans = await _plans(db)
    try:
        url = await c.create_checkout([product_id(plans.get("pack"), None)], str(firm),
                                      {"firm_id": str(firm), "plan_key": "pack"}, _success_url(), None,
                                      user.email or None)
    except PolarUnavailable as e:
        raise _unavailable(e, firm, "pack") from None
    billing_log.info("polar.pack_checkout firm=%s", firm)
    return {"url": url}


def _iso(dt: datetime | None) -> str | None:
    return dt.isoformat() if dt else None


@router.get("/status")
async def status(user: User = Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    """The space's plan for any member; plan prices for the owner only."""
    firm = scope_for(user)
    owner = user.role == UserRole.ENTERPRISE and firm == user.id
    sub, plan = await allowance.load(db, firm)
    now = datetime.now(timezone.utc)
    plans = await _plans(db)
    out: dict = {
        "plan_key": sub.plan_key if sub else None,
        "plan_name": plans[sub.plan_key].name if sub and sub.plan_key in plans else None,
        "state": plan_state(sub, now),
        "status": sub.status if sub else None,
        "seats": dict(sub.seats or {}) if sub else {},
        "interval": sub.interval if sub else None,
        "period_end": _iso(sub.current_period_end) if sub else None,
        "trial_ends_at": _iso(sub.trial_ends_at) if sub else None,
        "cancel_at_period_end": bool(sub.cancel_at_period_end) if sub else False,
        "pending_change": sub.pending_change if sub else None,
        "billing_configured": polar_client.configured_for(firm),
        "is_owner": owner,
        "below_min_seats": bool(sub and plan and below_min_seats(sub, plan, now)),
        "min_seats": plan.min_seats if plan else None,
    }
    if owner:
        row = await _subscription(db, firm)
        out["scheduled"] = _scheduled(row, plans)
        out["orphans"] = len(polar_apply.orphan_ids(row.polar_state)) if row is not None else 0
        if out["orphans"] and polar_client.configured_for(firm) and orphan_kick_due(firm, now):
            spawn_orphan_cancels([firm])  # resumes cancels a lost task or a failed Polar call left behind
        out["prices"] = [
            {"key": p.key, "name": p.name, "kind": p.kind, "price_month_cents": p.price_month_cents,
             "price_year_cents": p.price_year_cents, "pages": p.pages, "casper_tokens": p.casper_tokens,
             "seat_levels": p.seat_levels, "min_seats": p.min_seats, "currency": "usd"}
            for p in sorted(plans.values(), key=lambda p: p.sort) if p.archived_at is None and (p.public or
                                                                                            p.key == "pack")]
    return out


# --- Usage --------------------------------------------------------------------------------------------------------

def _now() -> datetime:
    return datetime.now(timezone.utc)


async def _casper_used(db: AsyncSession, firm: uuid.UUID, day) -> dict[uuid.UUID, int]:
    """Each person's Casper tokens today in this firm (prompt + completion, cached input included in prompt)."""
    rows = (await db.execute(select(
        AAAssistantUsage.user_id,
        func.coalesce(func.sum(AAAssistantUsage.prompt_tokens + AAAssistantUsage.completion_tokens), 0),
    ).where(AAAssistantUsage.enterprise_id == firm, AAAssistantUsage.day == day)
        .group_by(AAAssistantUsage.user_id))).all()
    return {r[0]: int(r[1] or 0) for r in rows}


async def _names(db: AsyncSession, ids: list[uuid.UUID]) -> dict[uuid.UUID, str]:
    """Display names for people already known to be this firm's seats (`allowance.seat_levels`)."""
    if not ids:
        return {}
    rows = (await db.execute(select(User.id, User.nickname, User.email).where(User.id.in_(ids)))).all()
    return {r[0]: (r[1] or (r[2] or "").split("@")[0] or "Someone") for r in rows}


@router.get("/usage")
async def usage(user: User = Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    """The caller's pages this cycle and Casper today, the firm's page-pack pool, and for owners / managers every
    seat. A platform-admin space is never metered (`{"me": null}`)."""
    firm = scope_for(user)
    if not allowance.billed(await db.get(User, firm)):
        return {"me": None}
    now = _now()
    seats, casper, end, pool = await allowance.seat_usage(db, firm, now)
    tokens = await _casper_used(db, firm, now.astimezone(casper_usage.MANILA).date())
    mine = allowance.seat_of(user.id, firm, seats)
    page = seats[mine]
    out: dict = {
        "me": {
            "pages": {"used": page.used, "limit": page.limit, "pending": page.pending,
                      "used_pct": used_pct(page.used, page.limit),
                      "resets_at": end.astimezone(casper_usage.MANILA).isoformat()},
            "casper": {"used_pct": used_pct(tokens.get(user.id, 0), casper.get(mine, 0)),
                       "resets_at": casper_usage.next_midnight(now).isoformat()},
        },
        "pool": pool,
    }
    if user.role in MANAGER_ROLES:
        levels = await allowance.seat_levels(db, firm)
        only = only_level(*await allowance.load(db, firm), now)
        names = await _names(db, list(seats))
        out["seats"] = [
            {"user_id": str(p), "name": names.get(p, "Someone"), "level": only or levels.get(p, "pro"),
             "pages": {"used": s.used, "limit": s.limit, "used_pct": used_pct(s.used, s.limit)},
             "casper": {"used_pct": used_pct(tokens.get(p, 0), casper.get(p, 0))}}
            for p, s in seats.items()]
    return out


# --- Polar: webhook ----------------------------------------------------------------------------------------------

RECLAIM_AFTER = timedelta(minutes=10)
MAX_ATTEMPTS = 5          # a retryable failure on this claim (or later) gives up: 200, so Polar keeps the endpoint
ORPHAN_RETRY = timedelta(minutes=10)
CLAIMED, DUPLICATE, IN_PROGRESS = "claimed", "duplicate", "in_progress"
_RETRY_SQLSTATES = frozenset({"40001", "40P01"})  # serialization failure, deadlock


def stored_payload(event: dict) -> dict:
    """What `polar_apply.handle` reads from an event, and nothing else (no customer email, name or address): kept
    on the event row so the platform admin can replay it."""
    data = event.get("data") if isinstance(event.get("data"), dict) else {}
    keep = {k: data[k] for k in ("id", "product_id", "units", "seats", "quantity", "status", "subscription_id",
                                 "billing_reason", "created_at") if k in data}
    customer = data.get("customer")
    if isinstance(customer, dict) and "external_id" in customer:
        keep["customer"] = {"external_id": customer["external_id"]}
    return {"type": event.get("type"), "timestamp": event.get("timestamp"), "data": keep}


def classify(exc: Exception) -> tuple[str, bool]:
    """(error, retryable) for an apply failure. Retryable (503, Polar resends): Polar unavailable (transport, 5xx,
    429, 401, not JSON), database connection trouble, deadlocks and serialization failures. Everything else is
    permanent (recorded, 200): Polar refusing the request (`polar_<status>`), an integrity error or any other bug
    (`failed:<class>`)."""
    if isinstance(exc, PolarRejected):
        return f"polar_{exc.status}", False
    if isinstance(exc, PolarUnavailable):
        return "PolarUnavailable", True
    if isinstance(exc, IntegrityError):
        return "failed:IntegrityError", False
    if isinstance(exc, OperationalError):
        return type(exc).__name__, True
    if isinstance(exc, DBAPIError):
        code = getattr(exc.orig, "sqlstate", None) or getattr(exc.orig, "pgcode", None)
        if exc.connection_invalidated or code in _RETRY_SQLSTATES:
            return type(exc).__name__, True
    if isinstance(exc, (ConnectionError, TimeoutError)):
        return type(exc).__name__, True
    return f"failed:{type(exc).__name__}"[:100], False


async def claim_event(db: AsyncSession, event_id: str, event_type: str,
                      payload: dict | None = None) -> tuple[str, datetime | None, int]:
    """Claim the event id (no commit): (CLAIMED, token, attempts) when this delivery should apply it, else
    (DUPLICATE, None, n) for an event already processed, or (IN_PROGRESS, None, n) for one another delivery is
    applying right now. `attempts` counts claims (this one included).

    A repeat of an event that never finished is claimed again so the redelivery applies it: one whose apply failed
    (unprocessed with an error, e.g. Polar was down for the re-fetch), or one left unprocessed for `RECLAIM_AFTER`
    (the instance died mid-apply, or recording the outcome failed). The claim is one statement that sets
    `received_at` to the statement's clock: that value is the claim's token (`mark_finished` writes only while the
    row still carries it, so a slow instance can't overwrite whoever re-claimed after it) and restarts the stale
    check, so one claimant wins."""
    found = await db.execute(pg_insert(PolarEvent).values(id=event_id, type=event_type[:100], attempts=1,
                                                          payload=payload, received_at=func.clock_timestamp())
                             .on_conflict_do_nothing(index_elements=["id"])
                             .returning(PolarEvent.received_at, PolarEvent.attempts))
    got = found.one_or_none()
    if got is not None:
        return CLAIMED, got[0], int(got[1])
    again = await db.execute(update(PolarEvent).where(
        PolarEvent.id == event_id, PolarEvent.processed_at.is_(None),
        or_(PolarEvent.error.is_not(None), PolarEvent.received_at < func.now() - RECLAIM_AFTER),
    ).values(error=None, received_at=func.clock_timestamp(), attempts=PolarEvent.attempts + 1)
        .returning(PolarEvent.received_at, PolarEvent.attempts))
    got = again.one_or_none()
    if got is not None:
        return CLAIMED, got[0], int(got[1])
    row = (await db.execute(select(PolarEvent.processed_at, PolarEvent.attempts)
                            .where(PolarEvent.id == event_id))).one_or_none()
    attempts = int(row[1] or 0) if row else 0
    return (DUPLICATE if row is not None and row[0] is not None else IN_PROGRESS), None, attempts


async def store_event(event_id: str, event_type: str, payload: dict | None = None) -> tuple[str, datetime | None, int]:
    """`claim_event` in its own transaction."""
    async with async_session() as db:
        stored = await claim_event(db, event_id, event_type, payload)
        await db.commit()
    return stored


async def apply_event(event_id: str, event: dict, now: datetime, orphans: list | None = None) -> tuple[str | None, bool]:
    """(error, processed): apply under its own session. `Unapplied` events are processed with their code as the
    error. Other failures go through `classify`: permanent ones are processed with their error (logged at error
    level), retryable ones stay unprocessed (the route answers 503 so Polar resends, up to `MAX_ATTEMPTS`).
    `orphans` collects (firm id, new) pairs whose stored orphan subscriptions should be cancelled after the response
    (`run_orphan_cancels`)."""
    client = polar_client.get_client()
    async with async_session() as db:
        try:
            await polar_apply.handle(db, event, client, now, orphans=orphans)
            await db.commit()
        except polar_apply.Unapplied as e:
            await db.rollback()
            return e.code, True
        except Exception as e:  # noqa: BLE001 - classified and kept on the event row
            await db.rollback()
            error, retry = classify(e)
            if retry:
                billing_log.warning("polar.apply_retry event=%s type=%s error=%s", event_id, event.get("type"), error)
                return error[:100], False
            billing_log.error("polar.apply_permanent event=%s type=%s error=%s", event_id, event.get("type"), error,
                              exc_info=e)
            return error[:100], True
    return None, True


async def mark_finished(db: AsyncSession, event_id: str, token: datetime | None, error: str | None,
                        processed: bool, now: datetime) -> bool:
    """Record the outcome only while this attempt still owns the claim (`received_at` = its token)."""
    done = await db.execute(update(PolarEvent).where(PolarEvent.id == event_id, PolarEvent.received_at == token)
                            .values(processed_at=now if processed else None, error=error)
                            .returning(PolarEvent.id))
    return done.scalar_one_or_none() is not None


async def finish_event(event_id: str, token: datetime | None, error: str | None, processed: bool,
                       now: datetime) -> bool:
    async with async_session() as db:
        owned = await mark_finished(db, event_id, token, error, processed, now)
        await db.commit()
    if not owned:
        billing_log.warning("polar.finish_lost event=%s", event_id)  # someone re-claimed it: their outcome stands
    return owned


# Orphan cancels: run after the response, resumable (the ids live in polar_state["orphans"]). In-memory throttle,
# per instance: at most one attempt per firm per ORPHAN_RETRY unless the event added new candidates.
_orphan_kicks: dict[uuid.UUID, datetime] = {}
_orphan_tasks: set = set()


def orphan_kick_due(firm: uuid.UUID, now: datetime, force: bool = False) -> bool:
    last = _orphan_kicks.get(firm)
    if not force and last is not None and now - last < ORPHAN_RETRY:
        return False
    _orphan_kicks[firm] = now
    return True


def due_firms(orphans: list, now: datetime) -> list[uuid.UUID]:
    """The firms (from `apply_event`'s (firm id, new) pairs) whose cancels should run now."""
    out: list[uuid.UUID] = []
    for firm, new in orphans:
        if firm not in out and orphan_kick_due(firm, now, force=new):
            out.append(firm)
    return out


async def run_orphan_cancels(firms: list[uuid.UUID]) -> None:
    if not firms:
        return
    try:
        await polar_apply.cancel_orphans(polar_client.get_client(), firms, async_session)
    except Exception:  # noqa: BLE001 - the ids stay stored; the next status read or event tries again
        billing_log.exception("polar.orphan_cancel_failed firms=%d", len(firms))


def spawn_orphan_cancels(firms: list[uuid.UUID]) -> None:
    task = asyncio.create_task(run_orphan_cancels(firms))
    _orphan_tasks.add(task)
    task.add_done_callback(_orphan_tasks.discard)


@webhook_router.post("/webhook")
async def polar_webhook_route(request: Request, background: BackgroundTasks):
    """200 only when the event is done (applied, recorded as unappliable or permanently failed, a processed
    duplicate, or given up after `MAX_ATTEMPTS`); 503 when a retryable apply failed or another delivery is still
    applying it, so Polar sends it again later. Orphan cancels run after the response."""
    secret = settings.polar_webhook_secret
    if not secret:
        raise HTTPException(503, NOT_SET_UP)
    body = await request.body()
    now = datetime.now(timezone.utc)
    try:
        event = polar_webhook.verify(body, request.headers, secret, now)
    except ValueError:
        raise HTTPException(401, "Unauthorized") from None
    event_id = request.headers.get("webhook-id", "")
    if len(event_id) > 100:
        raise HTTPException(400, "Bad webhook id")
    try:
        claim, token, attempts = await store_event(event_id, str(event.get("type")), stored_payload(event))
    except Exception:
        billing_log.exception("polar.store_failed event=%s", event_id)
        raise HTTPException(500, "Could not store the event") from None
    if claim == DUPLICATE:
        billing_log.info("polar.duplicate event=%s", event_id)
        return {"ok": True, "duplicate": True}
    if claim == IN_PROGRESS:
        billing_log.info("polar.in_progress event=%s", event_id)
        raise HTTPException(503, "Still applying this event")
    orphans: list = []
    error, processed = await apply_event(event_id, event, now, orphans)
    if not processed and attempts >= MAX_ATTEMPTS:
        billing_log.error("polar.gave_up event=%s type=%s attempts=%d error=%s", event_id, event.get("type"),
                          attempts, error)
        error, processed = f"gave_up:{error}"[:100], True
    elif error and processed:
        billing_log.warning("polar.unapplied event=%s type=%s reason=%s", event_id, event.get("type"), error)
    try:
        await finish_event(event_id, token, error, processed, now)
    except Exception:
        billing_log.exception("polar.finish_failed event=%s", event_id)
        raise HTTPException(503, "Could not record the event") from None
    firms = due_firms(orphans, now)
    if firms:
        background.add_task(run_orphan_cancels, firms)
    if not processed:
        raise HTTPException(503, "Could not apply the event")
    return {"ok": True}


# --- Polar: admin view and replay (routes in admin_plans) --------------------------------------------------------

async def failed_events(db: AsyncSession, limit: int = 100) -> list[dict]:
    """Events carrying an error (failed, given up or unappliable), newest first."""
    rows = (await db.execute(select(PolarEvent.id, PolarEvent.type, PolarEvent.error, PolarEvent.received_at,
                                    PolarEvent.processed_at, PolarEvent.attempts)
                             .where(PolarEvent.error.is_not(None))
                             .order_by(PolarEvent.received_at.desc()).limit(limit))).all()
    return [{"id": r[0], "type": r[1], "error": r[2], "received_at": _iso(r[3]), "processed_at": _iso(r[4]),
             "attempts": int(r[5] or 0)} for r in rows]


async def reset_row(db: AsyncSession, event_id: str) -> tuple[datetime, dict, str | None] | None:
    """Reset an event for a replay (unprocessed, no error, 0 attempts) and claim it: (token, payload, old error);
    None when there is no such event or it has no stored payload (stored before replays existed)."""
    old = (await db.execute(select(PolarEvent.error).where(PolarEvent.id == event_id)
                            .with_for_update())).one_or_none()
    if old is None:
        return None
    got = (await db.execute(update(PolarEvent).where(PolarEvent.id == event_id, PolarEvent.payload.is_not(None))
                            .values(processed_at=None, error=None, attempts=0, received_at=func.clock_timestamp())
                            .returning(PolarEvent.received_at, PolarEvent.payload))).one_or_none()
    return (got[0], dict(got[1]), old[0]) if got is not None else None


async def reset_event(event_id: str) -> tuple[datetime, dict, str | None] | None:
    async with async_session() as db:
        got = await reset_row(db, event_id)
        await db.commit()
    return got


async def replay_event(event_id: str, now: datetime) -> dict | None:
    """Reset the event and apply it once, now. None when it can't be replayed."""
    got = await reset_event(event_id)
    if got is None:
        return None
    token, payload, previous = got
    orphans: list = []
    error, processed = await apply_event(event_id, payload, now, orphans)
    await finish_event(event_id, token, error, processed, now)
    firms = due_firms(orphans, now)
    if firms:
        spawn_orphan_cancels(firms)
    billing_log.info("polar.replayed event=%s processed=%s error=%s", event_id, processed, error)
    return {"id": event_id, "processed": processed, "error": error, "previous_error": previous}
