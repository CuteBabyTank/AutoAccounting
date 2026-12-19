"""Invite routes: the team side (create / resend / revoke) and the invitee side (look up, accept)."""

import uuid
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException

from app.auth.jwt import verify_token
from app.config import settings
from app.models.membership import Invite, MemberRole, Membership
from app.models.user import User, UserRole
from app.routers import invites as invite_routes
from app.routers import spaces, team
from app.services import features, invites, memberships
from tests.test_spaces_routes import BindingDb

NOW = datetime.now(timezone.utc)


def person(email="ana@firm.ph", role=UserRole.UNVERIFIED, **kw):
    return User(id=kw.pop("id", None) or uuid.uuid4(), email=email, role=role, is_active=kw.pop("is_active", True),
                email_verified_at=kw.pop("verified", NOW), password_changed_at=None, created_at=NOW, **kw)


def an_invite(firm_id, **kw):
    values = dict(id=uuid.uuid4(), firm_id=firm_id, email="ana@firm.ph", role=MemberRole.EMPLOYEE,
                  token_hash="a" * 64, invited_by=firm_id, expires_at=NOW + timedelta(days=7), created_at=NOW,
                  accepted_at=None, accepted_user_id=None, revoked_at=None)
    values.update(kw)
    return Invite(**values)


@pytest.fixture(autouse=True)
def _fresh_limits(monkeypatch):
    for limiter in (invites.invite_firm_limiter, invites.invite_address_limiter, invite_routes.invite_ip_limiter):
        limiter._attempts.clear()
    monkeypatch.setattr(invites.email_service, "ready", lambda: True)
    monkeypatch.setattr(invites.email_service, "send", AsyncMock())
    monkeypatch.setattr(invites, "_check_seat", AsyncMock())  # seats: tests/test_plans_seats.py


def ctx_for(role=UserRole.ENTERPRISE):
    owner = person(email="boss@firm.ph", role=UserRole.ENTERPRISE, organization_name="Boss & Co")
    caller = owner if role == UserRole.ENTERPRISE else person(email="mgr@firm.ph", role=role)
    return SimpleNamespace(enterprise=owner, caller=caller)


class Db(BindingDb):
    def __init__(self, bound):
        super().__init__(bound)
        self.execute = AsyncMock()

    def check(self):
        """Firm-data rows (with enterprise_id) must flush under their firm; invites/memberships have no RLS."""
        firm_rows = [(row, bound) for row, bound in self.written if hasattr(row, "enterprise_id")]
        assert firm_rows and all(bound == str(row.enterprise_id) for row, bound in firm_rows), self.written
        return [row for row, _ in firm_rows]


# --- team side --------------------------------------------------------------------------------------------------

def test_invite_route_refuses_manager_inviting_manager():
    ctx = ctx_for(UserRole.MANAGER)
    import asyncio
    with pytest.raises(HTTPException) as e:
        asyncio.run(team.create_invite(team.InviteRequest(email="x@y.ph", role="manager"), db=None, ctx=ctx))
    assert e.value.status_code == 403


async def test_invite_already_member_conflicts(monkeypatch):
    ctx = ctx_for()
    monkeypatch.setattr(invites, "_member_with_email", AsyncMock(return_value=True))
    with pytest.raises(HTTPException) as e:
        await team.create_invite(team.InviteRequest(email=" Ana@Firm.ph ", role="employee"), db=Db(None), ctx=ctx)
    assert e.value.status_code == 409 and e.value.detail == "ana@firm.ph is already in your team."


