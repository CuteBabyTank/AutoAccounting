"""Platform admin Plans: plan edits, firm limits (Custom, trial, move), page pool grants, bound as the firm."""

import asyncio
import uuid
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException
from pydantic import ValidationError

from app.dependencies import _SESSION_FIRM_KEY, _SESSION_USER_KEY, require_admin
from app.models.accounting import AAPagePool, AAPagePoolEntry, AASubscription
from app.models.plans import Plan
from app.models.user import User, UserRole
from app.routers import admin_plans as ap
from app.services.plans import trials
from tests.test_spaces_routes import BindingDb

NOW = datetime.now(timezone.utc)


def user(role=UserRole.ENTERPRISE):
    return User(id=uuid.uuid4(), email=f"{uuid.uuid4().hex[:6]}@example.test", role=role, is_active=True)


class Db(BindingDb):
    def __init__(self, admin_id):
        super().__init__(str(admin_id))
        self.execute = AsyncMock()
        self.sync_session = SimpleNamespace(info={_SESSION_USER_KEY: str(admin_id), _SESSION_FIRM_KEY: str(admin_id)})


def one(value):
    return SimpleNamespace(scalar_one_or_none=lambda: value)


def sub_row(firm, **kw):
    base = dict(id=uuid.uuid4(), enterprise_id=firm.id, plan_key="trial", status="trial", seats={"pro": 1},
                trial_ends_at=NOW + timedelta(days=10), cycle_anchor=NOW, custom_limits=None, pending_change=None)
    return AASubscription(**(base | kw))


@pytest.fixture
def world(monkeypatch):
    admin, firm = user(UserRole.ADMIN), user()
    db = Db(admin.id)
    monkeypatch.setattr(ap, "bind_session_user", db.bind)
    monkeypatch.setattr(trials, "bind_session_user", db.bind)
    monkeypatch.setattr(ap, "_firm_or_404", AsyncMock(return_value=firm))
    return SimpleNamespace(admin=admin, firm=firm, db=db)


def run(coro):
    return asyncio.run(coro)


def events(w):
    return [r for r in w.db.check() if getattr(r, "entity", "") == "subscription"]


def put(w, **body):
    return run(ap.set_firm_plan(w.firm.id, ap.FirmPlanIn(**body), db=w.db, admin=w.admin))


def test_non_admin_is_refused():
    with pytest.raises(HTTPException) as e:
        run(require_admin(user=user(UserRole.ENTERPRISE)))
    assert e.value.status_code == 403


def test_editing_pro_pages_persists_and_audits():
    admin = user(UserRole.ADMIN)
    pro = Plan(key="pro", name="Pro", kind="personal", price_month_cents=2500, price_year_cents=25000, pages=2000,
               casper_tokens=600000, public=True, sort=1)
    db = Db(admin.id)
    db.execute.return_value = one(pro)
    out = run(ap.edit_plan("pro", ap.PlanIn(pages=2500), db=db, admin=admin))
    assert pro.pages == 2500 and out["pages"] == 2500 and pro.key == "pro" and pro.kind == "personal"
    event = db.pending[0] if db.pending else db.written[0][0]
    assert event.entity == "platform_settings" and event.after == {"pages": 2500} and event.before == {"pages": 2000}


def test_key_and_kind_cannot_be_sent_and_trial_cannot_be_archived():
    for body in ({"key": "x"}, {"kind": "seats"}):
        with pytest.raises(ValidationError):
            ap.PlanIn(**body)
    admin = user(UserRole.ADMIN)
    db = Db(admin.id)
    db.execute.return_value = one(Plan(key="trial", name="Trial", kind="personal", public=True, sort=0))
    with pytest.raises(HTTPException) as e:
        run(ap.edit_plan("trial", ap.PlanIn(archived=True), db=db, admin=admin))
    assert e.value.status_code == 400


def test_set_custom_writes_limits_under_the_firm_and_restores_the_admin(monkeypatch, world):
    row = sub_row(world.firm)
    monkeypatch.setattr(ap, "_locked_subscription", AsyncMock(return_value=row))
    row.pending_change = {"plan_key": "pro", "at": NOW.isoformat()}
    put(world, custom={"seats": 5, "pages": 4000, "casper_tokens": 900000, "ends_at": "2027-06-30T00:00:00Z"})
    assert (row.plan_key, row.status, row.pending_change) == ("custom", "custom", None)
    assert row.custom_limits == {"seats": 5, "pages": 4000, "casper_tokens": 900000,
                                 "ends_at": "2027-06-30T00:00:00+00:00"}
    e = events(world)[0]
    assert e.action == "custom" and e.user_id == world.admin.id
    assert world.db.bound == str(world.admin.id)  # the admin's binding is back


