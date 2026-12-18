"""For fake DBs written before spaces: ownership is an own-space membership, which these fakes model by the
owner row's role (enterprise / admin = has one). Patch the names a module imported from services.memberships."""

from app.models.user import UserRole

_OWNER_ROLES = (UserRole.ENTERPRISE, UserRole.ADMIN)


def owners_by_role(monkeypatch, module, users=None) -> None:
    """``users``: an optional {id: User} the fake knows, for ``has_own_space(db, user_id)``."""

    async def is_firm_owner(db, user):
        return getattr(user, "role", None) in _OWNER_ROLES

    async def has_own_space(db, user_id):
        user = (users or {}).get(user_id)
        return user is not None and user.role in _OWNER_ROLES

    for name, fn in (("is_firm_owner", is_firm_owner), ("has_own_space", has_own_space)):
        if hasattr(module, name):
            monkeypatch.setattr(module, name, fn)
