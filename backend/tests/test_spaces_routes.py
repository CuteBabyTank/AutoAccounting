import asyncio
import uuid
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException

from app.auth.jwt import verify_token
from app.config import settings
from app.models.membership import MemberRole, Membership
from app.models.user import User, UserRole
from app.routers import spaces
from app.services import auth_service, memberships

NOW = datetime(2026, 12, 1, tzinfo=timezone.utc)


def mem(firm, user, role=MemberRole.EMPLOYEE, days=0, active=True):
    return Membership(firm_id=firm, user_id=user.id, role=role, access=None, is_active=active,
                      suspended_with_firm=False, created_at=NOW + timedelta(days=days), removed_at=None)


def person(**kw):
    return User(id=uuid.uuid4(), email=kw.pop("email", "pat@example.test"), role=UserRole.ENTERPRISE, is_active=True,
                email_verified_at=NOW, password_changed_at=None, **kw)


class FakeResult:
    def __init__(self, rows): self.rows = rows
    def scalars(self): return SimpleNamespace(all=lambda: self.rows)
    def all(self): return self.rows


def run(coro):
    return asyncio.run(coro)


class BindingDb:
    """Audit rows are checked by RLS against the binding when they are flushed, not when they are added."""

    def __init__(self, bound):
        self.bound, self.pending, self.written = bound, [], []
        self.commit, self.refresh = AsyncMock(side_effect=self.flush), AsyncMock()

    async def bind(self, db, user_id, firm_id=None):
        self.bound = str(firm_id) if firm_id else str(user_id)

    def add(self, row):
        self.pending.append(row)

    async def flush(self):
        self.written += [(row, self.bound) for row in self.pending]
        self.pending = []

    def check(self):
        assert self.written and all(bound == str(row.enterprise_id) for row, bound in self.written), self.written
        return [row for row, _ in self.written]


def test_sign_in_token_opens_the_company_by_default(monkeypatch):
    u = person()
    company = uuid.uuid4()
    monkeypatch.setattr(memberships, "live_memberships",
                        AsyncMock(return_value=[mem(u.id, u, MemberRole.ENTERPRISE), mem(company, u, days=1)]))
    assert run(memberships.default_ws(None, u)) == str(company)
    monkeypatch.setattr(memberships, "live_memberships", AsyncMock(return_value=[]))
    assert run(memberships.default_ws(None, u)) is None


def test_switch_refuses_a_firm_you_are_not_in(monkeypatch):
    u = person()
    monkeypatch.setattr(spaces, "apply_space", AsyncMock(side_effect=spaces._gone()))
    with pytest.raises(HTTPException) as e:
        run(spaces.switch_space(spaces.SwitchRequest(firm_id=uuid.uuid4()), user=u, db=None))
    assert e.value.status_code == 403 and e.value.detail["code"] == "space_gone"


def test_switch_returns_a_token_for_the_space(monkeypatch):
    u = person()
    firm = uuid.uuid4()
    spaces.switch_limiter._attempts.clear()
    monkeypatch.setattr(spaces, "apply_space", AsyncMock())
    db = SimpleNamespace(refresh=AsyncMock())
    u.created_at = NOW
    res = run(spaces.switch_space(spaces.SwitchRequest(firm_id=firm), user=u, db=db))
    assert verify_token(res.token)["ws"] == str(firm)
    assert res.user.id == str(u.id)


def test_spaces_list_omits_suspended_and_disabled_firms(monkeypatch):
    u = person()
    f1, f2, f3 = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    ok = User(id=f1, email="ok@x.test", role=UserRole.ENTERPRISE, is_active=True)
    suspended = User(id=f2, email="s@x.test", role=UserRole.ENTERPRISE, is_active=False)
    disabled = User(id=f3, email="d@x.test", role=UserRole.ENTERPRISE, is_active=True, platform_disabled_at=NOW)
    live = [mem(f1, u), mem(f2, u), mem(f3, u), mem(u.id, u, MemberRole.ENTERPRISE)]
    monkeypatch.setattr(memberships, "live_memberships", AsyncMock(return_value=live))
    db = SimpleNamespace(execute=AsyncMock(side_effect=[FakeResult([ok, suspended, disabled, u]),
                                                        FakeResult([(f1, 1), (u.id, 1)])]))
    out = run(spaces.list_spaces(user=u, db=db))
    assert [r["firm_id"] for r in out] == [str(u.id), str(f1)]


