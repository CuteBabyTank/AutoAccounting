"""Platform admin: the plan catalogue and each firm's plan, limits, trial and page pool.

Admin only. Plans are never deleted (the backfilled `custom` row must stay): key and kind are immutable, a plan is
archived with `archived_at`. Firm writes happen under the firm owner's own binding (FORCE RLS admits an insert or
update only into the bound firm), then the admin's binding is put back. Every firm change is audited as
`subscription` in the firm's ledger with the admin as the actor; plan edits go in the admin's own ledger.
"""

from __future__ import annotations

import logging
import uuid
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.dependencies import _SESSION_FIRM_KEY, _SESSION_USER_KEY, bind_session_user, get_db, require_admin
from app.models.accounting import AAPagePool, AAPagePoolEntry, AAPageUsage, AASubscription
from app.models.membership import Membership
from app.models.plans import Plan
from app.models.user import User, UserRole
from app.routers import billing
from app.routers.admin import _firm_or_404
from app.services import memberships
from app.services.accounting import audit
from app.services.plans import allowance, compute, trials
from app.services.polar import apply as polar_apply

logger = logging.getLogger(__name__)
router = APIRouter()

PLAN_FIELDS = ("name", "price_month_cents", "price_year_cents", "pages", "casper_tokens", "seat_levels", "public",
               "sort", "archived_at")
SUB_FIELDS = trials.SUB_FIELDS + ("custom_limits", "pending_change")
# No route deletes a plan, and none may: the `custom` row in particular must never be deleted (its first insert arms
# the Custom backfill in schema.py, so a delete would run it again). Trial and Custom can't even be archived.
_UNARCHIVABLE = ("trial", "custom")
_MAX_CENTS = 10_000_000
_USAGE_LOOKBACK = timedelta(days=70)  # page cycles are monthly (the trial's 30 days at most)


class SeatLevelIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    pages: int = Field(ge=0, le=1_000_000)
    casper_tokens: int = Field(ge=0, le=100_000_000)
    price_month_cents: int = Field(ge=0, le=_MAX_CENTS)
    price_year_cents: int = Field(ge=0, le=_MAX_CENTS)


class PlanIn(BaseModel):
    """Editable fields only; `key` and `kind` in the body are refused (422)."""
    model_config = ConfigDict(extra="forbid")
    name: str | None = Field(default=None, min_length=1, max_length=80)
    price_month_cents: int | None = Field(default=None, ge=0, le=_MAX_CENTS)
    price_year_cents: int | None = Field(default=None, ge=0, le=_MAX_CENTS)
    pages: int | None = Field(default=None, ge=0, le=1_000_000)
    casper_tokens: int | None = Field(default=None, ge=0, le=100_000_000)
    seat_levels: dict[Literal["pro", "max"], SeatLevelIn] | None = None
    public: bool | None = None
    sort: int | None = Field(default=None, ge=0, le=10_000)
    archived: bool | None = None


class CustomIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    seats: int = Field(ge=1, le=1000)
    pages: int = Field(ge=0, le=1_000_000)
    casper_tokens: int = Field(ge=0, le=100_000_000)
    ends_at: datetime | None = None


class FirmPlanIn(BaseModel):
    """Exactly one action."""
    model_config = ConfigDict(extra="forbid")
    custom: CustomIn | None = None
    extend_trial_days: int | None = Field(default=None, ge=1, le=90)
    grant_trial: bool | None = None
    move_to: str | None = Field(default=None, min_length=1, max_length=40)


class PoolIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    pages: int = Field(ge=1, le=100_000)
    reason: str = Field(min_length=1, max_length=audit.REASON_MAX)


def _plan_out(p: Plan) -> dict:
    return {"key": p.key, "name": p.name, "kind": p.kind, "price_month_cents": p.price_month_cents,
            "price_year_cents": p.price_year_cents, "pages": p.pages, "casper_tokens": p.casper_tokens,
            "seat_levels": p.seat_levels, "min_seats": p.min_seats, "max_seats": p.max_seats, "public": p.public,
            "sort": p.sort, "archived_at": p.archived_at.isoformat() if p.archived_at else None,
            "polar_ready": bool(p.polar_product_ids)}


