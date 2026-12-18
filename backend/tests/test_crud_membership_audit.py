import asyncio
import uuid
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

from app.models.membership import MemberRole, Membership
from app.models.user import User, UserRole
from app.routers import team
from app.schemas.auth import UpdateMemberRequest

T0 = datetime(2026, 1, 1, tzinfo=timezone.utc)


def _m(firm, user, role=MemberRole.EMPLOYEE, *, active=True, days=0):
    return Membership(id=uuid.uuid4(), firm_id=firm, user_id=user, role=role, access=None, is_active=active,
                      suspended_with_firm=False, created_at=T0.replace(day=1 + days), removed_at=None)


class _Db:
    """Answers the person's live memberships (for sync_user_row) and collects audit rows."""

    def __init__(self, live):
        self.live, self.added, self.commit = live, [], AsyncMock()

    async def execute(self, stmt):
        rows = [m for m in self.live if m.removed_at is None]
        return SimpleNamespace(scalars=lambda: SimpleNamespace(all=lambda: rows))

    def add(self, row):
        self.added.append(row)

    async def flush(self):
        pass

    async def refresh(self, row):
        pass


def _record_into(calls):
    def record(*args, **kwargs):
        calls.append(kwargs)
    return record


def test_remove_member_keeps_the_account_and_ends_only_that_membership(monkeypatch):
    owner = User(id=uuid.uuid4(), role=UserRole.ENTERPRISE, email='e2e-owner@example.test')
    other_firm = uuid.uuid4()
    member = User(id=uuid.uuid4(), role=UserRole.EMPLOYEE, enterprise_id=owner.id,
                  email='e2e-member@example.test', is_active=True, nickname='Mem')
    here = _m(owner.id, member.id, days=0)
    elsewhere = _m(other_firm, member.id, days=5)
    monkeypatch.setattr(team, '_member_or_404', AsyncMock(return_value=(here, member)))
    calls = []
    monkeypatch.setattr(team.audit, 'record', _record_into(calls))
    db = _Db([here, elsewhere])
    asyncio.run(team.remove_member(member.id, db=db, ctx=SimpleNamespace(caller=owner, enterprise=owner)))
    assert here.removed_at is not None and elsewhere.removed_at is None
    # The account itself is untouched; only the mirror follows the person's remaining space.
    assert member.is_active is True and member.email == 'e2e-member@example.test' and member.nickname == 'Mem'
    assert (member.role, member.enterprise_id) == (UserRole.EMPLOYEE, other_firm)
    assert calls[0]['ent'] == owner.id and calls[0]['user'] is owner
    assert calls[0]['entity'] == 'team_member' and calls[0]['action'] == 'delete'
    assert calls[0]['entity_id'] == member.id
    assert calls[0]['before']['role'] == 'employee' and calls[0]['before']['firm_id'] == str(owner.id)
    assert calls[0]['after'] is None
    db.commit.assert_awaited_once()


def test_deactivate_member_only_affects_that_space(monkeypatch):
    owner = User(id=uuid.uuid4(), role=UserRole.ENTERPRISE, email='o@example.test')
    member = User(id=uuid.uuid4(), role=UserRole.EMPLOYEE, enterprise_id=owner.id, email='m@example.test',
                  is_active=True, platform_disabled_at=None, created_at=T0)
    here, elsewhere = _m(owner.id, member.id), _m(uuid.uuid4(), member.id)
    monkeypatch.setattr(team, '_member_or_404', AsyncMock(return_value=(here, member)))
    calls = []
    monkeypatch.setattr(team.audit, 'record', _record_into(calls))
    db = _Db([here, elsewhere])
    out = asyncio.run(team.update_member(member.id, UpdateMemberRequest(is_active=False), db=db,
                                         ctx=SimpleNamespace(caller=owner, enterprise=owner)))
    assert here.is_active is False and elsewhere.is_active is True
    assert member.is_active is True  # the account still works in their other space
    assert out.is_active is False and out.role == 'employee'
    assert calls[0]['before']['is_active'] is True and calls[0]['after']['is_active'] is False
    db.commit.assert_awaited_once()


def test_member_or_404_only_reads_this_firms_live_memberships():
    firm, member = uuid.uuid4(), uuid.uuid4()
    seen = []

    class Db:
        async def execute(self, stmt):
            seen.append(stmt)
            return SimpleNamespace(scalar_one_or_none=lambda: None)

    try:
        asyncio.run(team._member_or_404(Db(), firm, member))
    except Exception as exc:
        assert getattr(exc, 'status_code', None) == 404
    from sqlalchemy.dialects import postgresql
    sql = str(seen[0].compile(dialect=postgresql.dialect()))
    assert 'FROM memberships' in sql and 'memberships.firm_id =' in sql and 'memberships.user_id =' in sql
    assert 'removed_at IS NULL' in sql and 'FOR UPDATE' in sql
