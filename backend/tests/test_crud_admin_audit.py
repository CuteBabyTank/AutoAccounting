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
    db = SimpleNamespace(commit=AsyncMock())
    asyncio.run(r.promote_to_firm(person.id, PromoteFirmRequest(organization_name=' Acme '), db=db, _admin=admin))
    made.assert_awaited_once_with(db, person)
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
