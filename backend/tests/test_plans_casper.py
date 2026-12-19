"""Casper's daily caps come from the firm's plan: each seat's casper tokens, the firm's the sum of its seats."""

import uuid
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from app.config import settings
from app.models.user import UserRole
from app.routers import accounting_assistant as router
from app.services.accounting.assistant import usage
from app.services.plans import allowance
from app.services.plans.compute import PlanView, SubView

NOW = datetime.now(timezone.utc)
PRO = PlanView("pro", "personal", pages=2000, casper_tokens=600_000)
MAX = PlanView("max", "personal", pages=10_000, casper_tokens=3_000_000)
COMPANY = PlanView("company", "seats", seat_levels={
    "pro": {"pages": 2000, "casper_tokens": 600_000, "price_month_cents": 2200},
    "max": {"pages": 10_000, "casper_tokens": 3_000_000, "price_month_cents": 9000}}, min_seats=2)
ACTIVE = SubView("pro", "active", current_period_start=NOW - timedelta(days=3),
                 current_period_end=NOW + timedelta(days=27))


class Db:
    def __init__(self, owner):
        self.owner = owner

    async def get(self, model, key):
        return self.owner if self.owner is not None and key == self.owner.id else None


def firm(monkeypatch, sub, plan, levels, role=UserRole.ENTERPRISE):
    owner = SimpleNamespace(id=next(iter(levels)) if levels else uuid.uuid4(), role=role)

    async def load(db, firm_id):
        assert firm_id == owner.id
        return sub, plan

    async def seat_levels(db, firm_id):
        return dict(levels)
    monkeypatch.setattr(allowance, "load", load)
    monkeypatch.setattr(allowance, "seat_levels", seat_levels)
    return Db(owner), owner


async def test_max_seat_gets_three_million_and_pro_six_hundred_thousand(monkeypatch):
    person = uuid.uuid4()
    db, owner = firm(monkeypatch, ACTIVE, MAX, {person: "pro"})
    assert await usage.caps(db, owner.id, person) == usage.Caps(3_000_000, 3_000_000)
    db, owner = firm(monkeypatch, ACTIVE, PRO, {person: "pro"})
    assert await usage.caps(db, owner.id, person) == usage.Caps(600_000, 600_000)


async def test_company_firm_cap_is_the_sum_of_its_seats(monkeypatch):
    sub = SubView("company", "active", seats={"pro": 2, "max": 1}, current_period_start=NOW - timedelta(days=1),
                  current_period_end=NOW + timedelta(days=29))
    owner_id, pro2, max1, extra = (uuid.uuid4() for _ in range(4))
    db, owner = firm(monkeypatch, sub, COMPANY, {owner_id: "pro", pro2: "pro", max1: "max", extra: "pro"})
    caps = await usage.caps(db, owner.id, max1)
    assert caps.firm == 4_200_000 and caps.user == 3_000_000
    assert (await usage.caps(db, owner.id, pro2)).user == 600_000
    assert (await usage.caps(db, owner.id, extra)).user == 0  # past the 2 Pro seats: no seat, no Casper


async def test_admin_space_keeps_the_settings_caps(monkeypatch):
    admin = uuid.uuid4()
    db, owner = firm(monkeypatch, None, None, {admin: "pro"}, role=UserRole.ADMIN)
    caps = await usage.caps(db, owner.id, admin)
    assert caps == usage.Caps(settings.assistant_firm_daily_tokens, settings.assistant_user_daily_tokens, plan=False)


@pytest.mark.parametrize("sub,reason", [
    (SubView("trial", "trial", trial_ends_at=NOW - timedelta(days=1)), "trial_over"),
    (SubView("pro", "canceled", current_period_end=NOW - timedelta(days=1)), "ended"),
    (None, "no_plan"),
])
async def test_lapsed_plan_has_no_casper(monkeypatch, sub, reason):
    person = uuid.uuid4()
    db, owner = firm(monkeypatch, sub, PRO if sub else None, {person: "pro"})
    assert await usage.caps(db, owner.id, person) == usage.Caps(0, 0, lapse=reason)


