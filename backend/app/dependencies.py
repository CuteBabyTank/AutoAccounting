"""
FastAPI dependency injectors.
"""

import uuid
from typing import AsyncGenerator

from fastapi import Depends, HTTPException, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from sqlalchemy import event, select, text
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm.attributes import set_committed_value

from app.database import async_session
from app.auth.jwt import credential_version, verify_token
from app.models.membership import Membership
from app.models.user import User, UserRole
from app.services.memberships import is_firm_owner, live_memberships, pick_space, unavailable_firms
from app.auth.security import global_user_limiter

security = HTTPBearer()

# Key under which the bound user id lives on ``Session.info``. The
# ``after_begin`` event handler re-applies the GUC at the start of every
# transaction so a request that commits-and-keeps-querying still has RLS
# context (``SET LOCAL`` is transaction-scoped and would otherwise vanish
# after the first commit).
_SESSION_USER_KEY = "rls_user_id"
# The space (firm id) the session acts in, re-applied beside the user id. None = the user's own firm.
_SESSION_FIRM_KEY = "rls_firm_id"


@event.listens_for(AsyncSession.sync_session_class, "after_begin")
def _reapply_rls_guc(session, transaction, connection):
    user_id = session.info.get(_SESSION_USER_KEY)
    if user_id is None:
        # No bound user → policies see NULL → access denied. This is the
        # intended behaviour for anonymous / startup contexts.
        return
    firm_id = session.info.get(_SESSION_FIRM_KEY)
    # Re-validate as UUIDs before interpolating; ``set_config`` requires a
    # string literal (parameter binds aren't honoured at this hook depth on
    # all drivers), so validation is the safety net against any hypothetical
    # injection vector that mutates ``Session.info``. A bad firm id binds
    # nothing at all rather than falling back to the user's own firm.
    try:
        user_id = str(uuid.UUID(str(user_id)))
        firm_id = "" if firm_id is None else str(uuid.UUID(str(firm_id)))
    except ValueError:
        return
    # Both in one statement, the firm always written ('' = the person's own firm) so an
    # earlier space's value can never linger in this session.
    connection.exec_driver_sql(
        f"SELECT set_config('app.current_user_id', '{user_id}', true), "
        f"set_config('app.current_firm_id', '{firm_id}', true)"
    )


async def get_db() -> AsyncGenerator[AsyncSession, None]:
    async with async_session() as session:
        yield session


async def bind_session_user(db: AsyncSession, user_id: str, firm_id: str | None = None) -> None:
    """Bind the request's user id (and the firm it acts in) to the SQLAlchemy session so RLS sees them.

    Stored in ``Session.info`` and re-applied via ``SET LOCAL`` on every
    transaction begin (see ``_reapply_rls_guc``). ``is_local=true`` keeps
    the GUCs scoped to the current transaction, so they cannot leak across
    pooled connections. Anonymous sessions (no bind) leave the GUC unset,
    ``current_setting('app.current_user_id', true)`` returns NULL and every
    RLS USING/WITH CHECK clause evaluates false, denying all access.

    ``firm_id`` is the space: RLS admits it only while the user has a live,
    active membership there. None (written as '') means the user's own firm,
    which is what binds of a firm owner (background jobs) want.
    """
    firm = None if firm_id is None else str(firm_id)
    db.sync_session.info[_SESSION_USER_KEY] = str(user_id)
    db.sync_session.info[_SESSION_FIRM_KEY] = firm
    # Apply immediately for the in-flight transaction.
    await db.execute(
        text("SELECT set_config('app.current_user_id', :uid, true), "
             "set_config('app.current_firm_id', :fid, true)"),
        {"uid": str(user_id), "fid": firm or ""},
    )


# Plain (unmapped) attribute holding the space's (role, enterprise_id, access): it survives expiry, so the
# refresh hook below can put them back whenever the caller's row is reloaded.
_SPACE_ATTR = "_aa_space"


def _write_space(user: User, space: tuple) -> None:
    role, enterprise_id, access = space
    set_committed_value(user, "role", role)
    set_committed_value(user, "enterprise_id", enterprise_id)
    set_committed_value(user, "access", dict(access) if access is not None else None)


def _set_space(user: User, picked: Membership) -> None:
    """Act as ``picked`` on this loaded User: committed values only, so nothing is flushed to ``users``."""
    role = user.role if user.role == UserRole.ADMIN else UserRole(picked.role.value)
    space = (role, None if picked.firm_id == user.id else picked.firm_id,
             dict(picked.access) if picked.access is not None else None)
    user.__dict__[_SPACE_ATTR] = space
    _write_space(user, space)
    user.space_id = picked.firm_id


@event.listens_for(User, "refresh")
def _reapply_space(user, context, attrs):
    """A rollback / refresh / expired-attribute load / populate_existing select reloads the users row's
    mirror (the default space); put the request's space back so role, firm and access never drift."""
    space = user.__dict__.get(_SPACE_ATTR)
    if space is not None:
        _write_space(user, space)


SPACE_GONE = {"code": "space_gone", "message": "You're no longer in this space."}


def _space_gone() -> HTTPException:
    return HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=dict(SPACE_GONE))


