"""Seats on invites: personal plans can't add people; Company / Custom invites need a free seat at their level."""

import uuid
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException
from sqlalchemy import create_engine

from app.models.membership import Invite, MemberRole, Membership
from app.models.user import User, UserRole
from app.routers import team
from app.schemas.auth import InviteRequest
from app.services import invites, memberships
from app.services.plans import allowance
from app.services.plans.compute import PlanView, SubView

NOW = datetime.now(timezone.utc)
SEATS = {"pro": {"pages": 2000, "casper_tokens": 600_000, "price_month_cents": 2200},
         "max": {"pages": 10_000, "casper_tokens": 3_000_000, "price_month_cents": 9000}}
COMPANY = PlanView("company", "seats", seat_levels=SEATS, min_seats=2)
PRO = PlanView("pro", "personal", pages=2000, casper_tokens=600_000)
TRIAL = PlanView("trial", "personal", pages=1000, casper_tokens=600_000)
CUSTOM = PlanView("custom", "custom")


def company(**seats):
    return SubView("company", "active", seats=seats)


# --- pure rule --------------------------------------------------------------------------------------------------

@pytest.mark.parametrize("sub,plan", [
    (SubView("pro", "active"), PRO), (SubView("trial", "trial", trial_ends_at=NOW + timedelta(days=3)), TRIAL),
    (SubView("max", "lapsed"), PRO), (None, None),
])
def test_personal_plans_refuse_with_upgrade(sub, plan):
    assert invites.seat_refusal(sub, plan, "pro", 0, NOW) == {
        "code": "upgrade", "message": "Upgrade to Company to add people"}


def test_company_needs_a_free_seat_at_the_level():
    sub = company(pro=2)
    assert invites.seat_refusal(sub, COMPANY, "pro", 1, NOW) is None
    assert invites.seat_refusal(sub, COMPANY, "pro", 2, NOW) == {
        "code": "no_seat", "message": "No free Pro seat. Add a seat to invite someone.", "level": "pro",
        "price_month_cents": 2200}
    assert invites.seat_refusal(sub, COMPANY, "max", 0, NOW) == {
        "code": "no_seat", "message": "No free Max seat. Add a seat to invite someone.", "level": "max",
        "price_month_cents": 9000}
    assert invites.seat_refusal(company(pro=2, max=1), COMPANY, "max", 0, NOW) is None


def test_custom_has_only_pro_seats_and_no_price():
    sub = SubView("custom", "custom", custom_limits={"seats": 3, "pages": 2000, "casper_tokens": 600_000})
    assert invites.seat_refusal(sub, CUSTOM, "pro", 2, NOW) is None
    assert invites.seat_refusal(sub, CUSTOM, "pro", 3, NOW) == {
        "code": "no_seat", "message": "No free Pro seat. Add a seat to invite someone.", "level": "pro"}
    assert invites.seat_refusal(sub, CUSTOM, "max", 0, NOW)["code"] == "no_seat"


def test_notice_after_leaving_custom_keeps_custom_seats():
    sub = SubView("pro", "active", custom_limits={"seats": 3, "pages": 2000},
                  pending_change={"plan_key": "pro", "at": (NOW + timedelta(days=10)).isoformat()})
    assert invites.seat_refusal(sub, PRO, "pro", 2, NOW) is None
    over = SubView("pro", "active", custom_limits={"seats": 3}, pending_change={"plan_key": "pro",
                   "at": (NOW - timedelta(days=1)).isoformat()})
    assert invites.seat_refusal(over, PRO, "pro", 0, NOW)["code"] == "upgrade"


# --- counting seats against real predicates (SQLite double) -----------------------------------------------------