async def test_create_invite_stores_only_the_hash_and_audits(monkeypatch):
    ctx = ctx_for()
    monkeypatch.setattr(invites, "_member_with_email", AsyncMock(return_value=False))
    monkeypatch.setattr(invites, "_revoke_earlier", AsyncMock())
    monkeypatch.setattr(invites, "_pending_for", AsyncMock(return_value=[]))
    db = Db(str(ctx.enterprise.id))
    out = await team.create_invite(team.InviteRequest(email="Ana@firm.ph", role="manager"), db=db, ctx=ctx)
    events = db.check()
    stored = [r for r, _ in db.written if isinstance(r, Invite)]
    assert len(stored) == 1 and len(stored[0].token_hash) == 64 and stored[0].email == "ana@firm.ph"
    assert out["email"] == "ana@firm.ph" and out["role"] == "manager" and out["sent"] is True
    assert "link" not in out and "token" not in out
    assert events and events[0].action == "create" and "token_hash" not in events[0].after
    send = invites.email_service.send
    send.assert_awaited_once()
    to, subject, text = send.await_args.args
    assert to == "ana@firm.ph" and subject == "You're invited to join a team on AutoAccounting"
    assert "A team member invited you to join Boss & Co" in text and "boss" not in text.split("http")[0]
    assert "/invite?token=" in text and "This link expires in 7 days." in text and "Boss & Co" in text
    assert "If you weren't expecting this, you can ignore it." in text
    assert invites.hash_token(text.split("token=")[1].split()[0]) == stored[0].token_hash


async def test_invite_in_production_without_email_is_refused(monkeypatch):
    monkeypatch.setattr(invites.email_service, "ready", lambda: False)
    monkeypatch.setattr(settings, "environment", "production")
    with pytest.raises(HTTPException) as e:
        await team.create_invite(team.InviteRequest(email="a@b.ph", role="employee"), db=Db(None), ctx=ctx_for())
    assert e.value.status_code == 503 and e.value.detail == "Email isn't set up yet, so invites can't be sent."


async def test_invite_in_development_without_email_returns_the_link(monkeypatch):
    monkeypatch.setattr(invites.email_service, "ready", lambda: False)
    monkeypatch.setattr(settings, "environment", "development")
    monkeypatch.setattr(invites, "_member_with_email", AsyncMock(return_value=False))
    monkeypatch.setattr(invites, "_revoke_earlier", AsyncMock())
    monkeypatch.setattr(invites, "_pending_for", AsyncMock(return_value=[]))
    ctx = ctx_for()
    out = await team.create_invite(team.InviteRequest(email="a@b.ph", role="employee"), db=Db(str(ctx.enterprise.id)),
                                   ctx=ctx)
    assert "/invite?token=" in out["link"] and out["sent"] is False
    invites.email_service.send.assert_not_awaited()


async def test_paused_firm_cannot_invite():
    ctx = ctx_for()
    ctx.enterprise.platform_disabled_at = NOW
    with pytest.raises(HTTPException) as e:
        await team.create_invite(team.InviteRequest(email="a@b.ph", role="employee"), db=Db(None), ctx=ctx)
    assert e.value.status_code == 403


async def test_invites_are_rate_limited_per_address(monkeypatch):
    ctx = ctx_for()
    monkeypatch.setattr(invites, "_member_with_email", AsyncMock(return_value=False))
    monkeypatch.setattr(invites, "_revoke_earlier", AsyncMock())
    monkeypatch.setattr(invites, "_pending_for", AsyncMock(return_value=[]))
    for _ in range(3):
        await team.create_invite(team.InviteRequest(email="a@b.ph", role="employee"),
                                 db=Db(str(ctx.enterprise.id)), ctx=ctx)
    with pytest.raises(HTTPException) as e:
        await team.create_invite(team.InviteRequest(email="A@b.ph", role="employee"),
                                 db=Db(str(ctx.enterprise.id)), ctx=ctx)
    assert e.value.status_code == 429 and e.value.detail == "Too many invites. Try again later."
    await team.create_invite(team.InviteRequest(email="other@b.ph", role="employee"),
                             db=Db(str(ctx.enterprise.id)), ctx=ctx)