def test_meter_percent_reset_and_warning():
    caps = usage.Caps(600_000, 600_000)
    noon = datetime(2026, 12, 19, 4, tzinfo=timezone.utc)  # 12:00 Manila
    out = usage.meter(204_000, caps, noon)
    assert out == {"used_pct": 34, "resets_at": "2026-12-20T00:00:00+08:00", "warn": False}
    assert usage.meter(477_000, caps, noon)["warn"] is True and usage.meter(476_999, caps, noon)["warn"] is False
    assert usage.meter(900_000, caps, noon)["used_pct"] == 100
    assert usage.meter(0, usage.Caps(0, 0), noon)["used_pct"] == 100  # no seat: nothing left
    assert usage.meter(5, usage.Caps(0, 0, plan=False), noon)["used_pct"] == 0  # settings cap 0 = no cap


def test_plan_cap_of_zero_blocks_but_a_settings_cap_of_zero_does_not():
    assert usage.Caps(600_000, 0).reason(10, 0) == "user"
    assert usage.Caps(0, 0, plan=False).reason(10, 10) is None


class TotalsDb(Db):
    def __init__(self, owner, firm_used, person_used):
        super().__init__(owner)
        self.totals = iter([firm_used, person_used])

    async def execute(self, statement, params=None):
        total = next(self.totals)
        row = {"turns": 1, "calls": 1, "prompt_tokens": total, "completion_tokens": 0, "cached_tokens": 0}
        return SimpleNamespace(mappings=lambda: SimpleNamespace(one=lambda: row))


def member(owner_id, role=UserRole.EMPLOYEE):
    return SimpleNamespace(id=uuid.uuid4(), enterprise_id=owner_id, role=role)


async def test_info_shows_plan_caps_and_the_meter(monkeypatch):
    owner_id = uuid.uuid4()
    user = member(owner_id)
    _, owner = firm(monkeypatch, ACTIVE, PRO, {owner_id: "pro", user.id: "pro"})
    monkeypatch.setattr(router, "scope_for", lambda u: owner_id)

    async def permission(db, person):
        return {"allowed": False, "reason": ""}
    monkeypatch.setattr(router.actions, "permission", permission)
    out = await router.assistant_info(user=user, db=TotalsDb(owner, 500_000, 204_000))
    # A Pro plan has one seat: the owner holds it, so this member has none.
    assert out["caps"] == {"firm": 600_000, "user": 0} and out["meter"]["used_pct"] == 100
    _, owner = firm(monkeypatch, ACTIVE, PRO, {user.id: "pro"})
    owner.id = owner_id
    out = await router.assistant_info(user=user, db=TotalsDb(owner, 500_000, 204_000))
    assert out["caps"] == {"firm": 600_000, "user": 600_000}
    assert out["meter"]["used_pct"] == 34 and out["meter"]["warn"] is False and "resets_at" in out["meter"]
    assert "firm" not in out["usage"] and out["usage"]["user"]["prompt_tokens"] == 204_000


@pytest.mark.parametrize("sub,copy", [
    (SubView("trial", "trial", trial_ends_at=NOW - timedelta(hours=1)), allowance.TRIAL_OVER_COPY),
    (SubView("pro", "lapsed"), allowance.PLAN_ENDED_COPY),
])
async def test_lapsed_chat_is_402_with_the_lapsed_copy(monkeypatch, sub, copy):
    monkeypatch.setattr(settings, "assistant_llm_base_url", "https://example.test")
    monkeypatch.setattr(usage, "platform", usage.PlatformUsage())
    owner_id = uuid.uuid4()
    user = member(owner_id, UserRole.ENTERPRISE)
    user.id = owner_id
    db, owner = firm(monkeypatch, sub, PRO, {owner_id: "pro"})
    with pytest.raises(HTTPException) as exc:
        await router.assistant_chat(router.ChatIn(question="Hello"), user=user, db=db)
    assert exc.value.status_code == 402 and exc.value.detail == copy


async def test_chat_at_the_seat_cap_is_429(monkeypatch):
    monkeypatch.setattr(settings, "assistant_llm_base_url", "https://example.test")
    monkeypatch.setattr(usage, "platform", usage.PlatformUsage())
    owner_id = uuid.uuid4()
    user = member(owner_id, UserRole.ENTERPRISE)
    user.id = owner_id
    _, owner = firm(monkeypatch, ACTIVE, PRO, {owner_id: "pro"})
    with pytest.raises(HTTPException) as exc:
        await router.assistant_chat(router.ChatIn(question="Hello"), user=user, db=TotalsDb(owner, 600_000, 600_000))
    assert exc.value.status_code == 429 and exc.value.detail == usage.CAP_MESSAGES["firm"]
