"""A token whose space is gone can still list spaces and switch (recovery routes only)."""

import uuid
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from app import dependencies
from app.dependencies import get_current_user, get_current_user_any_space
from app.models.membership import MemberRole
from app.models.user import UserRole
from tests.test_spaces_session import StubDB, _m, _user

CREDS = SimpleNamespace(credentials="token")


@pytest.fixture
def stale(monkeypatch):
    user = _user(UserRole.ENTERPRISE)
    gone = uuid.uuid4()
    monkeypatch.setattr(dependencies, "verify_token", lambda t: {"sub": str(user.id), "ws": str(gone), "pwd": 0})

    async def active(db, payload):
        return user

    monkeypatch.setattr(dependencies, "_get_active_user", active)
    monkeypatch.setattr(dependencies.global_user_limiter, "check_and_record", lambda k: True)
    return user, gone


@pytest.mark.asyncio
async def test_stale_space_is_refused_on_normal_routes(stale):
    user, gone = stale
    db = StubDB([_m(user.id, user.id, MemberRole.ENTERPRISE)])
    with pytest.raises(HTTPException) as e:
        await get_current_user(CREDS, db)
    assert e.value.status_code == 403 and e.value.detail["code"] == "space_gone"


@pytest.mark.asyncio
async def test_stale_space_falls_back_to_the_default_on_recovery_routes(stale):
    user, gone = stale
    db = StubDB([_m(user.id, user.id, MemberRole.ENTERPRISE)])
    got = await get_current_user_any_space(CREDS, db)
    assert got.space_id == user.id


@pytest.mark.asyncio
async def test_recovery_route_with_a_live_space_acts_in_it(stale, monkeypatch):
    user, _ = stale
    firm = uuid.uuid4()
    monkeypatch.setattr(dependencies, "verify_token", lambda t: {"sub": str(user.id), "ws": str(firm), "pwd": 0})
    db = StubDB([_m(user.id, user.id, MemberRole.ENTERPRISE), _m(firm, user.id, MemberRole.EMPLOYEE)])
    got = await get_current_user_any_space(CREDS, db)
    assert got.space_id == firm


@pytest.mark.asyncio
async def test_switch_to_a_gone_space_is_still_refused(stale):
    from app.routers import spaces
    user, gone = stale
    db = StubDB([_m(user.id, user.id, MemberRole.ENTERPRISE)])
    got = await get_current_user_any_space(CREDS, db)
    with pytest.raises(HTTPException) as e:
        await spaces.switch_space(spaces.SwitchRequest(firm_id=gone), user=got, db=db)
    assert e.value.status_code == 403 and e.value.detail["code"] == "space_gone"


def test_recovery_dependency_only_on_list_and_switch():
    from app.routers import spaces
    users = {r.path: r.dependant.dependencies for r in spaces.router.routes}
    calls = {p: {d.call for d in deps} for p, deps in users.items()}
    assert get_current_user_any_space in calls["/spaces"]
    assert get_current_user_any_space in calls["/switch"]
    assert all(get_current_user_any_space not in c for p, c in calls.items() if p not in ("/spaces", "/switch"))


@pytest.mark.asyncio
async def test_auth_config_reports_self_serve(monkeypatch):
    from app.routers import auth

    class Db:
        async def execute(self, *a, **k):
            return SimpleNamespace(first=lambda: None)

    for flag in (True, False):
        monkeypatch.setattr(auth.settings, "self_serve_spaces", flag)
        assert (await auth.auth_config(Db()))["self_serve_spaces"] is flag