async def apply_space(db: AsyncSession, user: User, ws: str | None) -> Membership | None:
    """Act as the person's membership in the token's space (or the default one).

    A named space must be a live, active membership right now (removed or
    deactivated = refused at once, never a fallback to another space). The
    membership's role / firm / access are written onto the loaded ``User`` as
    committed values, so nothing is flushed back to ``users``. Admins keep
    their role. No active space and no claim: the user acts as UNVERIFIED
    (admins as loaded), whatever the mirror says.
    """
    user.space_id = None
    user.__dict__.pop(_SPACE_ATTR, None)
    wanted: uuid.UUID | None = None
    if ws is not None:
        try:
            wanted = uuid.UUID(str(ws))
        except ValueError:
            raise _space_gone()
    live = await live_memberships(db, user.id)
    # A firm whose owner is suspended or platform-disabled is not a space anyone can act in (named or default).
    blocked = await unavailable_firms(db, [m.firm_id for m in live])
    picked = pick_space(user.id, [m for m in live if m.firm_id not in blocked], wanted)
    if picked is None:
        if wanted is not None:
            raise _space_gone()
        if user.role != UserRole.ADMIN:
            # No active space: never act on the users row's mirror (it can still name a firm whose membership
            # is deactivated or whose owner is suspended). The person is a plain signed-in account.
            space = (UserRole.UNVERIFIED, None, None)
            user.__dict__[_SPACE_ATTR] = space
            _write_space(user, space)
        return None
    _set_space(user, picked)
    return picked


async def _get_active_user(db: AsyncSession, payload: dict) -> User:
    """Load the token's user; 401 if missing, 403 if deactivated."""
    result = await db.execute(select(User).where(User.id == payload["sub"]))
    user = result.scalar_one_or_none()
    if user is None:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="User not found",
        )
    if not user.is_active or user.platform_disabled_at is not None:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Account is deactivated",
        )
    # Bind to the credential state, including resets within the token's iat second. Legacy tokens sign out.
    version = payload.get("pwd")
    if type(version) is not int or version != credential_version(user.password_changed_at):
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid or expired token")
    return user


async def _authenticate(credentials: HTTPAuthorizationCredentials, db: AsyncSession, *, any_space: bool) -> User:
    payload = verify_token(credentials.credentials)
    if payload is None:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid or expired token",
        )
    # Per-user global rate limit (prevents scraping / excessive polling). Counted on the
    # signature-verified subject before any DB work: tokens of revoked, disabled or deleted
    # accounts skip the per-IP bucket (should_limit_ip) and must not escape both limiters.
    if not global_user_limiter.check_and_record(str(payload.get("sub"))):
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail="Too many requests. Please slow down.",
            headers={"Retry-After": "60"},
        )
    user = await _get_active_user(db, payload)

    # Act in the token's space (memberships has no RLS), then bind identity
    # and that firm to the DB session so RLS policies on the aa_* tables
    # admit only a firm the person is a live, active member of. Done after
    # the user lookup because we need ``user.id`` first; the users table
    # itself is not under RLS, so the lookup above is unaffected.
    try:
        await apply_space(db, user, payload.get("ws"))
    except HTTPException as exc:
        if not (any_space and isinstance(exc.detail, dict) and exc.detail.get("code") == SPACE_GONE["code"]):
            raise
        # Recovery routes only: a token whose space is gone acts in the default space.
        await apply_space(db, user, None)
    space_id = user.space_id
    await bind_session_user(db, str(user.id), str(space_id) if space_id else None)

    return user


async def get_current_user(
    credentials: HTTPAuthorizationCredentials = Depends(security),
    db: AsyncSession = Depends(get_db),
) -> User:
    return await _authenticate(credentials, db, any_space=False)


async def get_current_user_any_space(
    credentials: HTTPAuthorizationCredentials = Depends(security),
    db: AsyncSession = Depends(get_db),
) -> User:
    """Like ``get_current_user``, but a token whose space is gone falls back to the default space.

    Only for listing spaces and switching, so a person with a stale token can recover.
    """
    return await _authenticate(credentials, db, any_space=True)


def require_role(*roles: UserRole):
    """Dependency factory: restrict to specific roles."""
    async def _guard(user: User = Depends(get_current_user)) -> User:
        if user.role not in roles:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail=f"Requires role: {', '.join(r.value for r in roles)}",
            )
        return user
    return _guard


# Convenience dependencies
require_admin = require_role(UserRole.ADMIN)
# Enterprise panel access: org owner + managers + platform admin
require_enterprise = require_role(UserRole.ADMIN, UserRole.ENTERPRISE, UserRole.MANAGER)
# Strict "org owner" gate for actions managers must not perform (promote-to-manager, etc).
require_enterprise_owner = require_role(UserRole.ADMIN, UserRole.ENTERPRISE)
require_employee = require_role(UserRole.ADMIN, UserRole.ENTERPRISE, UserRole.MANAGER, UserRole.EMPLOYEE)


class EnterpriseContext:
    """Resolved enterprise scope for a request.

    `caller` is the authenticated user; `enterprise` is the org owner (the
    User row with role=ENTERPRISE). For an ENTERPRISE caller they are the
    same row; for a MANAGER caller `enterprise` is the parent. For an ADMIN
    caller without an enterprise_id they coincide (admin acts as its own
    enterprise for the rare cases this dep is hit).
    """
    __slots__ = ("caller", "enterprise")

    def __init__(self, caller: User, enterprise: User):
        self.caller = caller
        self.enterprise = enterprise


async def get_enterprise_context(
    user: User = Depends(require_enterprise),
    db: AsyncSession = Depends(get_db),
) -> EnterpriseContext:
    if user.role == UserRole.MANAGER:
        if not user.enterprise_id:
            raise HTTPException(status_code=403, detail="Manager has no enterprise assigned")
        result = await db.execute(select(User).where(User.id == user.enterprise_id))
        parent = result.scalar_one_or_none()
        # The parent's users row mirrors its own default space; ownership is its own membership.
        if not parent or not await is_firm_owner(db, parent):
            raise HTTPException(status_code=403, detail="Manager's enterprise not found")
        return EnterpriseContext(caller=user, enterprise=parent)
    return EnterpriseContext(caller=user, enterprise=user)
