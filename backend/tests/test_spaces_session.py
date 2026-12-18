"""Space claim -> effective membership per request, and the firm GUC beside the user GUC."""

import uuid
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
import sqlalchemy
from fastapi import HTTPException
from sqlalchemy.orm.session import make_transient_to_detached

from app.dependencies import _SESSION_FIRM_KEY, _SESSION_USER_KEY, _reapply_rls_guc, apply_space, bind_session_user
from app.models.membership import MemberRole, Membership
from app.models.user import User, UserRole

T0 = datetime(2026, 1, 1, tzinfo=timezone.utc)


class _Scalars:
    def __init__(self, rows):
        self._rows = rows

    def all(self):
        return list(self._rows)


class _Result:
    def __init__(self, rows):
        self._rows = rows

    def scalars(self):
        return _Scalars(self._rows)


class StubDB:
    """execute() returns the memberships the query would: live rows (removed_at NULL) for the user."""

    def __init__(self, memberships, blocked=()):
        self.memberships = memberships
        self.blocked = list(blocked)  # firm ids whose owner is suspended / platform-disabled
        self.statements = []
        self.sync_session = SimpleNamespace(info={})

    async def execute(self, stmt, params=None):
        self.statements.append((str(stmt), params))
        if isinstance(stmt, sqlalchemy.TextClause):
            return _Result([])
        if "FROM users" in str(stmt):
            return _Result(self.blocked)
        return _Result([m for m in self.memberships if m.removed_at is None])


def _user(role: UserRole, enterprise_id: uuid.UUID | None = None, access: dict | None = None) -> User:
    user = User(id=uuid.uuid4(), email="person@example.com", role=role, enterprise_id=enterprise_id,
                access=access, is_active=True)
    # Make it look loaded from the DB: persistent-style committed state, nothing pending.
    make_transient_to_detached(user)
    return user


def _m(firm_id, user_id, role: MemberRole, *, created=T0, access=None, is_active=True, removed_at=None):
    return Membership(id=uuid.uuid4(), firm_id=firm_id, user_id=user_id, role=role, access=access,
                      is_active=is_active, suspended_with_firm=False, created_at=created, removed_at=removed_at)


def _not_dirty(user: User) -> None:
    state = sqlalchemy.inspect(user)
    assert state.modified is False
    for attr in ("role", "enterprise_id", "access", "is_active"):
        assert not state.attrs[attr].history.has_changes(), attr


@pytest.mark.asyncio
async def test_effective_role_comes_from_the_space_and_is_not_dirty():
    firm_a = uuid.uuid4()
    user = _user(UserRole.EMPLOYEE, enterprise_id=firm_a, access={"off": ["books"]})
    db = StubDB([
        _m(firm_a, user.id, MemberRole.EMPLOYEE, created=T0, access={"off": ["books"]}),
        _m(user.id, user.id, MemberRole.ENTERPRISE, created=T0 + timedelta(days=1)),
    ])
    picked = await apply_space(db, user, str(user.id))
    assert picked is not None and picked.firm_id == user.id
    assert user.role == UserRole.ENTERPRISE
    assert user.enterprise_id is None
    assert user.access is None
    assert user.is_active is True
    assert user.space_id == user.id
    _not_dirty(user)


@pytest.mark.asyncio
async def test_member_space_sets_firm_role_and_access():
    firm_a = uuid.uuid4()
    user = _user(UserRole.ENTERPRISE)
    db = StubDB([
        _m(user.id, user.id, MemberRole.ENTERPRISE),
        _m(firm_a, user.id, MemberRole.MANAGER, access={"off": ["bank"]}),
    ])
    await apply_space(db, user, str(firm_a))
    assert user.role == UserRole.MANAGER
    assert user.enterprise_id == firm_a
    assert user.access == {"off": ["bank"]}
    assert user.space_id == firm_a
    _not_dirty(user)


@pytest.mark.asyncio
async def test_no_claim_uses_the_default_space():
    firm_a = uuid.uuid4()
    user = _user(UserRole.EMPLOYEE, enterprise_id=firm_a)
    db = StubDB([_m(user.id, user.id, MemberRole.ENTERPRISE), _m(firm_a, user.id, MemberRole.EMPLOYEE)])
    await apply_space(db, user, None)
    assert user.space_id == firm_a and user.role == UserRole.EMPLOYEE and user.enterprise_id == firm_a


@pytest.mark.asyncio
async def test_forged_space_is_refused():
    user = _user(UserRole.ENTERPRISE)
    db = StubDB([_m(user.id, user.id, MemberRole.ENTERPRISE)])
    with pytest.raises(HTTPException) as exc:
        await apply_space(db, user, str(uuid.uuid4()))
    assert exc.value.status_code == 403
    assert exc.value.detail["code"] == "space_gone"
    assert exc.value.detail["message"] == "You're no longer in this space."


@pytest.mark.asyncio
async def test_malformed_space_claim_is_refused():
    user = _user(UserRole.ENTERPRISE)
    db = StubDB([_m(user.id, user.id, MemberRole.ENTERPRISE)])
    with pytest.raises(HTTPException) as exc:
        await apply_space(db, user, "not-a-uuid'; DROP TABLE users; --")
    assert exc.value.status_code == 403 and exc.value.detail["code"] == "space_gone"


