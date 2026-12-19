"""Firm staff management: the firm owner (and managers) invite, deactivate and remove members.

People join only through an emailed invite (``services/invites.py``); accepting lives in ``routers/invites.py``.
"""

import uuid
from datetime import datetime, timezone
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Response, status
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.dependencies import (
    EnterpriseContext, get_current_user, get_db, get_enterprise_context, require_enterprise_owner,
)
from app.models.membership import MemberRole, Membership
from app.models.user import User, UserRole
from app.routers.accounting_scope import scope_for
from app.schemas.auth import FirmUsageResponse, InviteRequest, MemberAccess, MemberResponse, UpdateMemberRequest
from app.services import access as access_rules
from app.services import features, invites, memberships
from app.services.usage_service import get_effective_rate_config, get_usage_stats
from app.services.accounting import audit

router = APIRouter()

# Roles that belong to a firm as members (the firm owner manages them; the owner's own membership is not listed).
_MEMBER_ROLES = (MemberRole.EMPLOYEE, MemberRole.MANAGER)
# team_member audit rows snapshot the person's membership in this firm (entity id = their user id).
_AUDIT_FIELDS = ("firm_id", "role", "is_active", "access")


def _member_response(membership: Membership, member: User, caller: User | None = None) -> MemberResponse:
    access = access_rules.clean(membership.access)
    return MemberResponse(
        id=str(member.id),
        email=member.email,
        nickname=member.nickname,
        role=membership.role.value,
        is_active=membership.is_active,
        created_at=membership.created_at,
        access=MemberAccess(**access),
        access_summary=access_rules.summary(access, features.LABELS),
        can_edit_access=caller is not None and access_rules.can_manage(caller.role.value, membership.role.value),
        seat_level=membership.seat_level or "pro",
    )


async def _member_or_404(db: AsyncSession, firm_id: uuid.UUID, member_id: uuid.UUID,
                         roles=_MEMBER_ROLES) -> tuple[Membership, User]:
    """The person's live membership of this firm (``role in roles``) and their account, both locked: the
    membership first, then the user row (the order the work board's people lock takes)."""
    membership = (await db.execute(
        select(Membership).where(Membership.firm_id == firm_id, Membership.user_id == member_id,
                                 Membership.removed_at.is_(None), Membership.role.in_(roles))
        .with_for_update().execution_options(populate_existing=True)
    )).scalar_one_or_none()
    if membership is None:
        raise HTTPException(status_code=404, detail="Member not found")
    member = (await db.execute(
        select(User).where(User.id == membership.user_id).with_for_update().execution_options(populate_existing=True)
    )).scalar_one_or_none()
    if member is None:
        raise HTTPException(status_code=404, detail="Member not found")
    return membership, member


@router.get("/usage", response_model=FirmUsageResponse)
async def firm_usage(
    db: AsyncSession = Depends(get_db),
    ctx: EnterpriseContext = Depends(get_enterprise_context),
):
    """This month's extracted pages and the firm's remaining budget."""
    firm = ctx.enterprise
    stats = await get_usage_stats(db, firm.id)
    flat, tiers = await get_effective_rate_config(db, firm)
    return FirmUsageResponse(
        organization_name=firm.organization_name,
        pages_used=stats.get("pages_used", 0),
        year=stats["year"],
        month=stats["month"],
        budget=firm.budget or 0.0,
        billing_enabled=bool(flat or tiers),
    )


@router.get("/members", response_model=list[MemberResponse])
async def list_members(
    db: AsyncSession = Depends(get_db),
    ctx: EnterpriseContext = Depends(get_enterprise_context),
):
    rows = (await db.execute(
        select(Membership, User).join(User, User.id == Membership.user_id)
        .where(Membership.firm_id == ctx.enterprise.id, Membership.removed_at.is_(None),
               Membership.role.in_(_MEMBER_ROLES))
        .order_by(Membership.created_at.desc())
    )).all()
    return [_member_response(m, u, ctx.caller) for m, u in rows]


@router.put("/members/{member_id}", response_model=MemberResponse)
async def update_member(
    member_id: uuid.UUID,
    req: UpdateMemberRequest,
    db: AsyncSession = Depends(get_db),
    ctx: EnterpriseContext = Depends(get_enterprise_context),
):
    """Activate/deactivate a member in this firm only (their account and other spaces are untouched).
    Managers cannot modify other managers."""
    membership, member = await _member_or_404(db, ctx.enterprise.id, member_id)
    if ctx.caller.role == UserRole.MANAGER and membership.role == MemberRole.MANAGER:
        raise HTTPException(status_code=403, detail="Managers cannot modify other managers")
    if req.is_active is not None:
        if req.is_active and member.platform_disabled_at is not None:
            raise HTTPException(status_code=403, detail="Account is deactivated by the platform administrator")
        before = audit.snapshot(membership, _AUDIT_FIELDS)
        membership.is_active = req.is_active
        audit.record(db, ent=ctx.enterprise.id, company_id=None, user=ctx.caller, entity="team_member",
                     entity_id=member.id, action="update", before=before,
                     after=audit.snapshot(membership, _AUDIT_FIELDS), label=member.email)
    await db.commit()
    await db.refresh(membership)
    await db.refresh(member)
    return _member_response(membership, member)