async def test_resend_replaces_the_token(monkeypatch):
    ctx = ctx_for()
    inv = an_invite(ctx.enterprise.id, expires_at=NOW + timedelta(days=1))
    old_hash, old_expiry = inv.token_hash, inv.expires_at
    monkeypatch.setattr(invites, "_invite_for_id", AsyncMock(return_value=inv))
    db = Db(str(ctx.enterprise.id))
    out = await team.resend_invite(inv.id, db=db, ctx=ctx)
    assert inv.token_hash != old_hash and len(inv.token_hash) == 64 and inv.expires_at > old_expiry
    assert out["id"] == str(inv.id)
    events = db.check()
    assert events[0].entity == "team_invite" and events[0].action == "resend"
    assert "token_hash" not in events[0].after and "token_hash" not in events[0].before
    text = invites.email_service.send.await_args.args[2]
    assert invites.hash_token(text.split("token=")[1].split()[0]) == inv.token_hash


async def test_resend_refuses_used_invites_and_managers_resending_manager_invites(monkeypatch):
    ctx = ctx_for()
    monkeypatch.setattr(invites, "_invite_for_id", AsyncMock(return_value=an_invite(ctx.enterprise.id,
                                                                                     accepted_at=NOW)))
    with pytest.raises(HTTPException) as e:
        await team.resend_invite(uuid.uuid4(), db=Db(None), ctx=ctx)
    assert e.value.status_code == 409
    mctx = ctx_for(UserRole.MANAGER)
    monkeypatch.setattr(invites, "_invite_for_id", AsyncMock(return_value=an_invite(mctx.enterprise.id,
                                                                                     role=MemberRole.MANAGER)))
    with pytest.raises(HTTPException) as e:
        await team.resend_invite(uuid.uuid4(), db=Db(None), ctx=mctx)
    assert e.value.status_code == 403
    monkeypatch.setattr(invites, "_invite_for_id", AsyncMock(return_value=None))
    with pytest.raises(HTTPException) as e:
        await team.resend_invite(uuid.uuid4(), db=Db(None), ctx=ctx)
    assert e.value.status_code == 404


async def test_revoke_sets_revoked_and_audits(monkeypatch):
    ctx = ctx_for()
    inv = an_invite(ctx.enterprise.id)
    monkeypatch.setattr(invites, "_invite_for_id", AsyncMock(return_value=inv))
    db = Db(str(ctx.enterprise.id))
    res = await team.revoke_invite(inv.id, db=db, ctx=ctx)
    assert res.status_code == 204 and inv.revoked_at is not None
    events = db.check()
    assert events[0].entity == "team_invite" and events[0].action == "delete"


def test_invite_routes_are_feature_mapped():
    for method in ("GET", "POST"):
        assert features.feature_for_route(method, "/api/team/invites") == "team"
    assert features.feature_for_route("POST", "/api/team/invites/3f0c/resend") == "team"
    assert features.feature_for_route("DELETE", "/api/team/invites/3f0c") == "team"


# --- invitee side -----------------------------------------------------------------------------------------------

def _request():
    return SimpleNamespace(headers={}, client=SimpleNamespace(host="203.0.113.9"))


async def test_public_lookup_masks_the_email(monkeypatch):
    owner = person(email="boss@firm.ph", role=UserRole.ENTERPRISE, organization_name="Boss & Co")
    inv = an_invite(owner.id)
    monkeypatch.setattr(invites, "_invite_for_token", AsyncMock(return_value=inv))
    monkeypatch.setattr(invites, "_users", AsyncMock(return_value={owner.id: owner}))
    out = await invite_routes.get_invite("x" * 43, _request(), SimpleNamespace(headers={}), db=None)
    assert out == {"firm_name": "Boss & Co", "inviter_name": "A team member", "role": "employee",
                   "email_masked": "a••••@firm.ph", "expires_at": inv.expires_at, "problem": None}


async def test_public_lookup_shows_a_paused_firm(monkeypatch):
    owner = person(email="boss@firm.ph", role=UserRole.ENTERPRISE, is_active=False)
    monkeypatch.setattr(invites, "_invite_for_token", AsyncMock(return_value=an_invite(owner.id)))
    monkeypatch.setattr(invites, "_users", AsyncMock(return_value={owner.id: owner}))
    out = await invite_routes.get_invite("x" * 43, _request(), SimpleNamespace(headers={}), db=None)
    assert out["problem"] == "firm_unavailable"