def test_spaces_list_marks_current_and_own_first(monkeypatch):
    u = person(email="pat@example.test")
    f1, f2 = uuid.uuid4(), uuid.uuid4()
    owner1 = User(id=f1, email="boss@x.test", organization_name="Boss & Co", role=UserRole.ENTERPRISE, is_active=True)
    owner2 = User(id=f2, email="second@x.test", role=UserRole.ENTERPRISE, is_active=True)
    live = [mem(f2, u, days=2), mem(f1, u, MemberRole.MANAGER, days=1), mem(u.id, u, MemberRole.ENTERPRISE, days=3)]
    monkeypatch.setattr(memberships, "live_memberships", AsyncMock(return_value=live))
    u.space_id = f1
    db = SimpleNamespace(execute=AsyncMock(side_effect=[FakeResult([owner1, owner2, u]),
                                                        FakeResult([(f1, 4), (f2, 2), (u.id, 1)])]))
    out = run(spaces.list_spaces(user=u, db=db))
    assert [r["kind"] for r in out] == ["own", "member", "member"]
    assert [r["firm_id"] for r in out] == [str(u.id), str(f1), str(f2)]
    assert [r["current"] for r in out] == [False, True, False]
    assert out[1]["name"] == "Boss & Co" and out[2]["name"] == "second"
    assert out[1]["role"] == "manager" and out[1]["members"] == 4 and out[0]["name"] == "pat"


def test_leaving_own_space_is_refused():
    u = person()
    with pytest.raises(HTTPException) as e:
        run(spaces.leave_space(u.id, user=u, db=None))
    assert e.value.status_code == 400 and "own space" in e.value.detail


def test_leaving_a_company_removes_membership_and_audits(monkeypatch):
    u = person()
    firm = uuid.uuid4()
    row = mem(firm, u)
    events = []
    monkeypatch.setattr(memberships, "membership_or_none", AsyncMock(return_value=row))
    monkeypatch.setattr(memberships, "sync_user_row", AsyncMock())
    other = uuid.uuid4()  # the request acts in another space
    db = BindingDb(str(other))
    monkeypatch.setattr(spaces, "bind_session_user", db.bind)
    u.space_id = other
    res = run(spaces.leave_space(firm, user=u, db=db))
    assert res.status_code == 204
    assert row.removed_at is not None
    events = db.check()  # the row was written while bound to the space being left
    assert db.bound == str(other)
    assert events[0].enterprise_id == firm and events[0].entity == "team_member"
    assert events[0].action == "delete" and events[0].reason == "left" and events[0].entity_id == str(u.id)
    memberships.sync_user_row.assert_awaited_once()
    db.commit.assert_awaited_once()


def test_own_space_route_is_off_by_default():
    assert settings.self_serve_spaces is False
    with pytest.raises(HTTPException) as e:
        run(spaces.start_own_space(user=person(), db=None))
    assert e.value.status_code == 404


def test_own_space_needs_verified_email_and_refuses_a_second(monkeypatch):
    monkeypatch.setattr(settings, "self_serve_spaces", True)
    u = person()
    u.email_verified_at = None
    with pytest.raises(HTTPException) as e:
        run(spaces.start_own_space(user=u, db=None))
    assert e.value.status_code == 403
    u.email_verified_at = NOW
    monkeypatch.setattr(memberships, "membership_or_none", AsyncMock(return_value=mem(u.id, u)))
    with pytest.raises(HTTPException) as e:
        run(spaces.start_own_space(user=u, db=None))
    assert e.value.status_code == 409


def test_user_response_carries_the_space():
    u = person()
    u.created_at = NOW
    u.space_id = uuid.uuid4()
    assert auth_service.user_to_response(u)["space_id"] == str(u.space_id)
    u.space_id = None
    assert auth_service.user_to_response(u)["space_id"] is None


def test_own_space_happy_path_creates_membership_settings_and_audit(monkeypatch):
    monkeypatch.setattr(settings, "self_serve_spaces", True)
    u = person()
    u.created_at = NOW
    events = []
    created = mem(u.id, u, MemberRole.ENTERPRISE)
    monkeypatch.setattr(memberships, "membership_or_none", AsyncMock(return_value=None))
    create = AsyncMock(return_value=created)
    monkeypatch.setattr(memberships, "create_own_space", create)
    monkeypatch.setattr(spaces, "apply_space", AsyncMock())
    company = uuid.uuid4()
    db = BindingDb(str(company))
    monkeypatch.setattr(spaces, "bind_session_user", db.bind)
    u.space_id = company
    res = run(spaces.start_own_space(user=u, db=db))
    events = db.check()  # written under the new space's binding, then the company binding is back
    assert db.bound == str(company)
    create.assert_awaited_once()  # membership + aa_firm_settings row
    assert verify_token(res.token)["ws"] == str(u.id)
    assert events[0].enterprise_id == u.id and events[0].entity == "team_member"
    assert events[0].action == "create" and events[0].entity_id == str(u.id)
    db.commit.assert_awaited_once()
