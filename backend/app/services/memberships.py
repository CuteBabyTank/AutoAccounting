"""Spaces: which firm a person is acting in, and the small helpers around `memberships`.

A space is a firm; its id is the owner's user id. `memberships` has no RLS, so every query here filters by
firm_id and/or user_id. A removed row (removed_at set) is history and never comes back: adding a person again
inserts a new row.
"""

import uuid
from datetime import datetime
from typing import Literal

from sqlalchemy import select

from app.models.membership import MemberRole, Membership
from app.models.user import User, UserRole


def space_kind(user_id: uuid.UUID, m: Membership) -> Literal["own", "member"]:
    return "own" if m.firm_id == user_id else "member"


def pick_space(user_id: uuid.UUID, live: list[Membership], ws: uuid.UUID | None) -> Membership | None:
    """The space a request acts in. A named space is used only if live and active (never a fallback);
    otherwise the oldest active company the person doesn't own, else their own, else None."""
    active = [m for m in live if m.is_active and m.removed_at is None]
    if ws is not None:
        return next((m for m in active if m.firm_id == ws), None)
    companies = sorted((m for m in active if m.firm_id != user_id), key=lambda m: m.created_at)
    if companies:
        return companies[0]
    return next((m for m in active if m.firm_id == user_id), None)


def mirror_for(user_id: uuid.UUID, live: list[Membership]) -> tuple[UserRole, uuid.UUID | None]:
    """`users.role` / `users.enterprise_id` for the default space. Never apply to admins."""
    m = pick_space(user_id, live, None)
    if m is None:
        return UserRole.UNVERIFIED, None
    if m.firm_id == user_id:
        return UserRole.ENTERPRISE, None
    return UserRole(m.role.value), m.firm_id


async def live_memberships(db, user_id: uuid.UUID) -> list[Membership]:
    res = await db.execute(
        select(Membership).where(Membership.user_id == user_id, Membership.removed_at.is_(None))
    )
    return list(res.scalars().all())


def member_ids(firm_id: uuid.UUID):
    """A subselect of the firm's live, active members' user ids (for `User.id.in_(...)`)."""
    return select(Membership.user_id).where(
        Membership.firm_id == firm_id,
        Membership.removed_at.is_(None),
        Membership.is_active.is_(True),
    )


async def membership_or_none(
    db, firm_id: uuid.UUID, user_id: uuid.UUID, *, lock: bool = False
) -> Membership | None:
    stmt = select(Membership).where(
        Membership.firm_id == firm_id,
        Membership.user_id == user_id,
        Membership.removed_at.is_(None),
    )
    if lock:
        stmt = stmt.with_for_update()
    res = await db.execute(stmt)
    return res.scalar_one_or_none()


async def add_member(db, firm_id: uuid.UUID, user: User, role: MemberRole) -> Membership:
    row = Membership(firm_id=firm_id, user_id=user.id, role=role, access=None, is_active=True,
                     suspended_with_firm=False, removed_at=None)
    db.add(row)
    await db.flush()
    return row


async def remove_member(db, membership: Membership, now: datetime) -> None:
    membership.removed_at = now
    await db.flush()


async def sync_user_row(db, user: User) -> None:
    """Mirror the default space onto users.role / enterprise_id. Admins and is_active are left alone."""
    if user.role == UserRole.ADMIN:
        return
    role, firm = mirror_for(user.id, await live_memberships(db, user.id))
    user.role = role
    user.enterprise_id = firm