@pytest.mark.parametrize("token", ["x" * 43, "not a token", "y" * 500])
async def test_public_lookup_unknown_is_one_404(monkeypatch, token):
    monkeypatch.setattr(invites, "_invite_for_token", AsyncMock(return_value=None))
    with pytest.raises(HTTPException) as e:
        await invite_routes.get_invite(token, _request(), SimpleNamespace(headers={}), db=None)
    assert (e.value.status_code, e.value.detail) == (404, "This invite link isn't valid.")


async def test_public_lookup_is_ip_limited(monkeypatch):
    monkeypatch.setattr(invites, "_invite_for_token", AsyncMock(return_value=None))
    for _ in range(30):
        with pytest.raises(HTTPException):
            await invite_routes.get_invite("x", _request(), SimpleNamespace(headers={}), db=None)
    with pytest.raises(HTTPException) as e:
        await invite_routes.get_invite("x", _request(), SimpleNamespace(headers={}), db=None)
    assert e.value.status_code == 429


def _accepting(monkeypatch, inv, *, existing=None, owner=None):
    monkeypatch.setattr(invites, "_invite_for_token", AsyncMock(return_value=inv))
    owner = owner or person(email="boss@firm.ph", role=UserRole.ENTERPRISE, id=inv.firm_id)
    monkeypatch.setattr(invites, "_users", AsyncMock(return_value={owner.id: owner}))
    monkeypatch.setattr(memberships, "membership_or_none", AsyncMock(return_value=existing))
    monkeypatch.setattr(memberships, "sync_user_row", AsyncMock())
    monkeypatch.setattr(spaces, "apply_space", AsyncMock())

    async def add(db, firm_id, user, role):
        return Membership(id=uuid.uuid4(), firm_id=firm_id, user_id=user.id, role=role, access=None,
                          is_active=True, suspended_with_firm=False, created_at=NOW, removed_at=None)

    monkeypatch.setattr(memberships, "add_member", AsyncMock(side_effect=add))


async def test_accept_returns_token_for_the_firm(monkeypatch):
    firm = uuid.uuid4()
    inv = an_invite(firm, role=MemberRole.MANAGER)
    _accepting(monkeypatch, inv)
    u = person(email="Ana@Firm.ph")
    other = uuid.uuid4()
    u.space_id = other  # acting in another space when accepting
    db = Db(str(other))
    monkeypatch.setattr(invites, "bind_session_user", db.bind)
    res = await invite_routes.accept_invite("x" * 43, user=u, db=db)
    assert verify_token(res.token)["ws"] == str(firm)
    memberships.add_member.assert_awaited_once()
    assert memberships.add_member.await_args.args[3] == MemberRole.MANAGER
    assert inv.accepted_at is not None and inv.accepted_user_id == u.id
    events = db.check()  # every audit row written while bound to the invited firm
    assert db.bound == str(other)
    assert [(e.entity, e.action) for e in events] == [("team_member", "create"), ("team_invite", "update")]
    assert all(e.enterprise_id == firm for e in events)
    db.commit.assert_awaited_once()


async def test_accept_with_a_live_membership_marks_used_without_a_duplicate(monkeypatch):
    firm = uuid.uuid4()
    inv = an_invite(firm)
    u = person()
    existing = Membership(id=uuid.uuid4(), firm_id=firm, user_id=u.id, role=MemberRole.EMPLOYEE, access=None,
                          is_active=True, suspended_with_firm=False, created_at=NOW, removed_at=None)
    _accepting(monkeypatch, inv, existing=existing)
    db = Db(None)
    monkeypatch.setattr(invites, "bind_session_user", db.bind)
    res = await invite_routes.accept_invite("x" * 43, user=u, db=db)
    assert verify_token(res.token)["ws"] == str(firm)
    memberships.add_member.assert_not_awaited()
    assert inv.accepted_at is not None
    assert [(e.entity, e.action) for e in db.check()] == [("team_invite", "update")]