@router.get("/plans")
async def list_plans(db: AsyncSession = Depends(get_db), _admin: User = Depends(require_admin)):
    rows = (await db.execute(select(Plan).order_by(Plan.sort, Plan.key))).scalars().all()
    return [_plan_out(p) for p in rows]


@router.put("/plans/{key}")
async def edit_plan(key: str, req: PlanIn, db: AsyncSession = Depends(get_db), admin: User = Depends(require_admin)):
    plan = (await db.execute(select(Plan).where(Plan.key == key).with_for_update())).scalar_one_or_none()
    if plan is None:
        raise HTTPException(status_code=404, detail="Plan not found")
    before = audit.snapshot(plan, PLAN_FIELDS)
    sent = req.model_fields_set
    for field in ("name", "price_month_cents", "price_year_cents", "pages", "casper_tokens", "public", "sort"):
        if field in sent and getattr(req, field) is not None:
            setattr(plan, field, getattr(req, field))
    if req.seat_levels is not None:
        if plan.kind != "seats":
            raise HTTPException(status_code=400, detail="Only a seat-priced plan has seat levels.")
        levels = dict(plan.seat_levels or {})
        unknown = set(req.seat_levels) - set(levels)
        if unknown:
            raise HTTPException(status_code=400, detail="Unknown seat level.")
        levels.update({k: v.model_dump() for k, v in req.seat_levels.items()})
        plan.seat_levels = levels
    if req.archived is not None:
        if req.archived and plan.key in _UNARCHIVABLE:
            raise HTTPException(status_code=400, detail="The trial and Custom plans can't be archived.")
        plan.archived_at = (plan.archived_at or datetime.now(timezone.utc)) if req.archived else None
    audit.record(db, ent=admin.id, company_id=None, user=admin, entity="platform_settings",
                 entity_id=f"plan:{plan.key}", action="update", before=before,
                 after=audit.snapshot(plan, PLAN_FIELDS), label=f"Plan {plan.name}")
    await db.commit()
    return _plan_out(plan)


# --- firms ------------------------------------------------------------------------------------------------------

def _iso(dt: datetime | None) -> str | None:
    return dt.isoformat() if dt else None


async def _live_firm_owners(db: AsyncSession) -> list[User]:
    """Every own-space owner except admins (own-space membership: firm id = user id)."""
    rows = (await db.execute(
        select(User).join(Membership, (Membership.firm_id == User.id) & (Membership.user_id == User.id))
        .where(Membership.removed_at.is_(None), User.role != UserRole.ADMIN).order_by(User.created_at))).scalars().all()
    return list(rows)


