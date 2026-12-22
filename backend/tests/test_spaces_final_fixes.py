"""Fixes from the final whole-branch review of the spaces branch."""

import asyncio
import uuid
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException

from app.config import settings
from app.models.membership import MemberRole, Membership
from app.models.user import User, UserRole
from app.services import auth_service, memberships

NOW = datetime(2026, 12, 1, tzinfo=timezone.utc)


def run(coro):
    return asyncio.run(coro)


class AdminDb:
    """Records added rows; `first` answers the 'is there an admin yet' lookup (None = no admin)."""

    def __init__(self, admin_exists=False):
        self.added, self.admin_exists = [], admin_exists
        self.commit, self.refresh = AsyncMock(), AsyncMock()

    def add(self, row):
        self.added.append(row)

    async def flush(self):
        pass

    async def execute(self, stmt):
        text = str(stmt)
        if "FROM memberships" in text:
            return SimpleNamespace(scalar_one_or_none=lambda: None)
        return SimpleNamespace(first=lambda: (1,) if self.admin_exists else None,
                               scalar_one_or_none=lambda: None)


def fresh(role=UserRole.UNVERIFIED):
    return User(id=uuid.uuid4(), email="boss@example.test", role=role, is_active=True, email_verified_at=NOW)


def own_rows(db, user):
    return [r for r in db.added if isinstance(r, Membership) and r.firm_id == user.id and r.user_id == user.id]


# 1. A platform admin acts through a membership in their own space.
def test_bootstrap_admin_gets_an_own_space_membership(monkeypatch):
    monkeypatch.setattr(settings, "bootstrap_admin_email", "boss@example.test")
    u, db = fresh(), AdminDb()
    run(auth_service._maybe_bootstrap_admin(db, u))
    assert u.role == UserRole.ADMIN
    rows = own_rows(db, u)
    assert len(rows) == 1 and rows[0].role == MemberRole.ENTERPRISE and rows[0].is_active


def test_dev_login_admin_gets_an_own_space_membership(monkeypatch):
    monkeypatch.setattr(auth_service, "dev_login_enabled", lambda: True)
    monkeypatch.setattr(auth_service, "default_ws", AsyncMock(return_value=None))
    u, db = fresh(), AdminDb()

    async def execute(stmt):
        text = str(stmt)
        if "FROM memberships" in text:
            return SimpleNamespace(scalar_one_or_none=lambda: None)
        if "users.email" in text and "WHERE users.email" in text:
            return SimpleNamespace(scalar_one_or_none=lambda: u)
        return SimpleNamespace(first=lambda: None, scalar_one_or_none=lambda: None)

    db.execute = execute
    run(auth_service.dev_login(db, u.email))
    assert u.role == UserRole.ADMIN and len(own_rows(db, u)) == 1


def test_ensure_admin_space_is_idempotent(monkeypatch):
    u, db = fresh(UserRole.ADMIN), AdminDb()
    existing = Membership(firm_id=u.id, user_id=u.id, role=MemberRole.ENTERPRISE, is_active=True)
    monkeypatch.setattr(memberships, "membership_or_none", AsyncMock(return_value=existing))
    assert run(memberships.ensure_admin_space(db, u)) is existing
    assert db.added == []


# 3. The mirror is written with an explicit UPDATE, so a caller's space-valued attributes can't hide a change.
class SqlDb:
    def __init__(self, live):
        self.live, self.stmts = live, []

    async def execute(self, stmt):
        self.stmts.append(stmt)
        return SimpleNamespace(scalars=lambda: SimpleNamespace(all=lambda: self.live))


