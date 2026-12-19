import asyncio
import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException
from sqlalchemy.dialects import postgresql

from app.models.user import User, UserRole
from app.routers import admin as r
from app.schemas.auth import PromoteFirmRequest, SetUserRoleRequest


def _sql(stmt) -> str:
    return str(stmt.compile(dialect=postgresql.dialect(), compile_kwargs={"literal_binds": True}))


@pytest.mark.parametrize("mirror", [UserRole.ENTERPRISE, UserRole.EMPLOYEE])
def test_owner_role_cannot_be_removed_or_firm_data_would_be_orphaned(monkeypatch, mirror):
    # The users row mirrors the default space: an owner who also works at another firm reads EMPLOYEE there,
    # and is still an owner.
    actor = User(id=uuid.uuid4(), role=UserRole.ADMIN)
    firm = User(id=uuid.uuid4(), role=mirror, enterprise_id=None, is_active=True, email='e2e@example.test')
    monkeypatch.setattr(r, '_user_or_404', AsyncMock(return_value=firm))
    monkeypatch.setattr(r.memberships, 'has_own_space', AsyncMock(return_value=True))
    db = SimpleNamespace(commit=AsyncMock())
    with pytest.raises(HTTPException) as exc:
        asyncio.run(r.set_user_role(firm.id, SetUserRoleRequest(role='unverified'), db=db, admin=actor))
    assert exc.value.status_code == 409 and firm.role == mirror
    db.commit.assert_not_awaited()


class _Db:
    def __init__(self, marked=0):
        self.statements, self.marked = [], marked

    async def execute(self, stmt):
        self.statements.append(stmt)
        return SimpleNamespace(scalar_one=lambda: self.marked, rowcount=2)

    async def commit(self):
        pass


@pytest.mark.parametrize("starts_active", [True, False])
def test_firm_suspension_marks_memberships_not_accounts(monkeypatch, starts_active):
    owner = User(id=uuid.uuid4(), email='o@example.test', role=UserRole.ENTERPRISE, is_active=starts_active,
                 suspended_with_firm=not starts_active, platform_disabled_at=None)
    monkeypatch.setattr(r, '_user_or_404', AsyncMock(return_value=owner))
    monkeypatch.setattr(r.memberships, 'has_own_space', AsyncMock(return_value=True))
    monkeypatch.setattr(r.audit, 'record', lambda *a, **k: None)
    db = _Db()
    out = asyncio.run(r.toggle_active(owner.id, db=db, admin=SimpleNamespace(id=uuid.uuid4())))
    updates = [_sql(s) for s in db.statements if _sql(s).startswith('UPDATE')]
    assert updates and all(u.startswith('UPDATE memberships') for u in updates)
    assert not any('UPDATE users' in u for u in updates)
    sql = updates[-1]
    assert f"memberships.firm_id = '{owner.id}'" in sql and f"memberships.user_id != '{owner.id}'" in sql
    assert 'memberships.removed_at IS NULL' in sql
    if starts_active:  # suspended: only the memberships still on, and they are marked
        assert not owner.is_active and owner.suspended_with_firm is True
        assert 'memberships.is_active IS true' in sql and 'suspended_with_firm=true' in sql
    else:  # back on: only the ones the suspension turned off, never a platform-disabled account
        assert owner.is_active and owner.suspended_with_firm is False
        assert 'memberships.suspended_with_firm IS true' in sql and 'platform_disabled_at IS NOT NULL' in sql
    assert out['members_updated'] == 2


def test_toggling_a_staff_account_never_cascades(monkeypatch):
    person = User(id=uuid.uuid4(), email='s@example.test', role=UserRole.EMPLOYEE, is_active=True,
                  suspended_with_firm=False, platform_disabled_at=None)
    monkeypatch.setattr(r, '_user_or_404', AsyncMock(return_value=person))
    monkeypatch.setattr(r.memberships, 'has_own_space', AsyncMock(return_value=False))
    monkeypatch.setattr(r.audit, 'record', lambda *a, **k: None)
    db = _Db()
    asyncio.run(r.toggle_active(person.id, db=db, admin=SimpleNamespace(id=uuid.uuid4())))
    assert not person.is_active and person.platform_disabled_at is not None and not db.statements