@router.get("/firms/plans")
async def list_firm_plans(db: AsyncSession = Depends(get_db), _admin: User = Depends(require_admin)):
    now = datetime.now(timezone.utc)
    owners = await _live_firm_owners(db)
    ids = [o.id for o in owners]
    plans = {p.key: p for p in (await db.execute(select(Plan))).scalars().all()}
    subs = {s.enterprise_id: s for s in (await db.execute(
        select(AASubscription).where(AASubscription.enterprise_id.in_(ids)))).scalars().all()} if ids else {}
    seat_rows = (await db.execute(
        select(Membership.firm_id, Membership.user_id, Membership.seat_level)
        .where(Membership.firm_id.in_(ids), Membership.removed_at.is_(None))
        .order_by(Membership.created_at, Membership.user_id))).all() if ids else []
    people: dict[uuid.UUID, dict[uuid.UUID, str]] = {}
    for firm_id, user_id, level in seat_rows:
        people.setdefault(firm_id, {})[user_id] = level or "pro"
    usage: dict[tuple[uuid.UUID, datetime], int] = {}
    if ids:
        for firm_id, start, pages in (await db.execute(
                select(AAPageUsage.enterprise_id, AAPageUsage.cycle_start, func.sum(AAPageUsage.pages))
                .where(AAPageUsage.enterprise_id.in_(ids), AAPageUsage.cycle_start >= now - _USAGE_LOOKBACK)
                .group_by(AAPageUsage.enterprise_id, AAPageUsage.cycle_start))).all():
            usage[(firm_id, start)] = int(pages or 0)
    pools = dict((await db.execute(select(AAPagePool.enterprise_id, AAPagePool.pages)
                                   .where(AAPagePool.enterprise_id.in_(ids)))).all()) if ids else {}
    out = []
    for o in owners:
        row = subs.get(o.id)
        members = people.get(o.id, {})
        item = {"firm_id": str(o.id), "name": memberships.firm_name(o), "email": o.email,
                "members": len(members), "pool_pages": max(0, int(pools.get(o.id) or 0)),
                "plan_key": None, "state": "lapsed", "seats": None, "pages_used": 0, "pages_limit": 0,
                "trial_ends_at": None, "pending_change": None, "custom_limits": None, "resets_at": None}
        if row is not None:
            sub = allowance.sub_view(row)
            plan_row = plans.get(row.plan_key)
            plan = (allowance.plan_view(plan_row) if plan_row is not None else
                    compute.PlanView(key=row.plan_key, kind="custom" if row.status == "custom" else "personal"))
            levels = {o.id: members.get(o.id, "pro")} | {u: lv for u, lv in members.items() if u != o.id}
            start, end = compute.cycle_window(sub, now)
            item.update(
                plan_key=row.plan_key, state=compute.plan_state(sub, now), seats=row.seats,
                pages_used=usage.get((o.id, start), 0),
                pages_limit=sum(allowance.seat_table(sub, plan, levels, now).values()),
                trial_ends_at=_iso(row.trial_ends_at), pending_change=row.pending_change,
                custom_limits=row.custom_limits, resets_at=_iso(end))
        out.append(item)
    return out


@asynccontextmanager
async def _as_firm(db: AsyncSession, owner: User):
    """Bind to the firm's owner for writes (FORCE RLS), lock the owner row first, and put the admin's binding back."""
    await db.flush()  # nothing pending may be written under the firm's binding
    info = db.sync_session.info
    previous = (info.get(_SESSION_USER_KEY), info.get(_SESSION_FIRM_KEY))
    await bind_session_user(db, str(owner.id), str(owner.id))
    try:
        await db.refresh(owner, with_for_update=True)
        yield
        await db.flush()
    finally:
        await trials._restore(db, previous)


async def _locked_subscription(db: AsyncSession, firm_id: uuid.UUID) -> AASubscription | None:
    return (await db.execute(select(AASubscription).where(AASubscription.enterprise_id == firm_id)
                             .with_for_update().execution_options(populate_existing=True))).scalar_one_or_none()


def _polar_live(sub: AASubscription, now: datetime) -> bool:
    """Any followed Polar subscription still running: active / past_due, or canceled but not yet ended."""
    for entry in polar_apply.followed(sub.polar_state).values():
        status = entry.get("status")
        if status in ("active", "past_due"):
            return True
        if status == "canceled":
            end = entry.get("period_end")
            try:
                if end and datetime.fromisoformat(str(end).replace("Z", "+00:00")) > now:
                    return True
            except ValueError:
                return True  # unreadable: assume it is still running
    return False


def _refuse(status: int, code: str, message: str) -> HTTPException:
    return HTTPException(status_code=status, detail={"code": code, "message": message})


def _record(db, firm: User, admin: User, sub: AASubscription, action: str, before: dict | None, reason: str) -> None:
    audit.record(db, ent=firm.id, company_id=None, user=admin, entity="subscription", entity_id=sub.id,
                 action=action, before=before, after=audit.snapshot(sub, SUB_FIELDS), reason=reason,
                 label=memberships.firm_name(firm), always=before is None)