class SeatDb:
    """memberships + invites in SQLite, so the real count queries (and their WHERE clauses) run."""

    def __init__(self):
        self.engine = create_engine("sqlite://")
        self.sql = self.engine.connect()
        for model in (User, Membership, Invite):  # untyped columns: only the storage is substituted
            columns = ", ".join(f'"{c.name}"' for c in model.__table__.columns)
            self.sql.exec_driver_sql(f"CREATE TABLE {model.__tablename__} ({columns})")
        self.added = []

    def member(self, firm, level="pro", removed=False, created=0):
        user = uuid.uuid4() if created or firm is None else firm
        self.sql.execute(Membership.__table__.insert().values(
            id=uuid.uuid4(), firm_id=firm, user_id=user, role=MemberRole.EMPLOYEE, is_active=True,
            suspended_with_firm=False, seat_level=level, created_at=NOW,
            removed_at=NOW if removed else None))

    def invite(self, firm, level="pro", expired=False, revoked=False, accepted=False, email=None):
        row_id = uuid.uuid4()
        self.sql.execute(Invite.__table__.insert().values(
            id=row_id, firm_id=firm, email=email or f"{row_id.hex[:6]}@x.test", role=MemberRole.EMPLOYEE,
            token_hash=uuid.uuid4().hex + uuid.uuid4().hex, seat_level=level, created_at=NOW,
            expires_at=NOW - timedelta(hours=1) if expired else NOW + timedelta(days=7),
            revoked_at=NOW if revoked else None, accepted_at=NOW if accepted else None))
        return row_id

    async def execute(self, statement, params=None):
        return self.sql.execute(statement)

    def add(self, row):
        self.added.append(row)

    async def flush(self):
        pass

    def close(self):
        self.sql.close()
        self.engine.dispose()


@pytest.fixture
def seat_db():
    db = SeatDb()
    yield db
    db.close()


def owner_of(firm_id):
    return User(id=firm_id, email="boss@firm.test", role=UserRole.ENTERPRISE, is_active=True,
                email_verified_at=NOW, password_changed_at=None, created_at=NOW)


def plan_is(monkeypatch, sub, plan):
    async def load(db, firm_id):
        return sub, plan
    monkeypatch.setattr(allowance, "load", load)


@pytest.fixture(autouse=True)
def _quiet(monkeypatch):
    invites.invite_firm_limiter._attempts.clear()
    invites.invite_address_limiter._attempts.clear()
    monkeypatch.setattr(invites, "_member_with_email", AsyncMock(return_value=False))


async def invite(db, firm, level="pro", email="new@x.test"):
    return await invites.create_invite(db, firm=firm, caller=firm, email=email, role=MemberRole.EMPLOYEE, now=NOW,
                                       seat_level=level)


async def refusal(db, firm, level="pro", email="new@x.test"):
    with pytest.raises(HTTPException) as e:
        await invite(db, firm, level, email)
    return e.value


async def test_pro_plan_invite_is_upgrade_before_any_quota(monkeypatch, seat_db):
    firm = owner_of(uuid.uuid4())
    plan_is(monkeypatch, SubView("pro", "active"), PRO)
    e = await refusal(seat_db, firm)
    assert e.status_code == 409 and e.detail == {"code": "upgrade", "message": "Upgrade to Company to add people"}
    assert not invites.invite_firm_limiter._attempts  # refused before the invite quota is spent


async def test_company_with_owner_and_one_member_has_no_free_pro_seat(monkeypatch, seat_db):
    firm = owner_of(uuid.uuid4())
    plan_is(monkeypatch, company(pro=2), COMPANY)
    seat_db.member(firm.id)  # the owner
    seat_db.member(firm.id, created=1)
    e = await refusal(seat_db, firm)
    assert e.status_code == 409 and e.detail["code"] == "no_seat" and e.detail["level"] == "pro"
    assert e.detail["price_month_cents"] == 2200
    assert not invites.invite_firm_limiter._attempts


async def test_expired_cancelled_accepted_invites_and_removed_members_hold_no_seat(monkeypatch, seat_db):
    firm, other = owner_of(uuid.uuid4()), uuid.uuid4()
    plan_is(monkeypatch, company(pro=2, max=1), COMPANY)
    seat_db.member(firm.id)
    seat_db.member(firm.id, removed=True, created=1)
    seat_db.member(firm.id, level="max", created=1)  # the max seat is taken, the pro ones aren't
    seat_db.invite(firm.id, expired=True)
    seat_db.invite(firm.id, revoked=True)
    seat_db.invite(firm.id, accepted=True)
    seat_db.member(other, created=1)
    seat_db.invite(other)  # another firm's people never count
    row, _ = await invite(seat_db, firm)
    assert row.seat_level == "pro"
    assert (await refusal(seat_db, firm, "max", email="m@x.test")).detail["code"] == "no_seat"


