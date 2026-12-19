"""Platform-admin routes: accounts, firm onboarding, page rate, firm budgets and maintenance switches."""

import uuid
from datetime import datetime, timezone

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, ConfigDict
from sqlalchemy import delete, func, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.dependencies import _SESSION_FIRM_KEY, _SESSION_USER_KEY, bind_session_user, get_db, require_admin
from app.models.accounting import AAExtractFormat
from app.models.api_usage import ApiUsage
from app.models.feature_toggle import FeatureToggle, FirmFeatureOverride
from app.models.membership import MemberRole, Membership
from app.models.user import User, UserRole
from app.schemas.auth import (
    AccountOverview, AdjustBudgetRequest, BudgetResponse, PageRateResponse, PromoteFirmRequest,
    SetPageRateRequest, SetUserRoleRequest,
)
from app.services import features, memberships
from app.services.accounting import audit
from app.services.accounting.extract import formats as extract_formats
from app.services.accounting.extract import prompts as extract_prompts
from app.services.budget_service import compute_new_budget
from app.services.plans import trials

router = APIRouter()

_MEMBER_ROLES = (UserRole.EMPLOYEE, UserRole.MANAGER)
_STAFF = (MemberRole.EMPLOYEE, MemberRole.MANAGER)
_ACCOUNT_FIELDS = ("email", "role", "enterprise_id", "organization_name", "is_active", "platform_disabled_at")


async def _user_or_404(db: AsyncSession, user_id: uuid.UUID) -> User:
    user = (await db.execute(select(User).where(User.id == user_id).with_for_update()
                             .execution_options(populate_existing=True))).scalar_one_or_none()
    if user is None:
        raise HTTPException(status_code=404, detail="User not found")
    return user


async def _firm_or_404(db: AsyncSession, firm_id: uuid.UUID) -> User:
    """A firm owner's row. Ownership is the own-space membership: the users row only mirrors the default space."""
    firm = (await db.execute(select(User).where(User.id == firm_id))).scalar_one_or_none()
    if firm is None or firm.role == UserRole.ADMIN or not await memberships.has_own_space(db, firm.id):
        raise HTTPException(status_code=404, detail="Firm not found")
    return firm


@router.get("/accounts", response_model=list[AccountOverview])
async def list_accounts(
    db: AsyncSession = Depends(get_db),
    _admin: User = Depends(require_admin),
):
    """Every user on the platform, with this month's page count for firms."""
    users = (await db.execute(select(User).order_by(User.created_at.desc()))).scalars().all()
    emails = {u.id: u.email for u in users}
    now = datetime.now(timezone.utc)
    pages = dict((await db.execute(
        select(ApiUsage.enterprise_id, func.coalesce(func.sum(ApiUsage.pages_used), 0))
        .where(ApiUsage.year == now.year, ApiUsage.month == now.month)
        .group_by(ApiUsage.enterprise_id)
    )).all())
    return [
        AccountOverview(
            id=str(u.id),
            email=u.email,
            nickname=u.nickname,
            role=u.role.value,
            is_active=u.is_active,
            organization_name=u.organization_name,
            enterprise_id=str(u.enterprise_id) if u.enterprise_id else None,
            enterprise_email=emails.get(u.enterprise_id) if u.enterprise_id else None,
            pages_used=pages.get(u.id, 0),
            budget=u.budget or 0.0,
            created_at=u.created_at,
        )
        for u in users
    ]


@router.post("/users/{user_id}/promote-firm")
async def promote_to_firm(
    user_id: uuid.UUID,
    req: PromoteFirmRequest,
    db: AsyncSession = Depends(get_db),
    _admin: User = Depends(require_admin),
):
    """Give a person their own accounting firm (space). Spaces they already work in are kept."""
    target = await _user_or_404(db, user_id)
    if target.role == UserRole.ADMIN or await memberships.has_own_space(db, target.id):
        raise HTTPException(status_code=400, detail="This person already has their own firm.")
    before = audit.snapshot(target, _ACCOUNT_FIELDS)
    if req.organization_name is not None:
        target.organization_name = req.organization_name.strip() or None
    await memberships.create_own_space(db, target)  # own membership + firm settings, then the mirror
    # A 30-day trial (no trial claim) unless the firm already has a subscription; the admin can set Custom later.
    await trials.grant_trial(db, target.id, _admin, datetime.now(timezone.utc))
    # Platform operations live in the acting admin's ledger: inserting into another firm's audit ledger
    # would violate FORCE RLS for a NOBYPASSRLS admin. The target identity is preserved in the event.
    audit.record(db, ent=_admin.id, company_id=None, user=_admin, entity="platform_account", entity_id=target.id,
                 action="update", before=before, after=audit.snapshot(target, _ACCOUNT_FIELDS), label=target.email,
                 reason="Made a firm owner", always=True)  # the mirror may not change (they work elsewhere too)
    await db.commit()
    return {"id": str(target.id), "role": target.role.value}