def test_set_custom_creates_the_row_and_validates_ranges(monkeypatch, world):
    monkeypatch.setattr(ap, "_locked_subscription", AsyncMock(return_value=None))
    put(world, custom={"seats": 2, "pages": 0, "casper_tokens": 0})
    added = [r for r in world.db.written if isinstance(r[0], AASubscription)]
    assert added and added[0][0].status == "custom" and added[0][0].cycle_anchor is not None
    world.db.check()
    for bad in ({"seats": 0, "pages": 1, "casper_tokens": 1}, {"seats": 1, "pages": 1_000_001, "casper_tokens": 1},
                {"seats": 1001, "pages": 1, "casper_tokens": 1}, {"seats": 1, "pages": 1, "casper_tokens": 100_000_001}):
        with pytest.raises(ValidationError):
            ap.CustomIn(**bad)


def test_exactly_one_action(world):
    with pytest.raises(HTTPException) as e:
        put(world, extend_trial_days=3, grant_trial=True)
    assert e.value.status_code == 422
    with pytest.raises(HTTPException):
        put(world)
    with pytest.raises(ValidationError):
        ap.FirmPlanIn(extend_trial_days=91)


def test_extend_trial_adds_days(monkeypatch, world):
    row = sub_row(world.firm)
    ends = row.trial_ends_at
    monkeypatch.setattr(ap, "_locked_subscription", AsyncMock(return_value=row))
    put(world, extend_trial_days=7)
    assert row.trial_ends_at == ends + timedelta(days=7) and row.status == "trial"
    assert row.cycle_anchor == NOW  # the cycle start stays put: pages already read keep counting
    assert events(world)[0].action == "extend_trial"


def test_extend_trial_without_an_anchor_pins_the_old_start(monkeypatch, world):
    row = sub_row(world.firm, cycle_anchor=None)
    ends = row.trial_ends_at
    monkeypatch.setattr(ap, "_locked_subscription", AsyncMock(return_value=row))
    put(world, extend_trial_days=3)
    assert row.cycle_anchor == ends - timedelta(days=30)


def test_extend_a_lapsed_trial_restarts_from_now(monkeypatch, world):
    row = sub_row(world.firm, status="lapsed", trial_ends_at=NOW - timedelta(days=40))
    monkeypatch.setattr(ap, "_locked_subscription", AsyncMock(return_value=row))
    put(world, extend_trial_days=5)
    assert row.status == "trial" and row.trial_ends_at > NOW + timedelta(days=4)


def test_extend_refuses_a_paid_plan(monkeypatch, world):
    monkeypatch.setattr(ap, "_locked_subscription", AsyncMock(return_value=sub_row(world.firm, plan_key="pro",
                                                                                    status="active")))
    with pytest.raises(HTTPException) as e:
        put(world, extend_trial_days=5)
    assert e.value.status_code == 409 and world.db.bound == str(world.admin.id)


def test_grant_trial_only_without_a_plan(monkeypatch, world):
    monkeypatch.setattr(ap, "_locked_subscription", AsyncMock(return_value=None))
    monkeypatch.setattr(trials, "_subscription", AsyncMock(return_value=None))
    put(world, grant_trial=True)
    assert events(world)[0].action == "create"
    monkeypatch.setattr(trials, "_subscription", AsyncMock(return_value=object()))
    with pytest.raises(HTTPException) as e:
        put(world, grant_trial=True)
    assert e.value.status_code == 409


