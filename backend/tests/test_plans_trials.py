"""Free trials: email-verified, one per normalized address, no disposable domains, at most 3 per network a day."""

import hashlib
import uuid
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException
from sqlalchemy.dialects import postgresql

from app.auth.jwt import verify_token
from app.config import settings
from app.dependencies import _SESSION_FIRM_KEY, _SESSION_USER_KEY
from app.models.accounting import AASubscription
from app.models.membership import MemberRole, Membership
from app.models.plans import TrialClaim
from app.models.user import User, UserRole
from app.routers import admin, billing, spaces
from app.services import memberships
from app.services.plans import trials
from tests.test_spaces_routes import BindingDb

NOW = datetime(2026, 12, 19, 3, tzinfo=timezone.utc)
IP = "203.0.113.7"


def person(email="pat@example.test", verified=True, role=UserRole.UNVERIFIED):
    return User(id=uuid.uuid4(), email=email, role=role, is_active=True,
                email_verified_at=NOW if verified else None, password_changed_at=None, created_at=NOW)


def request(ip=IP):
    return SimpleNamespace(headers={"x-forwarded-for": ip}, client=SimpleNamespace(host="10.0.0.1"))


class Claims:
    """The trial_claims table for can_start: claimed addresses and claim times per ip hash."""

    def __init__(self, emails=(), ip_times=()):
        self.emails, self.ip_times = set(emails), list(ip_times)

    def install(self, monkeypatch):
        async def claimed(db, normalized):
            return normalized in self.emails

        async def recent(db, digest, since):
            return sum(1 for d, at in self.ip_times if d == digest and at > since)
        monkeypatch.setattr(trials, "_claimed", claimed)
        monkeypatch.setattr(trials, "_claims_from_ip", recent)


@pytest.fixture(autouse=True)
def _on(monkeypatch):
    monkeypatch.setattr(settings, "self_serve_spaces", True)


# --- can_start --------------------------------------------------------------------------------------------------

async def test_same_gmail_with_dots_and_tag_is_trial_used(monkeypatch):
    Claims(emails={"jdoe@gmail.com"}).install(monkeypatch)
    assert await trials.can_start("j.doe+1@gmail.com", IP, None, NOW) == "trial_used"
    assert await trials.can_start("j.doe+1@outlook.com", IP, None, NOW) is None


@pytest.mark.parametrize("email,refused", [
    ("x@mailinator.com", True), ("x@MAILINATOR.com", True), ("x@eu.mailinator.com", True),
    ("x@yopmail.com", True), ("x@10minutemail.com", True), ("x@guerrillamail.com", True),
    ("x@gmail.com", False), ("x@notmailinator.com", False), ("x@mailinator.com.ph", False),
])
async def test_disposable_domains_and_their_subdomains(monkeypatch, email, refused):
    Claims().install(monkeypatch)
    assert (await trials.can_start(email, IP, None, NOW) == "disposable") is refused


def test_disposable_list_is_plain_text_with_comments():
    domains = trials.disposable_domains()
    assert len(domains) >= 100
    assert {"mailinator.com", "guerrillamail.com", "10minutemail.com", "tempmail.com", "yopmail.com",
            "trashmail.com", "sharklasers.com"} <= domains
    assert all(d == d.strip().lower() and d and not d.startswith("#") for d in domains)


async def test_fourth_trial_from_one_network_in_a_day_is_ip_limit(monkeypatch):
    digest = trials.ip_hash(IP)
    claims = Claims(ip_times=[(digest, NOW - timedelta(hours=h)) for h in (1, 5, 23)])
    claims.install(monkeypatch)
    assert await trials.can_start("new@example.test", IP, None, NOW) == "ip_limit"
    claims.ip_times[-1] = (digest, NOW - timedelta(hours=25))  # a day old: no longer counted
    assert await trials.can_start("new@example.test", IP, None, NOW) is None
    assert await trials.can_start("new@example.test", "198.51.100.1", None, NOW) is None


def test_ip_hash_is_sha256_of_ip_and_jwt_secret():
    assert trials.ip_hash(IP) == hashlib.sha256((IP + settings.jwt_secret).encode()).hexdigest()


async def test_claim_queries_filter_by_email_and_by_ip_within_the_day():
    seen = []

    async def execute(statement):
        seen.append(statement.compile(dialect=postgresql.dialect()))
        return SimpleNamespace(scalar_one_or_none=lambda: None, scalar_one=lambda: 0)
    db = SimpleNamespace(execute=execute)
    assert await trials._claimed(db, "jdoe@gmail.com") is False
    assert await trials._claims_from_ip(db, "ab" * 32, NOW - timedelta(days=1)) == 0
    assert "trial_claims.normalized_email = " in str(seen[0]) and "jdoe@gmail.com" in seen[0].params.values()
    assert "trial_claims.ip_hash = " in str(seen[1]) and "trial_claims.created_at > " in str(seen[1])


# --- the route --------------------------------------------------------------------------------------------------