async def test_accept_by_wrong_account_shows_masked_email(monkeypatch):
    inv = an_invite(uuid.uuid4())
    _accepting(monkeypatch, inv)
    with pytest.raises(HTTPException) as e:
        await invite_routes.accept_invite("x" * 43, user=person(email="bob@firm.ph"), db=Db(None))
    assert e.value.status_code == 409 and e.value.detail["code"] == "wrong_account"
    assert "a••••@firm.ph" in e.value.detail["message"] and "ana@firm.ph" not in e.value.detail["message"]
    assert inv.accepted_at is None


async def test_accept_into_a_paused_firm_is_refused(monkeypatch):
    inv = an_invite(uuid.uuid4())
    _accepting(monkeypatch, inv, owner=person(email="boss@firm.ph", role=UserRole.ENTERPRISE, id=inv.firm_id,
                                             is_active=False))
    with pytest.raises(HTTPException) as e:
        await invite_routes.accept_invite("x" * 43, user=person(), db=Db(None))
    assert e.value.status_code == 409
    assert e.value.detail == {"code": "firm_unavailable", "message": "This firm's account is paused."}
    memberships.add_member.assert_not_awaited()


async def test_accept_unknown_token_is_404(monkeypatch):
    monkeypatch.setattr(invites, "_invite_for_token", AsyncMock(return_value=None))
    with pytest.raises(HTTPException) as e:
        await invite_routes.accept_invite("x" * 43, user=person(), db=Db(None))
    assert e.value.status_code == 404


async def test_admin_cannot_accept(monkeypatch):
    _accepting(monkeypatch, an_invite(uuid.uuid4()))
    with pytest.raises(HTTPException) as e:
        await invite_routes.accept_invite("x" * 43, user=person(role=UserRole.ADMIN), db=Db(None))
    assert e.value.status_code == 409 and e.value.detail["code"] == "admin"


async def test_my_invites_need_a_verified_email(monkeypatch):
    finder = AsyncMock(return_value=[])
    monkeypatch.setattr(invites, "_live_for_email", finder)
    assert await invite_routes.my_invites(user=person(verified=None), db=None) == []
    finder.assert_not_awaited()


async def test_accept_mine_checks_the_address(monkeypatch):
    firm = uuid.uuid4()
    inv = an_invite(firm)
    _accepting(monkeypatch, inv)
    monkeypatch.setattr(invites, "_invite_for_mine", AsyncMock(return_value=inv))
    u = person(email="ANA@firm.ph")
    db = Db(None)
    monkeypatch.setattr(invites, "bind_session_user", db.bind)
    res = await invite_routes.accept_mine(inv.id, user=u, db=db)
    assert verify_token(res.token)["ws"] == str(firm)
    assert invites._invite_for_mine.await_args.args[2] == "ana@firm.ph"
    monkeypatch.setattr(invites, "_invite_for_mine", AsyncMock(return_value=None))
    with pytest.raises(HTTPException) as e:
        await invite_routes.accept_mine(inv.id, user=u, db=Db(None))
    assert e.value.status_code == 404


# --- review round 1 -----------------------------------------------------------------------------------------------

async def test_admin_space_cannot_invite():
    admin = person(email="root@platform.ph", role=UserRole.ADMIN)
    ctx = SimpleNamespace(enterprise=admin, caller=admin)
    with pytest.raises(HTTPException) as e:
        await team.create_invite(team.InviteRequest(email="a@b.ph", role="employee"), db=Db(None), ctx=ctx)
    assert e.value.status_code == 403
    with pytest.raises(HTTPException) as e:
        await team.resend_invite(uuid.uuid4(), db=Db(None), ctx=ctx)
    assert e.value.status_code == 403
    with pytest.raises(HTTPException):
        invites.require_sendable(admin)


async def test_an_admin_space_cannot_be_joined_or_shown(monkeypatch):
    firm = uuid.uuid4()
    inv = an_invite(firm)
    admin_owner = person(email="root@platform.ph", role=UserRole.ADMIN, id=firm)
    _accepting(monkeypatch, inv, owner=admin_owner)
    with pytest.raises(HTTPException) as e:
        await invite_routes.accept_invite("x" * 43, user=person(), db=Db(None))
    assert e.value.detail["code"] == "firm_unavailable"
    memberships.add_member.assert_not_awaited()
    out = await invite_routes.get_invite("x" * 43, _request(), SimpleNamespace(headers={}), db=None)
    assert out["problem"] == "firm_unavailable"
    monkeypatch.setattr(invites, "_live_for_email", AsyncMock(return_value=[inv]))
    assert await invite_routes.my_invites(user=person(), db=None) == []