def test_move_custom_to_pro_sets_a_30_day_notice(monkeypatch, world):
    row = sub_row(world.firm, plan_key="custom", status="custom", trial_ends_at=None,
                  custom_limits={"seats": 3, "pages": 2000, "casper_tokens": 600000})
    monkeypatch.setattr(ap, "_locked_subscription", AsyncMock(return_value=row))
    world.db.execute.return_value = one(Plan(key="pro", name="Pro", kind="personal", public=True, sort=1))
    put(world, move_to="pro")
    at = datetime.fromisoformat(row.pending_change["at"])
    assert row.plan_key == "pro" and row.pending_change["plan_key"] == "pro" and row.status == "custom"
    assert timedelta(days=29, hours=23) < at - datetime.now(timezone.utc) <= timedelta(days=30)
    assert row.custom_limits["pages"] == 2000
    assert events(world)[0].action == "move_plan"


def test_move_to_trial_is_refused(monkeypatch, world):
    row = sub_row(world.firm, plan_key="custom", status="custom", trial_ends_at=None, custom_limits={"seats": 1})
    monkeypatch.setattr(ap, "_locked_subscription", AsyncMock(return_value=row))
    with pytest.raises(HTTPException) as e:
        put(world, move_to="trial")
    assert e.value.status_code == 409
    assert e.value.detail == {"code": "bad_move", "message": "Use Set Custom or Extend trial instead."}
    assert (row.plan_key, row.status, row.pending_change) == ("custom", "custom", None)
    assert world.db.bound == str(world.admin.id)


def test_move_is_refused_while_a_change_is_scheduled(monkeypatch, world):
    row = sub_row(world.firm, plan_key="pro", status="custom", trial_ends_at=None,
                  pending_change={"plan_key": "pro", "at": (NOW + timedelta(days=5)).isoformat()})
    monkeypatch.setattr(ap, "_locked_subscription", AsyncMock(return_value=row))
    with pytest.raises(HTTPException) as e:
        put(world, move_to="max")
    assert e.value.status_code == 409 and e.value.detail["code"] == "pending"
    assert e.value.detail["message"] == "A plan change is already scheduled."


def test_set_custom_is_refused_while_a_polar_plan_is_live(monkeypatch, world):
    soon, past = (NOW + timedelta(days=3)).isoformat(), (NOW - timedelta(days=3)).isoformat()
    body = {"custom": {"seats": 2, "pages": 10, "casper_tokens": 10}}
    for state in ({"personal": {"status": "active"}}, {"pro": {"status": "past_due"}},
                  {"pro": {"status": "canceled", "period_end": soon}}, {"pro": {"status": "canceled"}}):
        row = sub_row(world.firm, plan_key="pro", status="active", polar_state=state)
        monkeypatch.setattr(ap, "_locked_subscription", AsyncMock(return_value=row))
        with pytest.raises(HTTPException) as e:
            put(world, **body)
        assert e.value.status_code == 409 and e.value.detail == {"code": "polar_live",
                                                                 "message": "Cancel this firm's Polar plan first."}
        assert row.status == "active"
    row = sub_row(world.firm, plan_key="pro", status="canceled", polar_subscription_ids={"pro": "sub_old"},
                  polar_state={"pro": {"id": "sub_old", "status": "canceled", "period_end": past},
                               "orphans": ["sub_x"]})
    monkeypatch.setattr(ap, "_locked_subscription", AsyncMock(return_value=row))
    put(world, **body)
    assert row.status == "custom"
    # the ended plan is forgotten (a late event for it changes nothing); a stored orphan stays to be cancelled
    assert row.polar_state == {"orphans": ["sub_x"]} and row.polar_subscription_ids == {}


def test_move_refuses_a_firm_not_on_custom_and_bad_targets(monkeypatch, world):
    monkeypatch.setattr(ap, "_locked_subscription", AsyncMock(return_value=sub_row(world.firm)))
    with pytest.raises(HTTPException) as e:
        put(world, move_to="pro")
    assert e.value.status_code == 409
    monkeypatch.setattr(ap, "_locked_subscription", AsyncMock(return_value=sub_row(
        world.firm, plan_key="custom", status="custom")))
    world.db.execute.return_value = one(Plan(key="pack", name="Pack", kind="pack", public=False, sort=9))
    with pytest.raises(HTTPException) as e:
        put(world, move_to="pack")
    assert e.value.status_code == 400