class TrialDb(BindingDb):
    def __init__(self, bound):
        super().__init__(bound)
        self.execute = AsyncMock()
        self.rollback = AsyncMock()


def ready(monkeypatch, claims=None):
    (claims or Claims()).install(monkeypatch)
    monkeypatch.setattr(memberships, "membership_or_none", AsyncMock(return_value=None))
    monkeypatch.setattr(spaces, "apply_space", AsyncMock())
    monkeypatch.setattr(trials, "_subscription", AsyncMock(return_value=None))


async def refused(user, db=None, ip=IP):
    with pytest.raises(HTTPException) as e:
        await billing.start_trial(request(ip), user=user, db=db or TrialDb(None))
    return e.value


async def test_route_is_404_when_self_serve_is_off(monkeypatch):
    monkeypatch.setattr(settings, "self_serve_spaces", False)
    assert (await refused(person())).status_code == 404


async def test_unverified_email_is_refused(monkeypatch):
    ready(monkeypatch)
    e = await refused(person(verified=False))
    assert e.status_code == 409 and e.detail == {"code": "unverified", "message": "Verify your email first."}


async def test_an_owner_is_refused(monkeypatch):
    ready(monkeypatch)
    u = person()
    monkeypatch.setattr(memberships, "membership_or_none", AsyncMock(return_value=Membership(
        firm_id=u.id, user_id=u.id, role=MemberRole.ENTERPRISE)))
    e = await refused(u)
    assert e.status_code == 409 and e.detail == {"code": "already_owner",
                                                  "message": "You already have your own space."}
    assert (await refused(person(role=UserRole.ADMIN))).detail["code"] == "already_owner"


@pytest.mark.parametrize("code,message,claims,email", [
    ("trial_used", "You've already had a free trial.", Claims(emails={"jdoe@gmail.com"}), "j.doe+1@gmail.com"),
    ("disposable", "Use a work or personal email to start a trial", Claims(), "x@mailinator.com"),
    ("ip_limit", "Too many trials from this network today. Try again tomorrow.",
     Claims(ip_times=[(trials.ip_hash(IP), datetime.now(timezone.utc))] * 3), "new@example.test"),
])
async def test_refusals_are_409_with_code_and_message(monkeypatch, code, message, claims, email):
    ready(monkeypatch, claims)
    e = await refused(person(email=email))
    assert e.status_code == 409 and e.detail == {"code": code, "message": message}


async def test_success_opens_the_space_with_a_30_day_trial_and_a_claim(monkeypatch):
    ready(monkeypatch)
    u = person(email="J.Doe+work@Gmail.com")
    elsewhere = uuid.uuid4()
    u.space_id = elsewhere
    created = Membership(firm_id=u.id, user_id=u.id, role=MemberRole.ENTERPRISE, is_active=True)
    create = AsyncMock(return_value=created)
    monkeypatch.setattr(memberships, "create_own_space", create)
    db = TrialDb(str(elsewhere))
    monkeypatch.setattr(spaces, "bind_session_user", db.bind)
    monkeypatch.setattr(trials, "bind_session_user", db.bind)
    before = datetime.now(timezone.utc)
    res = await billing.start_trial(request(), user=u, db=db)
    assert verify_token(res.token)["ws"] == str(u.id)
    create.assert_awaited_once()
    assert db.bound == str(elsewhere)  # the caller's binding is back
    rows = [row for row, _ in db.written]
    claim = next(r for r in rows if isinstance(r, TrialClaim))
    assert claim.normalized_email == "jdoe@gmail.com" and claim.user_id == u.id
    assert claim.ip_hash == trials.ip_hash(IP)
    sub = next(r for r in rows if isinstance(r, AASubscription))
    assert (sub.enterprise_id, sub.plan_key, sub.status, sub.seats) == (u.id, "trial", "trial", {"pro": 1})
    assert sub.cycle_anchor >= before and sub.trial_ends_at == sub.cycle_anchor + timedelta(days=30)
    firm_rows = [(row, bound) for row, bound in db.written if hasattr(row, "enterprise_id")]
    assert all(bound == str(u.id) for _, bound in firm_rows)  # subscription + audit under the new firm
    events = [(r.entity, r.action) for r, _ in firm_rows if r.__tablename__ == "aa_audit_events"]
    assert events == [("team_member", "create"), ("subscription", "create")]
    db.commit.assert_awaited_once()


async def test_a_claim_lost_to_a_race_is_trial_used(monkeypatch):
    from sqlalchemy.exc import IntegrityError
    ready(monkeypatch)
    db = TrialDb(None)
    db.flush = AsyncMock(side_effect=IntegrityError("insert", {}, Exception("duplicate")))
    e = await refused(person(), db=db)
    assert e.status_code == 409 and e.detail["code"] == "trial_used"
    db.rollback.assert_awaited_once()


# --- admin "Make firm" ------------------------------------------------------------------------------------------