async def test_a_pending_invite_holds_a_seat_until_cancelled(monkeypatch, seat_db):
    firm = owner_of(uuid.uuid4())
    plan_is(monkeypatch, company(pro=2), COMPANY)
    seat_db.member(firm.id)
    pending = seat_db.invite(firm.id)
    assert (await refusal(seat_db, firm)).detail["code"] == "no_seat"
    seat_db.sql.execute(Invite.__table__.update().where(Invite.__table__.c.id == pending).values(revoked_at=NOW))
    row, _ = await invite(seat_db, firm)
    assert row.seat_level == "pro"


async def test_reinviting_the_same_address_reuses_its_own_seat(monkeypatch, seat_db):
    firm = owner_of(uuid.uuid4())
    plan_is(monkeypatch, company(pro=2), COMPANY)
    seat_db.member(firm.id)
    earlier = seat_db.invite(firm.id, email="ana@firm.ph")  # replaced by the new invite, so it doesn't count
    replaced = Invite(id=earlier, firm_id=firm.id, email="ana@firm.ph", role=MemberRole.EMPLOYEE,
                      expires_at=NOW + timedelta(days=7), revoked_at=None)
    monkeypatch.setattr(invites, "_pending_for", AsyncMock(return_value=[replaced]))
    monkeypatch.setattr(invites, "audit", SimpleNamespace(snapshot=lambda *a: {}, record=lambda *a, **k: None))
    row, _ = await invite(seat_db, firm, email="ana@firm.ph")
    assert row.email == "ana@firm.ph" and replaced.revoked_at == NOW
    assert await invites._seats_taken(seat_db, firm.id, "pro", [], NOW) == 2  # the old invite would hold one
    assert await invites._seats_taken(seat_db, firm.id, "pro", [earlier], NOW) == 1


async def test_lapsed_company_can_still_invite(monkeypatch, seat_db):
    firm = owner_of(uuid.uuid4())
    plan_is(monkeypatch, SubView("company", "lapsed", seats={"pro": 2}), COMPANY)
    seat_db.member(firm.id)
    row, _ = await invite(seat_db, firm)
    assert row.firm_id == firm.id


async def test_team_route_passes_the_seat_level(monkeypatch):
    firm = owner_of(uuid.uuid4())
    seen = {}

    async def create(db, **kw):
        seen.update(kw)
        return SimpleNamespace(id=uuid.uuid4(), email=kw["email"], role=kw["role"], seat_level=kw["seat_level"],
                               expires_at=NOW), "raw"
    monkeypatch.setattr(invites, "create_invite", create)
    monkeypatch.setattr(invites, "require_sendable", lambda firm: None)
    monkeypatch.setattr(team, "_send", AsyncMock(return_value=True))
    ctx = SimpleNamespace(enterprise=firm, caller=firm)
    out = await team.create_invite(InviteRequest(email="a@firm.ph", seat_level="max"), db=SimpleNamespace(
        commit=AsyncMock()), ctx=ctx)
    assert seen["seat_level"] == "max" and out["seat_level"] == "max"
    assert InviteRequest(email="a@firm.ph").seat_level == "pro"
    with pytest.raises(ValueError):
        InviteRequest(email="a@firm.ph", seat_level="gold")