def test_pool_grant_adds_an_entry_and_balance(world):
    pool = AAPagePool(enterprise_id=world.firm.id, pages=100)
    world.db.execute.return_value = one(pool)
    out = run(ap.grant_pool_pages(world.firm.id, ap.PoolIn(pages=500, reason="Goodwill"), db=world.db,
                                  admin=world.admin))
    assert pool.pages == 600 and out["pool_pages"] == 600
    rows = world.db.check()
    entry = next(r for r in rows if isinstance(r, AAPagePoolEntry))
    assert (entry.pages, entry.reason, entry.created_by) == (500, "admin", world.admin.id)
    event = next(r for r in rows if getattr(r, "entity", "") == "subscription")
    assert event.action == "pool_grant" and event.after == {"pool_pages": 600}
    for bad in (0, 100_001):
        with pytest.raises(ValidationError):
            ap.PoolIn(pages=bad, reason="x")


def test_pool_error_restores_the_admin_binding(world):
    world.db.execute.side_effect = RuntimeError("db down")
    with pytest.raises(RuntimeError):
        run(ap.grant_pool_pages(world.firm.id, ap.PoolIn(pages=5, reason="x"), db=world.db, admin=world.admin))
    assert world.db.bound == str(world.admin.id)


def test_pool_is_created_when_the_firm_has_none(world):
    world.db.execute.return_value = one(None)
    out = run(ap.grant_pool_pages(world.firm.id, ap.PoolIn(pages=50, reason="Test"), db=world.db, admin=world.admin))
    assert out["pool_pages"] == 50


def test_admin_read_policies_for_usage_and_pool():
    from app.services.accounting import rls
    sql = "\n".join(rls.rls_statements())
    for t in ("aa_page_usage", "aa_page_pool"):
        assert f"CREATE POLICY {t}_admin_read ON {t} FOR SELECT" in sql


def test_firm_list_shows_state_usage_limit_and_pool(monkeypatch):
    admin, firm = user(UserRole.ADMIN), user()
    db = Db(admin.id)
    row = sub_row(firm, plan_key="pro", status="active", trial_ends_at=None, cycle_anchor=NOW - timedelta(days=3),
                  current_period_start=NOW - timedelta(days=3), current_period_end=NOW + timedelta(days=27),
                  interval="month")
    pro = Plan(key="pro", name="Pro", kind="personal", pages=2000, casper_tokens=600000, min_seats=1)
    start = row.current_period_start

    class R:
        def __init__(self, rows): self.rows = rows
        def scalars(self): return SimpleNamespace(all=lambda: self.rows)
        def all(self): return self.rows
    db.execute = AsyncMock(side_effect=[R([firm]), R([pro]), R([row]), R([(firm.id, firm.id, "pro")]),
                                        R([(firm.id, start, 120)]), R([(firm.id, 500)])])
    out = run(ap.list_firm_plans(db=db, _admin=admin))
    assert len(out) == 1 and out[0]["firm_id"] == str(firm.id)
    assert (out[0]["plan_key"], out[0]["state"], out[0]["members"]) == ("pro", "active", 1)
    assert (out[0]["pages_used"], out[0]["pages_limit"], out[0]["pool_pages"]) == (120, 2000, 500)


class R:
    def __init__(self, rows): self.rows = rows
    def scalars(self): return SimpleNamespace(all=lambda: self.rows)
    def all(self): return self.rows


def test_firm_list_empty():
    admin = user(UserRole.ADMIN)
    db = Db(admin.id)
    db.execute = AsyncMock(side_effect=[R([]), R([])])  # owners, plans: nothing else is queried
    assert run(ap.list_firm_plans(db=db, _admin=admin)) == []


def test_firm_list_lapsed_trial_and_firm_without_a_row():
    admin, a, b = user(UserRole.ADMIN), user(), user()
    db = Db(admin.id)
    trial = Plan(key="trial", name="Trial", kind="personal", pages=1000, casper_tokens=600000, min_seats=1)
    over = sub_row(a, status="trial", trial_ends_at=NOW - timedelta(days=2))
    db.execute = AsyncMock(side_effect=[R([a, b]), R([trial]), R([over]), R([(a.id, a.id, "pro")]), R([]), R([])])
    out = {r["firm_id"]: r for r in run(ap.list_firm_plans(db=db, _admin=admin))}
    assert out[str(a.id)]["state"] == "lapsed" and out[str(a.id)]["plan_key"] == "trial"
    assert (out[str(b.id)]["plan_key"], out[str(b.id)]["state"], out[str(b.id)]["pages_limit"]) == (None, "lapsed", 0)