@router.put("/users/{user_id}/role")
async def set_user_role(
    user_id: uuid.UUID,
    req: SetUserRoleRequest,
    db: AsyncSession = Depends(get_db),
    admin: User = Depends(require_admin),
):
    """Set a user's role tier. Firm owners keep their identity so retained tax data never becomes orphaned."""
    if user_id == admin.id:
        raise HTTPException(status_code=400, detail="Cannot change your own role")
    target = await _user_or_404(db, user_id)
    if target.role == UserRole.ADMIN:
        raise HTTPException(status_code=400, detail="Cannot change role of an admin")

    new_role = UserRole(req.role)
    owner = await memberships.has_own_space(db, target.id)
    if owner and new_role != UserRole.ENTERPRISE:
        raise HTTPException(status_code=409, detail="A firm owner's role must stay intact to retain access to tax "
                            "records. Deactivate the firm instead.")
    if new_role == target.role and not req.enterprise_id:
        return {"id": str(target.id), "role": target.role.value}
    before = audit.snapshot(target, _ACCOUNT_FIELDS)
    now = datetime.now(timezone.utc)
    live_before = await memberships.live_memberships(db, target.id)
    places_before = {m.firm_id: audit.snapshot(m, _TEAM_FIELDS) for m in live_before}
    staff = [m for m in live_before if m.firm_id != target.id]

    if new_role == UserRole.ENTERPRISE:
        if not owner:
            await memberships.create_own_space(db, target)  # their other memberships are kept
    elif new_role in _MEMBER_ROLES:
        if req.enterprise_id:
            try:
                firm_id = uuid.UUID(req.enterprise_id)
            except ValueError:
                raise HTTPException(status_code=400, detail="Invalid enterprise_id")
            firm_id = (await _firm_or_404(db, firm_id)).id
        elif staff:  # the firm they already default to, from their memberships (the mirror can be stale)
            firm_id = min(staff, key=lambda m: (not m.is_active, m.created_at)).firm_id
        else:
            raise HTTPException(status_code=400, detail="Pick the firm this user belongs to.")
        keep = next((m for m in staff if m.firm_id == firm_id), None)
        for m in staff:  # one staff place, in that firm; per-person access goes with each ended membership
            if m is not keep:
                await memberships.remove_member(db, m, now)
        if keep is None:
            await memberships.add_member(db, firm_id, target, MemberRole(new_role.value))
        else:
            keep.role = MemberRole(new_role.value)
    else:  # unverified: out of every firm they worked in (an own space is never touched here)
        for m in staff:
            await memberships.remove_member(db, m, now)
    await db.flush()
    await memberships.sync_user_row(db, target)
    places_after = {m.firm_id: audit.snapshot(m, _TEAM_FIELDS)
                    for m in await memberships.live_memberships(db, target.id)}
    # The mirror alone can hide a change (a new own firm, a dropped second firm): the platform event lists the
    # person's firms before and after, and each firm that gained, lost or re-roled them gets its own team event.
    names = await _firm_names(db, places_before.keys() | places_after.keys())
    audit.record(db, ent=admin.id, company_id=None, user=admin, entity="platform_account", entity_id=target.id,
                 action="update", before=before | {"memberships": _places(places_before, names)},
                 after=audit.snapshot(target, _ACCOUNT_FIELDS) | {"memberships": _places(places_after, names)},
                 label=target.email)
    await db.flush()  # the platform row is the admin's ledger: written now, before any firm binding below
    for firm_id in places_before.keys() | places_after.keys():
        old, new = places_before.get(firm_id), places_after.get(firm_id)
        if old != new:
            action = "create" if old is None else "delete" if new is None else "update"
            await _record_in_firm(db, firm_id, admin=admin, entity_id=target.id, action=action, before=old,
                                  after=new, label=target.email)
    await db.commit()
    return {"id": str(target.id), "role": target.role.value}


_TEAM_FIELDS = ("firm_id", "role", "is_active", "access")  # the team_member snapshot the Team routes write