def test_sync_user_row_issues_an_explicit_update_even_when_attributes_already_match():
    me, a, b = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    from sqlalchemy.orm.attributes import set_committed_value
    u = User(id=me, role=UserRole.EMPLOYEE, enterprise_id=b)
    set_committed_value(u, "role", UserRole.EMPLOYEE)  # acting in B: committed values already name B
    set_committed_value(u, "enterprise_id", b)
    live = [Membership(firm_id=b, user_id=me, role=MemberRole.EMPLOYEE, is_active=True, created_at=NOW,
                       suspended_with_firm=False, removed_at=None)]
    db = SqlDb(live)
    run(memberships.sync_user_row(db, u))
    update_sql = [s for s in db.stmts if str(s).startswith("UPDATE users")]
    assert len(update_sql) == 1 and "enterprise_id" in str(update_sql[0]) and "role" in str(update_sql[0])
    compiled = update_sql[0].compile()
    assert compiled.params["enterprise_id"] == b and compiled.params["role"] == UserRole.EMPLOYEE


def test_sync_user_row_leaves_admins_alone():
    a = User(id=uuid.uuid4(), role=UserRole.ADMIN)
    db = SqlDb([])
    run(memberships.sync_user_row(db, a))
    assert db.stmts == []


def test_admin_role_change_derives_the_firm_from_memberships_not_the_mirror(monkeypatch):
    from app.routers import admin
    firm = uuid.uuid4()
    # The mirror is stale (no firm), but the person works at `firm`.
    target = User(id=uuid.uuid4(), email="t@x.test", role=UserRole.EMPLOYEE, enterprise_id=None, is_active=True)
    keep = Membership(firm_id=firm, user_id=target.id, role=MemberRole.EMPLOYEE, is_active=True, created_at=NOW,
                      suspended_with_firm=False, removed_at=None)
    monkeypatch.setattr(admin, "_user_or_404", AsyncMock(return_value=target))
    monkeypatch.setattr(memberships, "has_own_space", AsyncMock(return_value=False))
    monkeypatch.setattr(memberships, "live_memberships", AsyncMock(return_value=[keep]))
    monkeypatch.setattr(memberships, "sync_user_row", AsyncMock())
    monkeypatch.setattr(admin, "_firm_names", AsyncMock(side_effect=RuntimeError("past the membership step")))
    db = SimpleNamespace(flush=AsyncMock(), add=lambda r: None)
    req = SimpleNamespace(role="manager", enterprise_id=None)
    with pytest.raises(RuntimeError):
        run(admin.set_user_role(target.id, req, db=db, admin=User(id=uuid.uuid4(), role=UserRole.ADMIN)))
    assert keep.role == MemberRole.MANAGER


def test_admin_role_change_with_no_firm_anywhere_still_asks(monkeypatch):
    from app.routers import admin
    target = User(id=uuid.uuid4(), email="t@x.test", role=UserRole.UNVERIFIED, enterprise_id=None, is_active=True)
    monkeypatch.setattr(admin, "_user_or_404", AsyncMock(return_value=target))
    monkeypatch.setattr(memberships, "has_own_space", AsyncMock(return_value=False))
    monkeypatch.setattr(memberships, "live_memberships", AsyncMock(return_value=[]))
    db = SimpleNamespace(flush=AsyncMock(), add=lambda r: None)
    with pytest.raises(HTTPException) as e:
        run(admin.set_user_role(target.id, SimpleNamespace(role="employee", enterprise_id=None), db=db,
                                admin=User(id=uuid.uuid4(), role=UserRole.ADMIN)))
    assert e.value.status_code == 400


# 6. Leaving a space whose membership is switched off is refused up front (the audit insert would hit RLS).
def test_leave_refuses_an_inactive_membership(monkeypatch):
    from app.routers import spaces
    me, firm = uuid.uuid4(), uuid.uuid4()
    row = Membership(firm_id=firm, user_id=me, role=MemberRole.EMPLOYEE, is_active=False, created_at=NOW,
                     suspended_with_firm=False, removed_at=None)
    monkeypatch.setattr(memberships, "membership_or_none", AsyncMock(return_value=row))
    bind = AsyncMock()
    monkeypatch.setattr(spaces, "bind_session_user", bind)
    db = SimpleNamespace(flush=AsyncMock(), commit=AsyncMock())
    with pytest.raises(HTTPException) as e:
        run(spaces.leave_space(firm, user=User(id=me, email="a@b.test"), db=db))
    assert e.value.status_code == 403 and e.value.detail["code"] == "space_gone"
    bind.assert_not_awaited()
    assert row.removed_at is None