def _custom_limits(c: CustomIn) -> dict:
    out: dict = {"seats": c.seats, "pages": c.pages, "casper_tokens": c.casper_tokens}
    if c.ends_at is not None:
        out["ends_at"] = (c.ends_at if c.ends_at.tzinfo else c.ends_at.replace(tzinfo=timezone.utc)).isoformat()
    return out


def _set_custom(db, firm: User, admin: User, sub: AASubscription | None, c: CustomIn, now: datetime) -> None:
    if sub is not None and _polar_live(sub, now):
        raise _refuse(409, "polar_live", "Cancel this firm's Polar plan first.")
    before = None if sub is None else audit.snapshot(sub, SUB_FIELDS)
    if sub is None:
        sub = AASubscription(id=uuid.uuid4(), enterprise_id=firm.id, plan_key="custom", status="custom",
                             cycle_anchor=now, seats={}, polar_subscription_ids={}, cancel_at_period_end=False,
                             created_at=now, updated_at=now)
        db.add(sub)
    sub.plan_key, sub.status = "custom", "custom"
    sub.custom_limits = _custom_limits(c)
    sub.seats = {"pro": c.seats}
    sub.pending_change = None
    sub.cycle_anchor = sub.cycle_anchor or now
    sub.updated_at = now
    _record(db, firm, admin, sub, "create" if before is None else "custom", before, "Set to Custom by the platform admin")


def _extend_trial(db, firm: User, admin: User, sub: AASubscription | None, days: int, now: datetime) -> None:
    lapsed_trial = sub is not None and sub.plan_key == "trial" and sub.status in ("trial", "lapsed")
    if sub is None or not lapsed_trial or sub.trial_ends_at is None:
        raise HTTPException(status_code=409, detail="Only a trial, or one that has ended, can be extended.")
    before = audit.snapshot(sub, SUB_FIELDS)
    # Pin the trial's cycle start before moving its end, so pages already read keep counting.
    sub.cycle_anchor = sub.cycle_anchor or sub.trial_ends_at - timedelta(days=compute.TRIAL_DAYS)
    sub.trial_ends_at = max(sub.trial_ends_at, now) + timedelta(days=days)
    sub.status = "trial"
    sub.updated_at = now
    _record(db, firm, admin, sub, "extend_trial", before, f"Trial extended by {days} days")


async def _move_off_custom(db: AsyncSession, firm: User, admin: User, sub: AASubscription | None, plan_key: str,
                           now: datetime) -> None:
    if sub is None or sub.status != "custom":
        raise HTTPException(status_code=409, detail="Only a firm on Custom can be moved to another plan.")
    if plan_key == "trial":
        raise _refuse(409, "bad_move", "Use Set Custom or Extend trial instead.")
    if sub.pending_change:
        raise _refuse(409, "pending", "A plan change is already scheduled.")
    target = (await db.execute(select(Plan).where(Plan.key == plan_key))).scalar_one_or_none()
    if target is None or target.kind in ("custom", "pack") or target.archived_at is not None:
        raise HTTPException(status_code=400, detail="Pick a plan to move the firm to.")
    before = audit.snapshot(sub, SUB_FIELDS)
    pending = compute.pending_change(plan_key, now)
    sub.plan_key = plan_key
    sub.pending_change = pending
    sub.updated_at = now  # status stays custom until the owner pays through Polar; it lapses when the notice ends
    _record(db, firm, admin, sub, "move_plan", before, f"Moved off Custom to {target.name}; old limits last until "
            f"{pending['at'][:10]}")