def test_admin_make_firm_keeps_the_persons_company_membership(monkeypatch):
    admin = User(id=uuid.uuid4(), role=UserRole.ADMIN, email='a@example.test')
    company = uuid.uuid4()
    person = User(id=uuid.uuid4(), role=UserRole.EMPLOYEE, enterprise_id=company, email='p@example.test',
                  is_active=True, organization_name=None, platform_disabled_at=None)
    monkeypatch.setattr(r, '_user_or_404', AsyncMock(return_value=person))
    monkeypatch.setattr(r.memberships, 'has_own_space', AsyncMock(return_value=False))
    made = AsyncMock()
    removed = AsyncMock()
    monkeypatch.setattr(r.memberships, 'create_own_space', made)
    monkeypatch.setattr(r.memberships, 'remove_member', removed)
    calls = []
    monkeypatch.setattr(r.audit, 'record', lambda *a, **k: calls.append(k))
    trial = AsyncMock()
    monkeypatch.setattr(r.trials, 'grant_trial', trial)  # the trial row itself: tests/test_plans_trials.py
    db = SimpleNamespace(commit=AsyncMock())
    asyncio.run(r.promote_to_firm(person.id, PromoteFirmRequest(organization_name=' Acme '), db=db, _admin=admin))
    made.assert_awaited_once_with(db, person)
    assert trial.await_args.args[:3] == (db, person.id, admin)
    removed.assert_not_awaited()
    assert person.enterprise_id == company and person.organization_name == 'Acme'
    assert calls[0]['entity'] == 'platform_account' and calls[0]['ent'] == admin.id
    db.commit.assert_awaited_once()


def test_admin_make_firm_refuses_someone_who_already_owns_one(monkeypatch):
    admin = User(id=uuid.uuid4(), role=UserRole.ADMIN)
    person = User(id=uuid.uuid4(), role=UserRole.EMPLOYEE, email='p@example.test')
    monkeypatch.setattr(r, '_user_or_404', AsyncMock(return_value=person))
    monkeypatch.setattr(r.memberships, 'has_own_space', AsyncMock(return_value=True))
    db = SimpleNamespace(commit=AsyncMock())
    with pytest.raises(HTTPException) as exc:
        asyncio.run(r.promote_to_firm(person.id, PromoteFirmRequest(), db=db, _admin=admin))
    assert exc.value.status_code == 400
    db.commit.assert_not_awaited()


# ---- set_user_role records membership changes the mirror can hide ----------------------------------------------

from datetime import datetime, timedelta, timezone  # noqa: E402

from sqlalchemy.sql.elements import TextClause  # noqa: E402

from app.models.accounting import AAAuditEvent  # noqa: E402
from app.models.membership import MemberRole, Membership  # noqa: E402

T0 = datetime(2026, 1, 1, tzinfo=timezone.utc)


class _SpacesDb:
    """Memberships, users and audit rows as the app's queries see them, with the RLS binding tracked."""

    def __init__(self, rows, users):
        self.rows, self.users, self.events, self.commits = rows, users, [], 0
        self.pending = []  # audit rows not yet written: RLS checks them against the binding at flush time
        self.sync_session = SimpleNamespace(info={})
        self.bound = None

    async def execute(self, stmt, params=None):
        if isinstance(stmt, TextClause):
            self.bound = (params["uid"], params["fid"])
            return None
        if getattr(stmt, "is_insert", False):
            return None
        if getattr(stmt, "is_update", False):  # the mirror write: apply it to the loaded user like the DB would
            vals = {c.key: v.value for c, v in stmt._values.items()}
            for u in self.users.values():
                u.role, u.enterprise_id = vals["role"], vals["enterprise_id"]
            return None
        desc = stmt.column_descriptions[0]
        live = [m for m in self.rows if m.removed_at is None]
        if desc["entity"] is Membership and desc["name"] == "id":  # has_own_space
            return SimpleNamespace(scalar_one_or_none=lambda: None)
        if desc["entity"] is Membership:
            return SimpleNamespace(scalars=lambda: SimpleNamespace(all=lambda: live))
        return SimpleNamespace(scalars=lambda: SimpleNamespace(all=lambda: list(self.users.values())))

    def add(self, row):
        if isinstance(row, Membership):
            row.created_at = row.created_at or T0 + timedelta(days=30)
            self.rows.append(row)
        elif isinstance(row, AAAuditEvent):
            self.pending.append(row)

    async def flush(self):
        self.events += [(row, self.bound) for row in self.pending]
        self.pending = []

    async def commit(self):
        await self.flush()
        self.commits += 1