async def _firm_names(db: AsyncSession, firm_ids) -> dict[uuid.UUID, str]:
    ids = list(firm_ids)
    if not ids:
        return {}
    owners = (await db.execute(select(User).where(User.id.in_(ids)))).scalars().all()
    return {o.id: memberships.firm_name(o) for o in owners}


def _places(places: dict[uuid.UUID, dict], names: dict[uuid.UUID, str]) -> list[str]:
    """The person's firms as the audit trail shows them: "Acme (employee)", sorted."""
    return sorted(f"{names.get(f, str(f))} ({p['role']})" for f, p in places.items())


async def _record_in_firm(db: AsyncSession, firm_id: uuid.UUID, *, admin: User, **event) -> None:
    """A team_member event in the firm's own ledger. FORCE RLS admits an insert only into the bound firm, so the
    event is flushed bound as that firm's owner (in their own space), then the admin's binding is put back."""
    await db.flush()  # anything pending belongs to the current binding's firm: never let it ride on this one
    info = db.sync_session.info
    previous = (info.get(_SESSION_USER_KEY), info.get(_SESSION_FIRM_KEY))
    await bind_session_user(db, str(firm_id), str(firm_id))
    try:
        audit.record(db, ent=firm_id, company_id=None, user=admin, entity="team_member",
                     reason="Changed by the platform admin", **event)
        await db.flush()
    finally:
        if previous[0] is not None:
            await bind_session_user(db, previous[0], previous[1])


@router.put("/users/{user_id}/toggle-active")
async def toggle_active(
    user_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    admin: User = Depends(require_admin),
):
    """Activate/deactivate an account. Deactivating a firm owner turns off the firm's memberships too (never the
    members' accounts, which may work in other spaces); a staff account's restriction blocks every space."""
    if user_id == admin.id:
        raise HTTPException(status_code=400, detail="Cannot deactivate yourself")
    target = await _user_or_404(db, user_id)
    before = audit.snapshot(target, _ACCOUNT_FIELDS)
    # A platform restriction survives firm-side state changes; only this operation clears it.
    target.is_active = target.platform_disabled_at is not None or not target.is_active
    target.platform_disabled_at = None if target.is_active else datetime.now(timezone.utc)
    members_updated = 0
    if target.role != UserRole.ADMIN and await memberships.has_own_space(db, target.id):
        firm = Membership.firm_id == target.id  # written into each statement: memberships has no RLS
        members = (Membership.user_id != target.id, Membership.removed_at.is_(None), Membership.role.in_(_STAFF))
        if target.is_active:  # back on: only the memberships the suspension turned off
            # The owner's own flag says this suspension was recorded (even when it turned off nobody). Only a firm
            # suspended before suspensions were recorded lacks it, and gets its members back as it used to.
            # Member marks also count: a firm suspended while only members were marked (the first version of this
            # fix) is a recorded suspension too.
            marked = (await db.execute(select(func.count()).select_from(Membership)
                                       .where(firm, *members, Membership.suspended_with_firm.is_(True)))).scalar_one()
            recorded = bool(target.suspended_with_firm) or marked > 0
            only = ((Membership.suspended_with_firm.is_(True),) if recorded
                    else (Membership.is_active.is_(False),))
            disabled = select(User.id).where(User.platform_disabled_at.is_not(None))
            stmt = (update(Membership).where(Membership.firm_id == target.id, *members, *only,
                                             Membership.user_id.not_in(disabled))
                    .values(is_active=True, suspended_with_firm=False))
            target.suspended_with_firm = False
        else:  # suspended: remember who was on, so members the firm deactivated stay off afterwards
            target.suspended_with_firm = True
            stmt = (update(Membership).where(Membership.firm_id == target.id, *members, Membership.is_active.is_(True))
                    .values(is_active=False, suspended_with_firm=True))
        members_updated = (await db.execute(stmt)).rowcount
    audit.record(db, ent=admin.id, company_id=None, user=admin, entity="platform_account", entity_id=target.id,
                 action="update", before=before, after=audit.snapshot(target, _ACCOUNT_FIELDS),
                 label=target.email, reason=f"Firm members updated: {members_updated}")
    await db.commit()
    return {"id": str(target.id), "is_active": target.is_active, "members_updated": members_updated}


@router.get("/page-rate", response_model=PageRateResponse)
async def get_page_rate(admin: User = Depends(require_admin)):
    return PageRateResponse(page_rate=admin.page_rate)