# 4. Staff whose place at a firm is switched off are told so (Pending page).
class PausedDb:
    def __init__(self, memberships_, owners):
        self.m, self.owners, self.stmts = memberships_, owners, []

    async def execute(self, stmt):
        self.stmts.append(str(stmt))
        rows = self.owners if "FROM users" in str(stmt) else self.m
        return SimpleNamespace(scalars=lambda: SimpleNamespace(all=lambda: rows))


def test_paused_in_names_only_firms_where_the_place_is_off():
    from app.services import invites
    me, firm = uuid.uuid4(), uuid.uuid4()
    owner = User(id=firm, email="o@x.test", organization_name="Dela Cruz & Co.  www.evil.test")
    row = Membership(firm_id=firm, user_id=me, role=MemberRole.EMPLOYEE, is_active=False, created_at=NOW,
                     suspended_with_firm=False, removed_at=None)
    db = PausedDb([row], [owner])
    names = run(invites.paused_in(db, User(id=me, role=UserRole.UNVERIFIED)))
    assert names == [invites.firm_label(owner)] and "evil" not in names[0]
    q = db.stmts[0]
    assert "memberships.user_id =" in q and "removed_at IS NULL" in q and "is_active IS false" in q.replace("= false", "IS false")
    assert run(invites.paused_in(PausedDb([], []), User(id=me, role=UserRole.UNVERIFIED))) == []
    assert run(invites.paused_in(db, User(id=me, role=UserRole.ADMIN))) == []


def test_paused_route_wraps_the_names(monkeypatch):
    from app.routers import invites as routes
    from app.services import invites
    monkeypatch.setattr(invites, "paused_in", AsyncMock(return_value=["Acme"]))
    assert run(routes.paused(user=User(id=uuid.uuid4()), db=None)) == {"paused_in": ["Acme"]}


# 5. Startup: log and repair people with a role but no membership (never resurrect removed ones).
def test_unmembered_query_counts_people_without_a_live_membership():
    from app.services.accounting.schema import unmembered_query
    q = unmembered_query()
    assert "role IN ('admin', 'enterprise', 'manager', 'employee')" in q
    assert "m.removed_at IS NULL" in q and "count(*) OVER ()" in q and "LIMIT 20" in q


def test_repair_only_touches_people_with_no_membership_row_at_all():
    from app.services.accounting.schema import repair_unmembered_statement
    q = repair_unmembered_statement()
    assert "INSERT INTO memberships" in q
    assert "NOT EXISTS (SELECT 1 FROM memberships m WHERE m.user_id = src.user_id)" in q
    assert "removed_at" not in q  # a removed membership still counts as a row, so it is never re-added
    assert "role IN ('admin', 'enterprise')" in q and "enterprise_id IS NOT NULL" in q


def test_startup_logs_by_id_and_repairs(monkeypatch, caplog):
    import logging
    from app import startup_migrations
    ids = [uuid.uuid4(), uuid.uuid4()]
    ran = []

    class Conn:
        async def execute(self, stmt):
            ran.append(str(stmt))
            return SimpleNamespace(all=lambda: [(2, ids[0]), (2, ids[1])])

    class Begin:
        async def __aenter__(self): return Conn()
        async def __aexit__(self, *a): return False

    engine = SimpleNamespace(begin=lambda: Begin())
    with caplog.at_level(logging.WARNING, logger="auth.audit"):
        run(startup_migrations.repair_unmembered(engine))
    assert any("spaces.unmembered count=2" in r.message and str(ids[0]) in r.message for r in caplog.records)
    assert len(ran) == 3 and "INSERT INTO memberships" in ran[1]
    # the mirror check only logs: a removal the old revision wrote to users alone, still a live membership
    assert "m.firm_id <> u.id" in ran[2] and not ran[2].lstrip().upper().startswith(("UPDATE", "DELETE", "INSERT"))
    assert any(r.levelname == "ERROR" and "spaces.mirror_mismatch count=2" in r.message for r in caplog.records)