async def test_email_names_are_cleaned(monkeypatch):
    ctx = ctx_for()
    ctx.enterprise.organization_name = "Boss\nCo see https://evil.example/pay"
    ctx.caller.nickname = "Ana\r\nBcc: www.evil"
    monkeypatch.setattr(invites, "_member_with_email", AsyncMock(return_value=False))
    monkeypatch.setattr(invites, "_revoke_earlier", AsyncMock())
    monkeypatch.setattr(invites, "_pending_for", AsyncMock(return_value=[]))
    await team.create_invite(team.InviteRequest(email="a@b.ph", role="employee"), db=Db(str(ctx.enterprise.id)),
                             ctx=ctx)
    _, subject, text = invites.email_service.send.await_args.args
    assert subject == invites.SUBJECT
    assert text.startswith("Ana Bcc: invited you to join Boss Co see on AutoAccounting.")
    assert "evil" not in text


def _rows(*rows):
    return SimpleNamespace(scalars=lambda: SimpleNamespace(all=lambda: list(rows)))


async def test_manager_reinvite_keeps_the_owners_manager_invite(monkeypatch):
    mctx = ctx_for(UserRole.MANAGER)
    owners = an_invite(mctx.enterprise.id, role=MemberRole.MANAGER)
    monkeypatch.setattr(invites, "_member_with_email", AsyncMock(return_value=False))
    db = Db(str(mctx.enterprise.id))
    db.execute = AsyncMock(return_value=_rows(owners))  # _revoke_earlier's live invites for this address
    with pytest.raises(HTTPException) as e:
        await team.create_invite(team.InviteRequest(email="ana@firm.ph", role="employee"), db=db, ctx=mctx)
    assert e.value.status_code == 409 and e.value.detail == invites.PENDING_ELSEWHERE
    assert owners.revoked_at is None and not db.written and not db.pending


async def test_pending_invite_conflict_spends_no_quota(monkeypatch):
    mctx = ctx_for(UserRole.MANAGER)
    owners = an_invite(mctx.enterprise.id, role=MemberRole.MANAGER)
    monkeypatch.setattr(invites, "_member_with_email", AsyncMock(return_value=False))
    for _ in range(5):  # more than the address's 3 per hour
        db = Db(str(mctx.enterprise.id))
        db.execute = AsyncMock(return_value=_rows(owners))
        with pytest.raises(HTTPException) as e:
            await team.create_invite(team.InviteRequest(email="ana@firm.ph", role="employee"), db=db, ctx=mctx)
        assert e.value.status_code == 409
    firm_key = str(mctx.enterprise.id)
    assert not invites.invite_firm_limiter._attempts.get(firm_key)
    assert not invites.invite_address_limiter._attempts.get(f"{firm_key}:ana@firm.ph")


async def test_manager_reinvite_replaces_an_employee_invite(monkeypatch):
    mctx = ctx_for(UserRole.MANAGER)
    earlier = an_invite(mctx.enterprise.id, role=MemberRole.EMPLOYEE)
    expired_mgr = an_invite(mctx.enterprise.id, role=MemberRole.MANAGER, expires_at=NOW - timedelta(days=1))
    monkeypatch.setattr(invites, "_member_with_email", AsyncMock(return_value=False))
    db = Db(str(mctx.enterprise.id))
    db.execute = AsyncMock(return_value=_rows(earlier, expired_mgr))
    await team.create_invite(team.InviteRequest(email="ana@firm.ph", role="employee"), db=db, ctx=mctx)
    assert earlier.revoked_at is not None and expired_mgr.revoked_at is None
    actions = [(e.action, e.reason) for e in db.check() if e.entity == "team_invite"]
    assert actions == [("delete", "replaced"), ("create", "")]