@pytest.mark.asyncio
async def test_removed_membership_is_refused_at_once():
    firm_a = uuid.uuid4()
    user = _user(UserRole.EMPLOYEE, enterprise_id=firm_a)
    db = StubDB([_m(firm_a, user.id, MemberRole.EMPLOYEE, removed_at=T0 + timedelta(days=3))])
    with pytest.raises(HTTPException) as exc:
        await apply_space(db, user, str(firm_a))
    assert exc.value.status_code == 403
    assert exc.value.detail["code"] == "space_gone"


@pytest.mark.asyncio
async def test_deactivated_membership_is_refused():
    firm_a = uuid.uuid4()
    user = _user(UserRole.EMPLOYEE, enterprise_id=firm_a)
    db = StubDB([_m(user.id, user.id, MemberRole.ENTERPRISE), _m(firm_a, user.id, MemberRole.EMPLOYEE, is_active=False)])
    with pytest.raises(HTTPException) as exc:
        await apply_space(db, user, str(firm_a))
    assert exc.value.status_code == 403
    assert exc.value.detail["code"] == "space_gone"


@pytest.mark.asyncio
async def test_no_memberships_with_a_claim_is_refused():
    user = _user(UserRole.UNVERIFIED)
    with pytest.raises(HTTPException) as exc:
        await apply_space(StubDB([]), user, str(user.id))
    assert exc.value.status_code == 403 and exc.value.detail["code"] == "space_gone"


@pytest.mark.asyncio
async def test_no_memberships_and_no_claim_leaves_the_user_as_loaded():
    user = _user(UserRole.UNVERIFIED)
    assert await apply_space(StubDB([]), user, None) is None
    assert user.role == UserRole.UNVERIFIED and user.enterprise_id is None
    assert user.space_id is None
    _not_dirty(user)


@pytest.mark.asyncio
async def test_admin_keeps_admin_role_in_own_space():
    admin = _user(UserRole.ADMIN, access={"off": []})
    db = StubDB([_m(admin.id, admin.id, MemberRole.ENTERPRISE)])
    await apply_space(db, admin, str(admin.id))
    assert admin.role == UserRole.ADMIN
    assert admin.enterprise_id is None
    assert admin.space_id == admin.id
    _not_dirty(admin)


@pytest.mark.asyncio
async def test_bind_sets_both_gucs():
    db = StubDB([])
    uid, fid = str(uuid.uuid4()), str(uuid.uuid4())
    await bind_session_user(db, uid, fid)
    sql, params = db.statements[-1]
    assert "app.current_user_id" in sql and "app.current_firm_id" in sql
    assert params["uid"] == uid and params["fid"] == fid
    assert db.sync_session.info[_SESSION_USER_KEY] == uid
    assert db.sync_session.info[_SESSION_FIRM_KEY] == fid


@pytest.mark.asyncio
async def test_bind_without_firm_clears_the_firm_guc():
    db = StubDB([])
    db.sync_session.info[_SESSION_FIRM_KEY] = str(uuid.uuid4())  # a stale firm from an earlier bind
    uid = str(uuid.uuid4())
    await bind_session_user(db, uid)
    sql, params = db.statements[-1]
    assert "app.current_firm_id" in sql and params["fid"] == ""
    assert db.sync_session.info[_SESSION_FIRM_KEY] is None


def _reapply(info):
    seen = []
    _reapply_rls_guc(SimpleNamespace(info=info), None, SimpleNamespace(exec_driver_sql=seen.append))
    return seen


def test_reapply_sets_both_gucs():
    uid, fid = str(uuid.uuid4()), str(uuid.uuid4())
    (sql,) = _reapply({_SESSION_USER_KEY: uid, _SESSION_FIRM_KEY: fid})
    assert f"set_config('app.current_user_id', '{uid}', true)" in sql
    assert f"set_config('app.current_firm_id', '{fid}', true)" in sql


def test_reapply_clears_the_firm_when_none():
    uid = str(uuid.uuid4())
    (sql,) = _reapply({_SESSION_USER_KEY: uid, _SESSION_FIRM_KEY: None})
    assert "set_config('app.current_firm_id', '', true)" in sql


def test_reapply_refuses_a_bad_firm_id():
    uid = str(uuid.uuid4())
    assert _reapply({_SESSION_USER_KEY: uid, _SESSION_FIRM_KEY: "x', 'y"}) == []


# --- The space survives reloads of the caller's row (real SQLAlchemy Session on in-memory SQLite) -----------

def _sqlite_users():
    from sqlalchemy import create_engine
    from sqlalchemy.dialects.postgresql import JSONB
    from sqlalchemy.ext.compiler import compiles

    @compiles(JSONB, "sqlite")
    def _jsonb_on_sqlite(type_, compiler, **kw):  # test only: the users table needs JSON storage
        return "JSON"

    engine = create_engine("sqlite://")
    User.__table__.create(engine)
    return engine


