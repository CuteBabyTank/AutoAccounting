"""Spaces: which firm a person is acting in, and the small helpers around `memberships`.

A space is a firm; its id is the owner's user id. `memberships` has no RLS, so every query here filters by
firm_id and/or user_id. A removed row (removed_at set) is history and never comes back: adding a person again
inserts a new row.
"""

import uuid
from datetime import datetime
from typing import Literal

from sqlalchemy import or_, select, update
from sqlalchemy.orm.attributes import set_committed_value

from app.models.membership import Invite, MemberRole, Membership
from app.models.user import User, UserRole


def space_kind(user_id: uuid.UUID, m: Membership) -> Literal["own", "member"]:
    return "own" if m.firm_id == user_id else "member"


def pick_space(user_id: uuid.UUID, live: list[Membership], ws: uuid.UUID | None) -> Membership | None:
    """The space a request acts in. A named space is used only if live and active (never a fallback);
    otherwise the oldest active company the person doesn't own, else their own, else None."""
    active = [m for m in live if m.is_active and m.removed_at is None]
    if ws is not None:
        return next((m for m in active if m.firm_id == ws), None)
    return _default(user_id, active)


def _default(user_id: uuid.UUID, rows: list[Membership]) -> Membership | None:
    """The oldest company the person doesn't own, else their own, else None."""
    companies = sorted((m for m in rows if m.firm_id != user_id), key=lambda m: m.created_at)
    if companies:
        return companies[0]
    return next((m for m in rows if m.firm_id == user_id), None)


def mirror_for(user_id: uuid.UUID, live: list[Membership]) -> tuple[UserRole, uuid.UUID | None]:
    """`users.role` / `users.enterprise_id` for the default space. Never apply to admins.

    With nothing active, an inactive membership still names it (by the same rule), so deactivated staff stay
    listed as staff of their firm. Only a display mirror: a request never acts in an inactive space."""
    m = pick_space(user_id, live, None)
    if m is None:
        m = _default(user_id, [x for x in live if x.removed_at is None])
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


async def has_own_space(db, user_id: uuid.UUID) -> bool:
    """Whether the person owns a firm: a live membership in their own space (firm id = their user id)."""
    res = await db.execute(select(Membership.id).where(
        Membership.firm_id == user_id, Membership.user_id == user_id, Membership.removed_at.is_(None)).limit(1))
    return res.scalar_one_or_none() is not None


async def is_firm_owner(db, user: User) -> bool:
    """Whether a loaded (non-caller) user owns a firm. The users row only mirrors the default space, so an owner
    who also works at another firm reads EMPLOYEE there: never decide ownership from ``user.role``."""
    if user.role == UserRole.ADMIN:
        return True
    return await has_own_space(db, user.id)


async def add_member(db, firm_id: uuid.UUID, user: User, role: MemberRole) -> Membership:
    row = Membership(firm_id=firm_id, user_id=user.id, role=role, access=None, is_active=True,
                     suspended_with_firm=False, removed_at=None)
    db.add(row)
    await db.flush()
    return row


async def remove_member(db, membership: Membership, now: datetime) -> None:
    """End the membership, and cancel the invites this person sent for the firm that nobody has accepted yet (a
    removed manager's links stop working too)."""
    membership.removed_at = now
    await db.execute(update(Invite).where(
        Invite.firm_id == membership.firm_id, Invite.invited_by == membership.user_id,
        Invite.accepted_at.is_(None), Invite.revoked_at.is_(None)).values(revoked_at=now))
    await db.flush()


async def sync_user_row(db, user: User) -> None:
    """Mirror the default space onto users.role / enterprise_id. Admins and is_active are left alone."""
    if user.role == UserRole.ADMIN:
        return
    role, firm = mirror_for(user.id, await live_memberships(db, user.id))
    # An explicit UPDATE: the caller's loaded role / enterprise_id are committed values already set to the space
    # being acted in, so assigning them could look unchanged to the ORM and skip the column.
    await db.execute(update(User).where(User.id == user.id).values(role=role, enterprise_id=firm))
    set_committed_value(user, "role", role)
    set_committed_value(user, "enterprise_id", firm)


async def ensure_admin_space(db, user: User) -> Membership:
    """A platform admin acts in their own space (RLS admits a firm only through a membership), so granting the
    role also gives the admin that one row. Idempotent; the caller commits."""
    existing = await membership_or_none(db, user.id, user.id)
    if existing is not None:
        return existing
    return await add_member(db, user.id, user, MemberRole.ENTERPRISE)


async def default_ws(db, user: User) -> str | None:
    """The space a fresh sign-in opens (the token's `ws`), or None when the person has no space yet."""
    picked = pick_space(user.id, await live_memberships(db, user.id), None)
    return str(picked.firm_id) if picked else None


def firm_name(owner: User) -> str:
    """A space's display name: the owner's organization name, else the part of their email before the @."""
    return (owner.organization_name or "").strip() or owner.email.split("@", 1)[0]


async def create_own_space(db, user: User) -> Membership:
    """Make `user` the owner of their own space: an enterprise membership (firm id = their user id) and the
    firm settings row. Their other memberships are untouched; the caller commits."""
    from sqlalchemy.dialects.postgresql import insert as pg_insert

    from app.dependencies import _SESSION_FIRM_KEY, _SESSION_USER_KEY, bind_session_user
    from app.models.accounting import AAFirmSettings

    row = await add_member(db, user.id, user, MemberRole.ENTERPRISE)  # flushes: pending rows go under the caller
    info = db.sync_session.info
    previous = (info.get(_SESSION_USER_KEY), info.get(_SESSION_FIRM_KEY))
    # aa_* rows are only writable in the bound space: bind the new one for this insert, then put the caller's back.
    await bind_session_user(db, str(user.id), str(user.id))
    await db.execute(pg_insert(AAFirmSettings).values(id=uuid.uuid4(), enterprise_id=user.id)
                     .on_conflict_do_nothing(index_elements=["enterprise_id"]))
    if previous[0] is not None:
        await bind_session_user(db, previous[0], previous[1])
    await sync_user_row(db, user)
    return row


def owner_available(owner: User) -> bool:
    """A space is reachable only while its owner's account is active and not platform-disabled."""
    return bool(owner.is_active) and owner.platform_disabled_at is None


async def unavailable_firms(db, firm_ids) -> set[uuid.UUID]:
    """Of `firm_ids`, the firms whose owner row is inactive or platform-disabled (one query)."""
    ids = list(set(firm_ids))
    if not ids:
        return set()
    res = await db.execute(select(User.id).where(
        User.id.in_(ids), or_(User.is_active.is_(False), User.platform_disabled_at.is_not(None))))
    return set(res.scalars().all())