@router.put("/page-rate", response_model=PageRateResponse)
async def set_page_rate(
    req: SetPageRateRequest,
    db: AsyncSession = Depends(get_db),
    admin: User = Depends(require_admin),
):
    """Platform-wide flat rate per extracted page. Null = billing off (uploads never blocked on budget).

    Written to every admin row: billing reads the rate from whichever admin it finds first."""
    before = {"page_rate": admin.page_rate, "page_rate_tiers": admin.page_rate_tiers}
    await db.execute(
        update(User).where(User.role == UserRole.ADMIN).values(page_rate=req.page_rate, page_rate_tiers=None)
    )
    audit.record(db, ent=admin.id, company_id=None, user=admin, entity="platform_settings", entity_id="page-rate",
                 action="update", before=before, after={"page_rate": req.page_rate, "page_rate_tiers": None},
                 label="Billing rate")
    await db.commit()
    await db.refresh(admin)
    return PageRateResponse(page_rate=admin.page_rate)


@router.post("/firms/{firm_id}/budget", response_model=BudgetResponse)
async def adjust_firm_budget(
    firm_id: uuid.UUID,
    req: AdjustBudgetRequest,
    db: AsyncSession = Depends(get_db),
    _admin: User = Depends(require_admin),
):
    """Top up, deduct or set a firm's prepaid budget."""
    firm = await _firm_or_404(db, firm_id)
    await db.refresh(firm, with_for_update=True)
    before = {"budget": firm.budget}
    firm.budget = compute_new_budget(firm.budget, req.operation, req.amount)
    audit.record(db, ent=_admin.id, company_id=None, user=_admin, entity="platform_account", entity_id=firm.id,
                 action="update", before=before, after={"budget": firm.budget}, label=firm.email,
                 reason=f"Budget {req.operation}: {req.amount}")
    await db.commit()
    return BudgetResponse(budget=firm.budget)


# ---- maintenance switches -----------------------------------------------------------------------

class FeatureSwitch(BaseModel):
    model_config = ConfigDict(extra="forbid")
    enabled: bool


class FirmFeatureSwitch(BaseModel):
    """None clears the firm's override (it follows the global switch again)."""
    model_config = ConfigDict(extra="forbid")
    enabled: bool | None


def _known(key: str) -> str:
    if key not in features.KEYS:
        raise HTTPException(status_code=404, detail="Unknown feature")
    return key


async def _features_out(db: AsyncSession) -> dict:
    features.invalidate()
    toggles, overrides = await features.load_state(db)
    return {
        "features": [
            {"key": k, "label": label, "group": group, "description": desc, "enabled": toggles.get(k, True)}
            for k, label, group, desc in features.FEATURES
        ],
        # {firm id: {key: bool}}, only firms with at least one override.
        "overrides": {str(firm): o for firm, o in overrides.items() if o},
    }


@router.get("/features")
async def list_features(db: AsyncSession = Depends(get_db), _admin: User = Depends(require_admin)):
    """Every switch with its global state, and each firm's overrides."""
    return await _features_out(db)


@router.put("/features/{key}")
async def set_feature(
    key: str, req: FeatureSwitch, db: AsyncSession = Depends(get_db), admin: User = Depends(require_admin),
):
    """Turn a feature on or off for every firm (firm overrides still win)."""
    _known(key)
    old = (await db.execute(select(FeatureToggle.enabled).where(FeatureToggle.key == key))).scalar_one_or_none()
    await db.execute(
        pg_insert(FeatureToggle.__table__).values(key=key, enabled=req.enabled)
        .on_conflict_do_update(index_elements=["key"], set_={"enabled": req.enabled})
    )
    audit.record(db, ent=admin.id, company_id=None, user=admin, entity="platform_settings", entity_id=key,
                 action="update", before={"enabled": True if old is None else old}, after={"enabled": req.enabled},
                 label=f"Feature: {key}")
    await db.commit()
    features.logger.info("feature_switch key=%s enabled=%s admin=%s", key, req.enabled, admin.id)
    return await _features_out(db)