async def test_admin_make_firm_starts_a_trial_without_a_claim(monkeypatch):
    target = person(email="firm@example.test")
    adm = person(email="admin@example.test", role=UserRole.ADMIN)
    db = TrialDb(str(adm.id))
    db.sync_session = SimpleNamespace(info={_SESSION_USER_KEY: str(adm.id), _SESSION_FIRM_KEY: str(adm.id)})
    monkeypatch.setattr(admin, "_user_or_404", AsyncMock(return_value=target))
    monkeypatch.setattr(memberships, "has_own_space", AsyncMock(return_value=False))
    monkeypatch.setattr(memberships, "create_own_space", AsyncMock())
    monkeypatch.setattr(trials, "bind_session_user", db.bind)
    monkeypatch.setattr(trials, "_subscription", AsyncMock(return_value=None))
    await admin.promote_to_firm(target.id, admin.PromoteFirmRequest(), db=db, _admin=adm)
    rows = [(row, bound) for row, bound in db.written]
    subs = [(r, b) for r, b in rows if isinstance(r, AASubscription)]
    assert len(subs) == 1 and subs[0][1] == str(target.id)
    assert subs[0][0].plan_key == "trial" and subs[0][0].status == "trial"
    assert not any(isinstance(r, TrialClaim) for r, _ in rows)
    trail = [(r.entity, b) for r, b in rows if getattr(r, "__tablename__", "") == "aa_audit_events"]
    assert ("subscription", str(target.id)) in trail
    assert db.bound == str(adm.id)


async def test_admin_make_firm_keeps_an_existing_subscription(monkeypatch):
    target = person(email="firm@example.test")
    adm = person(email="admin@example.test", role=UserRole.ADMIN)
    db = TrialDb(str(adm.id))
    db.sync_session = SimpleNamespace(info={_SESSION_USER_KEY: str(adm.id), _SESSION_FIRM_KEY: str(adm.id)})
    monkeypatch.setattr(admin, "_user_or_404", AsyncMock(return_value=target))
    monkeypatch.setattr(memberships, "has_own_space", AsyncMock(return_value=False))
    monkeypatch.setattr(memberships, "create_own_space", AsyncMock())
    monkeypatch.setattr(trials, "bind_session_user", db.bind)
    monkeypatch.setattr(trials, "_subscription", AsyncMock(return_value=AASubscription(plan_key="custom")))
    await admin.promote_to_firm(target.id, admin.PromoteFirmRequest(), db=db, _admin=adm)
    assert not any(isinstance(r, AASubscription) for r, _ in db.written)


async def test_a_firm_that_already_has_a_subscription_gets_no_trial_and_nothing_is_written(monkeypatch):
    ready(monkeypatch)
    monkeypatch.setattr(trials, "_subscription", AsyncMock(return_value=AASubscription(plan_key="custom")))
    monkeypatch.setattr(memberships, "create_own_space", AsyncMock(return_value=Membership(
        firm_id=uuid.uuid4(), user_id=uuid.uuid4(), role=MemberRole.ENTERPRISE, is_active=True)))
    db = TrialDb(None)
    monkeypatch.setattr(spaces, "bind_session_user", db.bind)
    e = await refused(person(), db=db)
    assert e.status_code == 409 and e.detail == {"code": "already_owner", "message": "You already have your own space."}
    db.rollback.assert_awaited_once()
    db.commit.assert_not_awaited()
    assert not any(isinstance(r, AASubscription) for r, _ in db.written)


async def test_grant_trial_clears_the_binding_when_there_was_none(monkeypatch):
    db = TrialDb(None)
    db.sync_session = SimpleNamespace(info={})

    async def bind(_db, user_id, firm_id=None):
        db.sync_session.info.update({_SESSION_USER_KEY: str(user_id), _SESSION_FIRM_KEY: str(firm_id)})
    monkeypatch.setattr(trials, "bind_session_user", bind)
    monkeypatch.setattr(trials, "_subscription", AsyncMock(return_value=None))
    firm_id = uuid.uuid4()
    await trials.grant_trial(db, firm_id, person(role=UserRole.ADMIN), NOW)
    assert db.sync_session.info == {}
    cleared = str(db.execute.await_args_list[-1].args[0])
    assert "set_config('app.current_user_id', ''" in cleared and "set_config('app.current_firm_id', ''" in cleared


async def test_grant_trial_restores_the_binding_even_when_it_fails(monkeypatch):
    db = TrialDb("admin")
    db.sync_session = SimpleNamespace(info={_SESSION_USER_KEY: "admin", _SESSION_FIRM_KEY: "admin"})
    monkeypatch.setattr(trials, "bind_session_user", db.bind)
    monkeypatch.setattr(trials, "_subscription", AsyncMock(side_effect=RuntimeError("db down")))
    with pytest.raises(RuntimeError):
        await trials.grant_trial(db, uuid.uuid4(), person(role=UserRole.ADMIN), NOW)
    assert db.bound == "admin"