@router.get("/access-catalog")
async def access_catalog(ctx: EnterpriseContext = Depends(get_enterprise_context)) -> list[dict]:
    """The areas a person can be given or refused, grouped as on the Platform admin's switches."""
    return [{"key": k, "label": label, "group": group, "description": _ACCESS_HELP.get(k, desc)}
            for k, label, group, desc in features.FEATURES if k in access_rules.PERSONAL_KEYS]


# Plainer wording for firm owners than the platform admin's maintenance descriptions.
_ACCESS_HELP = {
    "documents": "See and edit client documents in company folders",
    "upload": "Drop new receipts, invoices and statements to be read",
    "search": "Search everything with / or Ctrl K",
    "notifications": "The notification bell",
    "work": "The work board, tasks and checklists",
    "companies": "Add and edit client companies",
    "team": "See the Team page (only managers can change it)",
    "filing": "Generate, edit and download quarterly returns, and mark them filed",
    "annual": "Annual income tax returns",
    "employees": "Client employees, alphalist and 2316s",
    "books": "Journals, ledgers and the chart of accounts",
    "close": "Close and reopen months",
    "recurring": "Recurring journal entries",
    "bank": "Bank statements, matching and reconciliation",
    "subledgers": "Customers, suppliers, A/R and A/P, write-offs and 2307s",
    "reports": "P&L, balance sheet and other live reports",
    "reclassify": "Move many postings to another account at once",
    "imports": "Import opening balances, open items and journals",
    "atc": "Supplier and account ATC defaults",
    "audit": "The audit log of who changed what",
    "extract": "Read documents into a table with the firm's extract formats",
    "mail": "Email clients, the firm inbox and reply attachments",
    "billing": "Billing statements, schedules and payment methods",
}


@router.put("/members/{member_id}/access", response_model=MemberResponse)
async def set_member_access(
    member_id: uuid.UUID,
    req: MemberAccess,
    db: AsyncSession = Depends(get_db),
    ctx: EnterpriseContext = Depends(get_enterprise_context),
):
    """What one person can use in this firm. The owner sets anyone's; a manager sets employees' only. Audited."""
    membership, member = await _member_or_404(db, ctx.enterprise.id, member_id)
    if not access_rules.can_manage(ctx.caller.role.value, membership.role.value):
        raise HTTPException(status_code=403, detail="Only the firm owner can change a manager's access")
    unknown = set(req.off) - set(access_rules.PERSONAL_KEYS)
    if unknown:
        raise HTTPException(status_code=400, detail="Unknown area: " + ", ".join(sorted(unknown)))
    before = access_rules.clean(membership.access)
    after = access_rules.clean(req.model_dump())
    if before != after:
        membership.access = after
        audit.record(db, ent=ctx.enterprise.id, company_id=None, user=ctx.caller, entity="team_member",
                     entity_id=member.id, action="access", before={"access": before}, after={"access": after},
                     label=member.email)
        await db.commit()
        await db.refresh(membership)
        await db.refresh(member)
    return _member_response(membership, member, ctx.caller)


@router.delete("/members/{member_id}", status_code=status.HTTP_204_NO_CONTENT)
async def remove_member(
    member_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    ctx: EnterpriseContext = Depends(get_enterprise_context),
):
    """End the person's membership of this firm. Their account, own space and other spaces stay, so they
    can be added again later (as a new membership). Managers cannot remove other managers."""
    membership, member = await _member_or_404(db, ctx.enterprise.id, member_id)
    if ctx.caller.role == UserRole.MANAGER and membership.role == MemberRole.MANAGER:
        raise HTTPException(status_code=403, detail="Managers cannot remove other managers")
    before = audit.snapshot(membership, _AUDIT_FIELDS)
    await memberships.remove_member(db, membership, datetime.now(timezone.utc))
    await memberships.sync_user_row(db, member)
    audit.record(db, ent=ctx.enterprise.id, company_id=None, user=ctx.caller, entity="team_member",
                 entity_id=member.id, action="delete", before=before, after=None, label=member.email)
    await db.commit()