@router.put("/firms/{firm_id}/plan")
async def set_firm_plan(firm_id: uuid.UUID, req: FirmPlanIn, db: AsyncSession = Depends(get_db),
                        admin: User = Depends(require_admin)):
    actions = [n for n, v in (("custom", req.custom), ("extend_trial_days", req.extend_trial_days),
                              ("grant_trial", req.grant_trial or None), ("move_to", req.move_to)) if v is not None]
    if len(actions) != 1:
        raise HTTPException(status_code=422, detail="Send exactly one of custom, extend_trial_days, grant_trial, "
                            "move_to.")
    firm = await _firm_or_404(db, firm_id)
    now = datetime.now(timezone.utc)
    async with _as_firm(db, firm):
        sub = await _locked_subscription(db, firm.id)
        if req.custom is not None:
            _set_custom(db, firm, admin, sub, req.custom, now)
        elif req.extend_trial_days is not None:
            _extend_trial(db, firm, admin, sub, req.extend_trial_days, now)
        elif req.grant_trial:
            if await trials.add_trial(db, firm.id, admin, now, label=memberships.firm_name(firm)) is None:
                raise HTTPException(status_code=409, detail="This firm already has a plan.")
        else:
            await _move_off_custom(db, firm, admin, sub, req.move_to, now)
    await db.commit()
    return {"firm_id": str(firm.id), "action": actions[0]}


@router.post("/firms/{firm_id}/pool")
async def grant_pool_pages(firm_id: uuid.UUID, req: PoolIn, db: AsyncSession = Depends(get_db),
                           admin: User = Depends(require_admin)):
    firm = await _firm_or_404(db, firm_id)
    async with _as_firm(db, firm):  # owner row locked first, then the pool row
        pool = (await db.execute(select(AAPagePool).where(AAPagePool.enterprise_id == firm.id).with_for_update()
                                 .execution_options(populate_existing=True))).scalar_one_or_none()
        if pool is None:
            pool = AAPagePool(enterprise_id=firm.id, pages=0)
            db.add(pool)
        before = max(0, pool.pages or 0)
        pool.pages = before + req.pages
        db.add(AAPagePoolEntry(id=uuid.uuid4(), enterprise_id=firm.id, pages=req.pages, reason="admin",
                               created_by=admin.id))
        audit.record(db, ent=firm.id, company_id=None, user=admin, entity="subscription", entity_id=firm.id,
                     action="pool_grant", before={"pool_pages": before}, after={"pool_pages": pool.pages},
                     reason=req.reason.strip(), label=memberships.firm_name(firm))
    await db.commit()
    return {"firm_id": str(firm.id), "pool_pages": pool.pages}


# --- Polar webhook events -----------------------------------------------------------------------------------------

@router.get("/polar-events")
async def list_polar_events(failed: bool = True, limit: int = Query(100, ge=1, le=100),
                            db: AsyncSession = Depends(get_db), admin: User = Depends(require_admin)):
    """Billing webhook events that carry an error (failed, given up, or unappliable), newest first."""
    return await billing.failed_events(db, limit)


@router.post("/polar-events/{event_id}/replay")
async def replay_polar_event(event_id: str, db: AsyncSession = Depends(get_db),
                             admin: User = Depends(require_admin)):
    """Reset one stored event (unprocessed, no error, 0 attempts) and apply it once now; returns the outcome.
    Audited in the admin's own ledger."""
    if len(event_id) > 100:
        raise HTTPException(status_code=404, detail="Event not found")
    out = await billing.replay_event(event_id, datetime.now(timezone.utc))
    if out is None:
        raise HTTPException(status_code=404, detail="Event not found or stored before replays existed")
    audit.record(db, ent=admin.id, company_id=None, user=admin, entity="platform_settings",
                 entity_id=f"polar_event:{event_id}", action="polar_replay",
                 before={"error": out.get("previous_error")}, after={"error": out["error"],
                                                                      "processed": out["processed"]},
                 label="Billing event replay", always=True)
    await db.commit()
    logger.info("admin.polar_replay event=%s processed=%s", event_id, out["processed"])
    return {"id": event_id, "processed": out["processed"], "error": out["error"]}