@router.post("/features/all-on")
async def all_features_on(db: AsyncSession = Depends(get_db), admin: User = Depends(require_admin)):
    """Back to normal: every global switch on and every firm override cleared."""
    old_global = dict((await db.execute(select(FeatureToggle.key, FeatureToggle.enabled))).all())
    old_firms = (await db.execute(select(FirmFeatureOverride))).scalars().all()
    before = {"global": old_global, "overrides": [
        {"firm_id": str(r.enterprise_id), "feature": r.key, "enabled": r.enabled} for r in old_firms]}
    await db.execute(delete(FeatureToggle))
    await db.execute(delete(FirmFeatureOverride))
    audit.record(db, ent=admin.id, company_id=None, user=admin, entity="platform_settings", entity_id="all-features",
                 action="update", before=before, after={"global": {}, "overrides": []}, label="Reset feature switches")
    await db.commit()
    features.logger.info("feature_switch all_on admin=%s", admin.id)
    return await _features_out(db)


@router.put("/firms/{firm_id}/features/{key}")
async def set_firm_feature(
    firm_id: uuid.UUID, key: str, req: FirmFeatureSwitch,
    db: AsyncSession = Depends(get_db), admin: User = Depends(require_admin),
):
    """Pin a feature on or off for one firm, or clear the pin."""
    _known(key)
    await _firm_or_404(db, firm_id)
    old = (await db.execute(select(FirmFeatureOverride.enabled).where(
        FirmFeatureOverride.enterprise_id == firm_id, FirmFeatureOverride.key == key))).scalar_one_or_none()
    if req.enabled is None:
        await db.execute(delete(FirmFeatureOverride).where(
            FirmFeatureOverride.enterprise_id == firm_id, FirmFeatureOverride.key == key))
    else:
        await db.execute(
            pg_insert(FirmFeatureOverride.__table__).values(enterprise_id=firm_id, key=key, enabled=req.enabled)
            .on_conflict_do_update(index_elements=["enterprise_id", "key"], set_={"enabled": req.enabled})
        )
    audit.record(db, ent=admin.id, company_id=None, user=admin, entity="platform_settings", entity_id=f"{firm_id}:{key}",
                 action="update", before={"enabled": old}, after={"enabled": req.enabled},
                 label=f"Firm {firm_id} feature: {key}")
    await db.commit()
    features.logger.info("feature_switch firm=%s key=%s enabled=%s admin=%s", firm_id, key, req.enabled, admin.id)
    return await _features_out(db)


@router.get("/assistant-usage")
async def assistant_usage(
    days: int = Query(default=30, ge=1, le=90),
    db: AsyncSession = Depends(get_db), _admin: User = Depends(require_admin),
):
    from app.services.accounting.assistant import usage

    # Bound admin identity uses this table's SELECT-only admin policy under FORCE RLS.
    return await usage.report(db, days)


def extract_format_row(row, firm_name: str, editor_name: str) -> dict:
    """One firm format for the platform admin (pure): its definition, the check sentences and the reading prompt
    generated from it. Formats hold no sample values, so none are shown."""
    shown = extract_formats.out({"fields": row.fields or [], "checks": row.checks or []})
    return {"id": str(row.id), "firm": firm_name, "name": row.name, "base_key": row.base_key,
            "version": row.version, "deleted": row.deleted_at is not None,
            "updated_at": row.updated_at.isoformat() if row.updated_at else None, "updated_by": editor_name,
            "fields": shown["fields"], "checks": shown["checks"],
            "prompt": extract_prompts.extraction_prompt(row.name, row.fields or [])}


@router.get("/extract-formats")
async def extract_formats_overview(
    firm_id: uuid.UUID | None = None,
    db: AsyncSession = Depends(get_db), _admin: User = Depends(require_admin),
):
    """Every firm's Extract formats, newest edit first, deleted ones included (read only; the admin sees other
    firms' rows through the SELECT-only admin RLS policy)."""
    q = select(AAExtractFormat).order_by(AAExtractFormat.updated_at.desc(), AAExtractFormat.id).limit(500)
    if firm_id is not None:
        q = q.where(AAExtractFormat.enterprise_id == firm_id)
    rows = (await db.execute(q)).scalars().all()
    ids = {r.enterprise_id for r in rows} | {r.updated_by for r in rows if r.updated_by}
    names = {u.id: u for u in (await db.execute(select(User).where(User.id.in_(ids)))).scalars()} if ids else {}

    def person(uid: uuid.UUID | None) -> str:
        u = names.get(uid) if uid else None
        return (u.nickname or u.email) if u is not None else ""

    def firm(uid: uuid.UUID) -> str:
        u = names.get(uid)
        return (u.organization_name or u.email) if u is not None else ""

    return [extract_format_row(r, firm(r.enterprise_id), person(r.updated_by)) for r in rows]