async def test_accept_writes_the_invites_seat_level(monkeypatch):
    firm = uuid.uuid4()
    row = Invite(id=uuid.uuid4(), firm_id=firm, email="ana@firm.test", role=MemberRole.EMPLOYEE, token_hash="a" * 64,
                 invited_by=firm, expires_at=NOW + timedelta(days=7), created_at=NOW, seat_level="max")
    user = User(id=uuid.uuid4(), email="ana@firm.test", role=UserRole.UNVERIFIED, is_active=True,
                email_verified_at=NOW, password_changed_at=None, created_at=NOW)
    monkeypatch.setattr(invites, "_users", AsyncMock(return_value={firm: owner_of(firm)}))
    monkeypatch.setattr(memberships, "membership_or_none", AsyncMock(return_value=None))

    async def add(db, firm_id, person, role):
        return Membership(id=uuid.uuid4(), firm_id=firm_id, user_id=person.id, role=role, is_active=True,
                          seat_level="pro")
    monkeypatch.setattr(memberships, "add_member", add)
    monkeypatch.setattr(memberships, "sync_user_row", AsyncMock())
    monkeypatch.setattr(invites, "bind_session_user", AsyncMock())
    db = SimpleNamespace(add=lambda r: None, flush=AsyncMock())
    membership = await invites.accept_row(db, row, user, NOW)
    assert membership.seat_level == "max"


# --- resend checks the seat again ---------------------------------------------------------------------------------

def stored_invite(seat_db, firm_id, **kw):
    """An invite in the SQLite double plus the same row as a Python object (what _invite_for_id returns)."""
    row_id = seat_db.invite(firm_id, **kw)
    expired = kw.get("expired", False)
    return Invite(id=row_id, firm_id=firm_id, email="ana@firm.ph", role=MemberRole.EMPLOYEE, token_hash="a" * 64,
                  invited_by=firm_id, created_at=NOW, accepted_at=None, revoked_at=None,
                  seat_level=kw.get("level", "pro"),
                  expires_at=NOW - timedelta(hours=1) if expired else NOW + timedelta(days=7))


async def resend(db, firm):
    return await invites.resend_invite(db, firm=firm, caller=firm, invite_id=uuid.uuid4(), now=NOW)


async def test_resending_an_expired_invite_needs_a_free_seat(monkeypatch, seat_db):
    firm = owner_of(uuid.uuid4())
    plan_is(monkeypatch, company(pro=2), COMPANY)
    seat_db.member(firm.id)
    old = stored_invite(seat_db, firm.id, expired=True)
    seat_db.invite(firm.id)  # the seat filled by a newer invite while the old one was expired
    monkeypatch.setattr(invites, "_invite_for_id", AsyncMock(return_value=old))
    with pytest.raises(HTTPException) as e:
        await resend(seat_db, firm)
    assert e.value.status_code == 409 and e.value.detail["code"] == "no_seat"
    assert old.expires_at < NOW and not invites.invite_firm_limiter._attempts  # untouched, no quota spent


async def test_resending_on_a_personal_plan_is_upgrade(monkeypatch, seat_db):
    firm = owner_of(uuid.uuid4())
    plan_is(monkeypatch, SubView("pro", "active"), PRO)
    seat_db.member(firm.id)
    monkeypatch.setattr(invites, "_invite_for_id", AsyncMock(return_value=stored_invite(seat_db, firm.id)))
    with pytest.raises(HTTPException) as e:
        await resend(seat_db, firm)
    assert e.value.status_code == 409 and e.value.detail["code"] == "upgrade"


async def test_resending_a_live_invite_keeps_its_own_seat(monkeypatch, seat_db):
    firm = owner_of(uuid.uuid4())
    plan_is(monkeypatch, company(pro=2), COMPANY)
    seat_db.member(firm.id)
    live = stored_invite(seat_db, firm.id)  # holds the second seat itself
    monkeypatch.setattr(invites, "_invite_for_id", AsyncMock(return_value=live))
    row, raw = await resend(seat_db, firm)
    assert row is live and raw and row.expires_at == NOW + invites.INVITE_TTL


async def test_resend_locks_the_owner_row_before_the_invite(monkeypatch, seat_db):
    firm = owner_of(uuid.uuid4())
    plan_is(monkeypatch, company(pro=2), COMPANY)
    seat_db.member(firm.id)
    order = []
    run = seat_db.execute

    async def execute(statement, params=None):
        order.append(str(statement).split()[1])
        return await run(statement)
    seat_db.execute = execute

    async def invite_for_id(db, firm_id, invite_id):
        order.append("invite")
        return stored_invite(seat_db, firm_id)
    monkeypatch.setattr(invites, "_invite_for_id", invite_for_id)
    await resend(seat_db, firm)
    assert order[:2] == ["users.id", "invite"]