def _staff(firm, user, days):
    return Membership(id=uuid.uuid4(), firm_id=firm, user_id=user, role=MemberRole.EMPLOYEE, access=None,
                      is_active=True, suspended_with_firm=False, created_at=T0 + timedelta(days=days), removed_at=None)


def _owner(name):
    return User(id=uuid.uuid4(), role=UserRole.ENTERPRISE, email=f"{name.lower()}@example.test", organization_name=name)


def _run_set_role(monkeypatch, db, person, req):
    admin = User(id=uuid.uuid4(), role=UserRole.ADMIN, email="admin@example.test")
    db.sync_session.info.update({"rls_user_id": str(admin.id), "rls_firm_id": str(admin.id)})
    db.bound = (str(admin.id), str(admin.id))  # get_current_user bound the admin's request
    monkeypatch.setattr(r, "_user_or_404", AsyncMock(return_value=person))

    async def firm(db_, firm_id):
        return db.users[firm_id]

    monkeypatch.setattr(r, "_firm_or_404", firm)
    asyncio.run(r.set_user_role(person.id, req, db=db, admin=admin))
    # RLS (aa_audit_events WITH CHECK enterprise_id = bound firm): each row flushed under its own ledger's binding.
    for event, bound in db.events:
        assert bound is not None and bound[1] == str(event.enterprise_id), (event.entity, bound)
    platform = [bound for event, bound in db.events if event.entity == "platform_account"]
    assert platform == [(str(admin.id), str(admin.id))]
    return admin


def test_making_staff_an_owner_is_audited_though_the_mirror_stays(monkeypatch):
    a = _owner("Acme")
    person = User(id=uuid.uuid4(), role=UserRole.EMPLOYEE, enterprise_id=a.id, email="p@example.test",
                  organization_name="Mine", is_active=True, platform_disabled_at=None)
    db = _SpacesDb([_staff(a.id, person.id, 1)], {a.id: a, person.id: person})
    admin = _run_set_role(monkeypatch, db, person, SetUserRoleRequest(role="enterprise"))
    assert (person.role, person.enterprise_id) == (UserRole.EMPLOYEE, a.id)  # default space is still Acme
    platform = [(e, b) for e, b in db.events if e.entity == "platform_account"]
    assert len(platform) == 1 and platform[0][0].enterprise_id == admin.id
    assert platform[0][0].before["memberships"] == ["Acme (employee)"]
    assert platform[0][0].after["memberships"] == ["Acme (employee)", "Mine (enterprise)"]
    team = [(e, b) for e, b in db.events if e.entity == "team_member"]
    assert len(team) == 1
    event, bound = team[0]
    assert event.enterprise_id == person.id and event.action == "create" and event.after["role"] == "enterprise"
    assert bound == (str(person.id), str(person.id))  # inserted bound as that firm (RLS), not as the admin
    assert db.bound == (str(admin.id), str(admin.id)) and db.commits == 1  # the admin's binding is restored


def test_dropping_a_second_firm_is_audited_in_both_ledgers(monkeypatch):
    a, b = _owner("Acme"), _owner("Bravo")
    person = User(id=uuid.uuid4(), role=UserRole.EMPLOYEE, enterprise_id=a.id, email="p@example.test",
                  is_active=True, platform_disabled_at=None)
    in_a, in_b = _staff(a.id, person.id, 1), _staff(b.id, person.id, 5)
    db = _SpacesDb([in_a, in_b], {a.id: a, b.id: b, person.id: person})
    admin = _run_set_role(monkeypatch, db, person, SetUserRoleRequest(role="employee", enterprise_id=str(a.id)))
    assert in_b.removed_at is not None and in_a.removed_at is None
    assert (person.role, person.enterprise_id) == (UserRole.EMPLOYEE, a.id)  # mirror unchanged
    platform = next(e for e, _ in db.events if e.entity == "platform_account")
    assert platform.before["memberships"] == ["Acme (employee)", "Bravo (employee)"]
    assert platform.after["memberships"] == ["Acme (employee)"]
    team = [(e, bound) for e, bound in db.events if e.entity == "team_member"]
    assert len(team) == 1  # nothing changed in Acme, so Acme's ledger gets nothing
    event, bound = team[0]
    assert event.enterprise_id == b.id and event.action == "delete" and event.entity_id == str(person.id)
    assert event.before["role"] == "employee" and event.after == {} and event.user_id == admin.id
    assert bound == (str(b.id), str(b.id))
    assert db.bound == (str(admin.id), str(admin.id))
