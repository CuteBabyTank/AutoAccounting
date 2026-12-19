"""GET /api/billing/usage: the caller's page and Casper bars, the pool, and (owners / managers) every seat."""

import uuid
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.models.user import User, UserRole
from app.routers import billing
from app.services.plans import allowance
from tests.test_polar_webhook import plans, sub_row

NOW = datetime(2026, 12, 19, 3, tzinfo=timezone.utc)
START = datetime(2026, 12, 4, 0, tzinfo=timezone.utc)
END = datetime(2027, 1, 4, 0, tzinfo=timezone.utc)


def person(role, firm, nickname=None):
    u = User(id=uuid.uuid4(), email=f"{uuid.uuid4().hex[:6]}@example.test", role=role, is_active=True,
             enterprise_id=firm, nickname=nickname)
    u.space_id = firm
    return u


class Firm:
    """A Company firm with an owner, a manager and an employee; Pro seats, 2,000 pages each."""

    def __init__(self, monkeypatch, *, admin=False):
        self.id = uuid.uuid4()
        self.owner = User(id=self.id, email="owner@example.test", nickname="Olive",
                          role=UserRole.ADMIN if admin else UserRole.ENTERPRISE, is_active=True)
        self.owner.space_id = self.id
        self.manager = person(UserRole.MANAGER, self.id, "Manny")
        self.employee = person(UserRole.EMPLOYEE, self.id, "Emma")
        people = [self.owner, self.manager, self.employee]
        sub = allowance.sub_view(sub_row(
            enterprise_id=self.id, plan_key="company", status="active", interval="month",
            seats={"pro": 3}, current_period_start=START, current_period_end=END))
        plan = allowance.plan_view(next(p for p in plans() if p.key == "company"))
        monkeypatch.setattr(allowance, "load", AsyncMock(return_value=(sub, plan)))
        monkeypatch.setattr(allowance, "seat_levels", AsyncMock(return_value={p.id: "pro" for p in people}))
        monkeypatch.setattr(allowance, "_used", AsyncMock(return_value={
            self.id: 1220, self.manager.id: 100, self.employee.id: 2000}))
        monkeypatch.setattr(allowance, "_pending", AsyncMock(return_value={self.employee.id: 5}))
        monkeypatch.setattr(allowance, "_pool", AsyncMock(return_value=320))
        monkeypatch.setattr(billing, "_casper_used", AsyncMock(return_value={
            self.id: 204000, self.employee.id: 600000}))
        monkeypatch.setattr(billing, "_names", AsyncMock(return_value={p.id: p.nickname for p in people}))
        monkeypatch.setattr(billing, "_now", lambda: NOW)
        self.db = SimpleNamespace(get=AsyncMock(return_value=self.owner))


async def test_owner_sees_their_bars_the_pool_and_every_seat(monkeypatch):
    f = Firm(monkeypatch)
    out = await billing.usage(user=f.owner, db=f.db)
    me = out["me"]
    assert me["pages"] == {"used": 1220, "limit": 2000, "pending": 0, "used_pct": 61,
                           "resets_at": "2027-01-04T08:00:00+08:00"}
    assert me["casper"] == {"used_pct": 34, "resets_at": "2026-12-20T00:00:00+08:00"}
    assert out["pool"] == 320
    assert [s["name"] for s in out["seats"]] == ["Olive", "Manny", "Emma"]
    emma = out["seats"][2]
    assert emma == {"user_id": str(f.employee.id), "name": "Emma", "level": "pro",
                    "pages": {"used": 2000, "limit": 2000, "used_pct": 100}, "casper": {"used_pct": 100}}


async def test_manager_sees_every_seat(monkeypatch):
    f = Firm(monkeypatch)
    out = await billing.usage(user=f.manager, db=f.db)
    assert out["me"]["pages"]["used"] == 100 and out["me"]["pages"]["used_pct"] == 5
    assert len(out["seats"]) == 3


async def test_employee_sees_only_their_own_seat(monkeypatch):
    f = Firm(monkeypatch)
    out = await billing.usage(user=f.employee, db=f.db)
    assert out["me"]["pages"] == {"used": 2000, "limit": 2000, "pending": 5, "used_pct": 100,
                                  "resets_at": "2027-01-04T08:00:00+08:00"}
    assert out["me"]["casper"]["used_pct"] == 100
    assert "seats" not in out


async def test_a_zero_limit_reads_as_used_up(monkeypatch):
    f = Firm(monkeypatch)
    monkeypatch.setattr(allowance, "load", AsyncMock(return_value=(None, None)))  # no subscription: lapsed
    out = await billing.usage(user=f.owner, db=f.db)
    assert out["me"]["pages"]["limit"] == 0 and out["me"]["pages"]["used_pct"] == 100
    assert out["me"]["casper"]["used_pct"] == 100


async def test_admin_space_has_no_meters(monkeypatch):
    f = Firm(monkeypatch, admin=True)
    assert await billing.usage(user=f.owner, db=f.db) == {"me": None}


@pytest.mark.parametrize("used,limit,pct", [(0, 2000, 0), (1220, 2000, 61), (1999, 2000, 100), (5, 0, 100),
                                            (3000, 2000, 100)])
def test_used_pct(used, limit, pct):
    assert billing.used_pct(used, limit) == pct