@pytest.fixture
def space_session():
    """A row whose mirror says MANAGER of firm B, loaded and set to act as EMPLOYEE of firm C."""
    from sqlalchemy.orm import Session

    from app.dependencies import _set_space

    engine = _sqlite_users()
    firm_b, firm_c = uuid.uuid4(), uuid.uuid4()
    uid = uuid.uuid4()
    with Session(engine) as setup:
        setup.add_all([
            User(id=firm_b, email="b@example.com", role=UserRole.ENTERPRISE, is_active=True),
            User(id=firm_c, email="c@example.com", role=UserRole.ENTERPRISE, is_active=True),
            User(id=uid, email="p@example.com", role=UserRole.MANAGER, enterprise_id=firm_b,
                 access={"off": []}, is_active=True),
        ])
        setup.commit()
    session = Session(engine, expire_on_commit=False)
    user = session.get(User, uid)
    access = {"off": ["books"]}
    membership = _m(firm_c, uid, MemberRole.EMPLOYEE, access=access)
    _set_space(user, membership)
    yield SimpleNamespace(session=session, user=user, firm_b=firm_b, firm_c=firm_c, membership=membership)
    session.close()
    engine.dispose()


def _acts_in_c(ns):
    from app.routers.accounting_scope import scope_for

    user = ns.user
    assert user.role == UserRole.EMPLOYEE
    assert user.enterprise_id == ns.firm_c
    assert user.access == {"off": ["books"]}
    assert user.space_id == ns.firm_c
    assert scope_for(user) == ns.firm_c
    assert sqlalchemy.inspect(user).modified is False


def test_space_is_set_and_access_is_a_copy(space_session):
    _acts_in_c(space_session)
    assert space_session.user.access is not space_session.membership.access


def test_space_survives_rollback(space_session):
    space_session.session.rollback()  # expires every instance, whatever expire_on_commit says
    _acts_in_c(space_session)


def test_space_survives_refresh_and_refresh_for_update(space_session):
    space_session.session.refresh(space_session.user, with_for_update=True)  # as usage_service does
    _acts_in_c(space_session)
    space_session.session.refresh(space_session.user, attribute_names=["role", "budget"])
    _acts_in_c(space_session)


def test_space_survives_expire_and_populate_existing(space_session):
    s, user = space_session.session, space_session.user
    s.expire(user)
    _acts_in_c(space_session)
    from sqlalchemy import select

    again = s.execute(select(User).where(User.id == user.id).execution_options(populate_existing=True)).scalar_one()
    assert again is user
    _acts_in_c(space_session)


def test_space_is_never_flushed_to_the_row(space_session):
    s, user = space_session.session, space_session.user
    user.nickname = "Changed"  # an unrelated real edit on the caller's row
    s.commit()
    row = s.execute(sqlalchemy.text("SELECT role, enterprise_id FROM users WHERE id = :i"),
                    {"i": user.id.hex}).one()
    assert row.role == UserRole.MANAGER.name or row.role == UserRole.MANAGER.value
    assert uuid.UUID(row.enterprise_id) == space_session.firm_b
    _acts_in_c(space_session)


@pytest.mark.asyncio
async def test_named_space_of_a_suspended_firm_is_refused():
    firm_x = uuid.uuid4()
    user = _user(UserRole.ENTERPRISE)
    db = StubDB([_m(user.id, user.id, MemberRole.ENTERPRISE), _m(firm_x, user.id, MemberRole.MANAGER)],
                blocked=[firm_x])
    with pytest.raises(HTTPException) as exc:
        await apply_space(db, user, str(firm_x))
    assert exc.value.status_code == 403 and exc.value.detail["code"] == "space_gone"


@pytest.mark.asyncio
async def test_default_skips_a_suspended_or_disabled_company_and_lands_on_own():
    firm_x = uuid.uuid4()
    user = _user(UserRole.ENTERPRISE)
    db = StubDB([_m(user.id, user.id, MemberRole.ENTERPRISE, created=T0 + timedelta(days=5)),
                 _m(firm_x, user.id, MemberRole.EMPLOYEE, created=T0)], blocked=[firm_x])
    picked = await apply_space(db, user, None)
    assert picked is not None and picked.firm_id == user.id and user.space_id == user.id


@pytest.mark.asyncio
async def test_unavailable_firms_query_covers_inactive_and_platform_disabled():
    from app.services.memberships import unavailable_firms
    db = StubDB([])
    await unavailable_firms(db, [uuid.uuid4()])
    sql = db.statements[0][0]
    assert "is_active" in sql and "platform_disabled_at IS NOT NULL" in sql


@pytest.mark.asyncio
async def test_no_active_space_never_acts_on_the_mirror():
    # A deactivated manager's mirror still names the firm; the request must not act in it.
    firm_a = uuid.uuid4()
    user = _user(UserRole.MANAGER, enterprise_id=firm_a, access={"off": []})
    db = StubDB([_m(firm_a, user.id, MemberRole.MANAGER, is_active=False)])
    assert await apply_space(db, user, None) is None
    assert user.role == UserRole.UNVERIFIED and user.enterprise_id is None and user.access is None
    assert user.space_id is None
    _not_dirty(user)