async def _set_role(db: AsyncSession, owner: User, member_id: uuid.UUID, frm: MemberRole,
                    to: MemberRole) -> MemberResponse:
    membership, member = await _member_or_404(db, owner.id, member_id, roles=(frm,))
    before = audit.snapshot(membership, _AUDIT_FIELDS)
    membership.role = to
    await db.flush()
    await memberships.sync_user_row(db, member)  # the mirror follows if this is their default space
    audit.record(db, ent=owner.id, company_id=None, user=owner, entity="team_member", entity_id=member.id,
                 action="update", before=before, after=audit.snapshot(membership, _AUDIT_FIELDS),
                 label=member.email)
    await db.commit()
    await db.refresh(membership)
    await db.refresh(member)
    return _member_response(membership, member)


@router.post("/members/{member_id}/promote-manager", response_model=MemberResponse)
async def promote_to_manager(
    member_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    owner: User = Depends(require_enterprise_owner),
):
    """Firm owner only: employee → manager."""
    return await _set_role(db, owner, member_id, MemberRole.EMPLOYEE, MemberRole.MANAGER)


@router.post("/members/{member_id}/demote", response_model=MemberResponse)
async def demote_to_employee(
    member_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    owner: User = Depends(require_enterprise_owner),
):
    """Firm owner only: manager → employee."""
    return await _set_role(db, owner, member_id, MemberRole.MANAGER, MemberRole.EMPLOYEE)


class SeatLevelIn(BaseModel):
    level: Literal["pro", "max"]


@router.put("/members/{member_id}/seat")
async def set_member_seat(
    member_id: uuid.UUID,
    req: SeatLevelIn,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
) -> dict:
    """The space's owner only: move a person (the owner included) to a Pro or Max Company seat. 409 ``upgrade`` /
    ``not_company`` off Company, ``no_seat`` (with the seat price) when the level is full."""
    if user.role != UserRole.ENTERPRISE or scope_for(user) != user.id:
        raise HTTPException(status_code=403, detail="Only the firm owner can change seats")
    membership = await invites.set_seat_level(db, firm=user, caller=user, member_id=member_id, level=req.level,
                                              now=datetime.now(timezone.utc))
    await db.commit()
    return {"user_id": str(member_id), "seat_level": membership.seat_level}


# --- Invites ------------------------------------------------------------------------------------------------------

def _invite_out(row, *, sent: bool, raw: str) -> dict:
    out = {"id": str(row.id), "email": row.email, "role": row.role.value, "seat_level": row.seat_level,
           "expires_at": row.expires_at, "sent": sent}
    if not sent and settings.environment == "development":
        out["link"] = invites.invite_link(raw)  # dev without email: the owner copies the link
    return out


async def _send(row, raw: str, ctx: EnterpriseContext) -> bool:
    return await invites.send_invite(row, raw, ctx.enterprise.organization_name, ctx.caller.nickname)


@router.get("/invites")
async def list_invites(
    db: AsyncSession = Depends(get_db),
    ctx: EnterpriseContext = Depends(get_enterprise_context),
) -> list[dict]:
    """The firm's invites still waiting to be accepted."""
    return await invites.firm_list(db, ctx.enterprise.id, datetime.now(timezone.utc))


@router.post("/invites", status_code=status.HTTP_201_CREATED)
async def create_invite(
    req: InviteRequest,
    db: AsyncSession = Depends(get_db),
    ctx: EnterpriseContext = Depends(get_enterprise_context),
) -> dict:
    """Email someone a link to join this firm. A new invite to the same address cancels the earlier one."""
    role = MemberRole(req.role)
    if not invites.can_invite(ctx.caller.role, role):
        raise HTTPException(status_code=403, detail="Managers can invite employees only.")
    invites.require_sendable(ctx.enterprise)
    row, raw = await invites.create_invite(db, firm=ctx.enterprise, caller=ctx.caller, email=req.email, role=role,
                                           now=datetime.now(timezone.utc), seat_level=req.seat_level)
    await db.commit()
    return _invite_out(row, sent=await _send(row, raw, ctx), raw=raw)


@router.post("/invites/{invite_id}/resend")
async def resend_invite(
    invite_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    ctx: EnterpriseContext = Depends(get_enterprise_context),
) -> dict:
    """A new link and a fresh 7 days; the old link stops working."""
    invites.require_sendable(ctx.enterprise)
    row, raw = await invites.resend_invite(db, firm=ctx.enterprise, caller=ctx.caller, invite_id=invite_id,
                                           now=datetime.now(timezone.utc))
    await db.commit()
    return _invite_out(row, sent=await _send(row, raw, ctx), raw=raw)


@router.delete("/invites/{invite_id}", status_code=status.HTTP_204_NO_CONTENT)
async def revoke_invite(
    invite_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    ctx: EnterpriseContext = Depends(get_enterprise_context),
):
    await invites.revoke_invite(db, firm=ctx.enterprise, caller=ctx.caller, invite_id=invite_id,
                                now=datetime.now(timezone.utc))
    await db.commit()
    return Response(status_code=status.HTTP_204_NO_CONTENT)
