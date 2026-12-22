"""Upgrades: charged today less the unused time of the current plan, billed from today on, the old plan cancelled."""

import json
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock

import httpx
import pytest
from fastapi import HTTPException

from app.routers import billing
from app.models.accounting import AAPageUsage
from app.services.plans import allowance, compute
from app.services.polar import apply as polar_apply
from app.services.polar import client as polar_client
from app.services.polar import upgrade
from app.services.polar.client import PolarClient
from tests.test_polar_billing import company_row, db, owner, people
from tests.test_polar_webhook import (  # noqa: F401 - bound: fixture
    FIRM, NOW, FakeDb, bound, mock_client, plans, polar_sub, sub_event, sub_row, view)

START = datetime(2026, 11, 1, tzinfo=timezone.utc)


def fresh(amount=2500, days=30, **kw):
    return {"status": "active", "amount": amount, "currency": "usd", "current_period_start": START.isoformat(),
            "current_period_end": (START + timedelta(days=days)).isoformat(), "ended_at": None, "discount": None, **kw}


def test_half_the_month_unused_is_half_the_price():
    assert upgrade.unused_credit(fresh(), START + timedelta(days=15)) == 1250
    assert upgrade.unused_credit(fresh(), START) == 2500
    assert upgrade.unused_credit(fresh(), START + timedelta(days=30)) == 0
    assert upgrade.unused_credit(fresh(), START + timedelta(days=40)) == 0
    assert upgrade.unused_credit(fresh(), START - timedelta(days=1)) == 2500  # never more than was paid


def test_only_paid_value_is_credited():
    mid = START + timedelta(days=15)
    assert upgrade.unused_credit(fresh(status="past_due"), mid) == 0
    assert upgrade.unused_credit(fresh(currency="eur"), mid) == 0
    promo = {"type": "percentage", "basis_points": 5000, "metadata": {}}
    assert upgrade.unused_credit(fresh(1250, discount=promo), mid) == 625  # Polar's amount is after the discount
    ours = {"type": "fixed", "amounts": {"usd": 1250}, "metadata": {upgrade.CREDIT_KEY: "1"}}
    assert upgrade.unused_credit(fresh(8750, discount=ours), mid) == 5000  # paid with the previous plan's days


@pytest.mark.parametrize("a, b, up", [
    (("pro", "month"), ("max", "month"), True), (("pro", "month"), ("pro", "year"), True),
    (("max", "month"), ("company", "month"), True), (("pro", "year"), ("max", "month"), True),
    (("max", "month"), ("pro", "month"), False), (("pro", "year"), ("pro", "month"), False),
    (("max", "month"), ("pro", "year"), True), (("max", "year"), ("pro", "year"), False), (("company", "month"), ("company", "year"), True),
    (("company", "year"), ("company", "month"), False)])
def test_what_counts_as_an_upgrade(a, b, up):
    assert upgrade.is_upgrade(*a, *b) is up


@pytest.mark.parametrize("interval, level, new_interval, new_level, up", [
    ("month", "pro", "month", "max", True), ("year", "pro", "month", "max", True), ("month", "max", "year", "pro", True),
    ("month", "max", "month", "pro", False), ("year", "max", "year", "pro", False), ("year", "max", "month", "max", False)])
def test_what_counts_as_an_upgrade_of_seats(interval, level, new_interval, new_level, up):
    assert upgrade.is_upgrade("company", interval, "company", new_interval, level, new_level) is up


class Polar:
    """`fail` = {n: status}: the n-th PATCH (from 1) answers that status."""

    def __init__(self, monkeypatch, sub, fail=None):
        self.requests, patches, discounts = [], [0], [0]

        def answer(request):
            body = json.loads(request.content or b"null")
            self.requests.append((request.method, request.url.path, body))
            if request.method == "GET":
                return httpx.Response(200, json={"id": "s1", "product_id": "prod_pro_m"} | sub)
            if request.method == "PATCH":
                patches[0] += 1
                return httpx.Response((fail or {}).get(patches[0], 200), json={"id": "s1"})
            discounts[0] += 1
            return httpx.Response(201, json={"id": f"disc_{discounts[0]}"})
        monkeypatch.setattr(polar_client, "configured", lambda: True)
        monkeypatch.setattr(polar_client, "get_client",
                            lambda: PolarClient("tok", "sandbox", transport=httpx.MockTransport(answer)))

    @property
    def patches(self):
        return [r[2] for r in self.requests if r[0] == "PATCH"]


async def confirmed(user, **kw):
    """Quote, then send the quoted charge back."""
    quote = (await billing.change_plan(billing.ChangeIn(**kw), user=user, db=db()))["confirm"]
    return quote, await billing.change_plan(billing.ChangeIn(**kw, charge_cents=quote["charge_cents"]), user=user,
                                            db=db())


def priced():
    found = {p.key: p for p in plans()}
    found["pro"].price_month_cents, found["pro"].price_year_cents = 2500, 25000
    found["max"].price_month_cents, found["max"].price_year_cents = 10000, 100000
    found["company"].seat_levels = {"pro": {"price_month_cents": 2200, "price_year_cents": 22000},
                                    "max": {"price_month_cents": 9000, "price_year_cents": 90000}}
    return found


@pytest.fixture
def firm(monkeypatch):
    u = owner()
    people(monkeypatch, u.id)
    monkeypatch.setattr(billing, "_plans", AsyncMock(return_value=priced()))

    def on(plan, interval="month", ids=None):
        row = sub_row(enterprise_id=u.id, plan_key=plan, status="active", interval=interval,
                      polar_subscription_ids=ids or {"personal": "s1"})
        monkeypatch.setattr(billing, "_subscription", AsyncMock(return_value=row))
        return u
    return on


def running(amount, left=15, days=30):
    now = datetime.now(timezone.utc)
    return fresh(amount) | {"current_period_start": (now - timedelta(days=days - left)).isoformat(),
                            "current_period_end": (now + timedelta(days=left)).isoformat()}


async def test_nothing_is_charged_before_the_owner_confirms_the_amount(monkeypatch, firm):
    polar = Polar(monkeypatch, running(2500))
    u = firm("pro")
    for sent in (None, 5000):  # not confirmed, or confirmed when it was cheaper
        out = await billing.change_plan(billing.ChangeIn(plan="max", interval="month", charge_cents=sent), user=u,
                                        db=db())
        assert out["confirm"]["charge_cents"] in (8750, 8751)
    assert {r[0] for r in polar.requests} == {"GET"}


async def test_pro_to_max_mid_month_charges_now_less_the_unused_days(monkeypatch, firm):
    polar = Polar(monkeypatch, running(2500))
    quote, out = await confirmed(firm("pro"), plan="max", interval="month")
    assert out == {"ok": True} and quote["credit_cents"] in (1249, 1250)
    credit = next(r[2] for r in polar.requests if r[1] == "/v1/discounts/")
    assert credit["amounts"]["usd"] in (1249, 1250) and "code" not in credit
    assert (credit["duration"], credit["max_redemptions"], credit["products"]) == ("once", 1, ["prod_max_m"])
    assert polar.patches == [
        {"product_id": "prod_max_m", "proration_behavior": "reset", "discount_id": "disc_1"},
        {"discount_id": None}]  # else Polar takes the credit off every renewal


async def test_a_second_click_never_charges_twice(monkeypatch, firm):
    polar = Polar(monkeypatch, running(10000) | {"product_id": "prod_max_m"})
    out = await billing.change_plan(billing.ChangeIn(plan="max", interval="month", charge_cents=99999),
                                    user=firm("pro"), db=db())
    assert out == {"ok": True} and not polar.patches


async def test_a_declined_card_changes_nothing(monkeypatch, firm):
    polar = Polar(monkeypatch, running(2500) | {"cancel_at_period_end": True}, fail={2: 402})
    with pytest.raises(HTTPException) as e:
        await confirmed(firm("pro"), plan="max", interval="month")
    assert e.value.status_code == 409 and e.value.detail["code"] == "payment_failed"
    assert polar.patches[0] == {"cancel_at_period_end": False}  # Polar refuses to change a cancelling plan
    assert polar.patches[2:] == [{"cancel_at_period_end": True}]  # and the person's cancel is put back


async def test_max_to_company_pays_all_seats_less_the_whole_credit(monkeypatch, firm):
    polar = Polar(monkeypatch, running(10000, left=9))  # $30 unused, more than one $22 seat
    u = firm("max")
    with pytest.raises(HTTPException) as e:
        await billing.change_plan(billing.ChangeIn(plan="company", interval="month"), user=u, db=db())
    assert e.value.detail["code"] == "min_seats"
    quote, out = await confirmed(u, plan="company", interval="month", seats={"pro": 3})
    assert quote["charge_cents"] in (3600, 3601) and out == {"ok": True}
    first, rest = (r[2]["amounts"]["usd"] for r in polar.requests if r[1] == "/v1/discounts/")
    assert (2200 - first) + (3 * 2200 - rest) in (3600, 3601)  # the two charges
    assert polar.patches[1:] == [{"discount_id": "disc_2"}, {"seats": 3, "proration_behavior": "reset"},
                                 {"discount_id": None}]


async def test_company_to_yearly_is_confirmed_and_paid_in_one_charge(monkeypatch, firm):
    polar = Polar(monkeypatch, running(6600) | {"seats": 3, "product_id": "prod_cp_m"})
    quote, out = await confirmed(firm("company", ids={"pro": "s1"}), plan="company", interval="year")
    assert quote["charge_cents"] in (62700, 62701) and out == {"ok": True}  # 3 x $220 less half of 3 x $22
    assert polar.patches == [{"product_id": "prod_cp_y", "proration_behavior": "reset", "discount_id": "disc_1"},
                             {"discount_id": None}]


async def test_pro_seats_to_max_seats_are_paid_today_and_back_waits(monkeypatch, firm):
    polar = Polar(monkeypatch, running(6600) | {"seats": 3, "product_id": "prod_cp_m"})
    kw = {"plan": "company", "interval": "month"}
    quote, out = await confirmed(firm("company", ids={"pro": "s1"}), **kw, level="max")
    assert quote["charge_cents"] in (23700, 23701) and out == {"ok": True}  # 3 x $90 less half of 3 x $22
    assert polar.patches[0]["product_id"] == "prod_cm_m"
    polar = Polar(monkeypatch, running(27000) | {"seats": 3, "product_id": "prod_cm_m"})
    u = firm("company", ids={"max": "s1"})
    assert await billing.change_plan(billing.ChangeIn(**kw, level="pro"), user=u, db=db()) == {"ok": True}
    assert polar.patches == [{"product_id": "prod_cp_m", "proration_behavior": "next_period"}]
    assert await billing.change_plan(billing.ChangeIn(**kw, level="max"), user=u, db=db()) == {"ok": True}
    assert len(polar.patches) == 1  # what it has already


async def test_nothing_changes_while_a_renewal_is_unpaid(monkeypatch, firm):
    """Polar drops the renewal's charge when the plan changes first, and the credit would be for money never paid."""
    sub = running(2500, left=30)
    u = firm("pro")
    row = await billing._subscription(None, None)
    ended = {"period_start": "2026-01-01T00:00:00Z", "period_end": sub["current_period_start"]}
    waiting = {"period_start": sub["current_period_start"], "period_end": sub["current_period_end"],
               "unpaid_since": sub["current_period_start"]}
    for entry in (waiting, ended):  # known from the event, or renewed before it arrived
        polar = Polar(monkeypatch, sub)
        row.polar_state = {"personal": {"id": "s1", **entry}}
        for plan, interval in (("max", "month"), ("max", "year")):
            with pytest.raises(HTTPException) as e:
                await billing.change_plan(billing.ChangeIn(plan=plan, interval=interval), user=u, db=db())
            assert e.value.status_code == 409 and e.value.detail["code"] == "renewing" and not polar.patches
    row.polar_state = {"personal": {"id": "s1", **waiting, "unpaid_since": None}}
    assert "confirm" in await billing.change_plan(billing.ChangeIn(plan="max", interval="month"), user=u, db=db())


async def test_company_seats_that_fail_to_charge_are_reported(monkeypatch, firm):
    polar = Polar(monkeypatch, running(10000, left=9), fail={3: 402})
    _, out = await confirmed(firm("max"), plan="company", interval="month", seats={"pro": 3, "max": 0})
    assert out["ok"] and out["seats_unpaid"]
    assert out["unused_credit_cents"] in (899, 900)  # $30 of credit, $21 used on the first seat
    assert polar.patches[-1] == {"discount_id": None}


async def test_a_timed_out_charge_never_promises_credit(monkeypatch, firm):
    """Polar may have charged before the connection failed: ask it, and promise nothing while it is unclear."""
    kw = {"plan": "company", "interval": "month", "seats": {"pro": 3, "max": 0}}
    Polar(monkeypatch, running(10000, left=9), fail={3: 500})
    _, out = await confirmed(firm("max"), **kw)
    assert out["seats_unpaid"] and out["unused_credit_cents"] is None
    Polar(monkeypatch, running(10000, left=9) | {"seats": 3}, fail={3: 500})  # it did go through
    _, out = await confirmed(firm("max"), **kw)
    assert out == {"ok": True}


async def test_a_timed_out_upgrade_that_polar_applied_counts_and_keeps_renewing():
    calls = []

    def answer(request):
        calls.append((request.method, json.loads(request.content or b"null")))
        if request.method == "GET":
            return httpx.Response(200, json={"id": "s1", "product_id": "prod_max_m"})
        return httpx.Response(500 if "product_id" in calls[-1][1] else 200, json={"id": "s1"})
    c = PolarClient("tok", "sandbox", transport=httpx.MockTransport(answer))
    await upgrade.run(c, {"id": "s1", "cancel_at_period_end": True}, "prod_max_m", 10000, 1, 0, NOW)
    assert ("PATCH", {"cancel_at_period_end": True}) not in calls
    assert calls[-1] == ("PATCH", {"discount_id": None})


async def test_a_credit_worth_more_than_the_new_plan_is_refused(monkeypatch, firm):
    polar = Polar(monkeypatch, running(25000, left=300, days=365))
    with pytest.raises(HTTPException) as e:
        await billing.change_plan(billing.ChangeIn(plan="max", interval="month"), user=firm("pro", "year"), db=db())
    assert e.value.status_code == 409 and e.value.detail["code"] == "credit_exceeds"
    assert len(polar.requests) == 1  # nothing created


async def test_an_unpaid_period_gives_no_credit(monkeypatch, firm):
    polar = Polar(monkeypatch, running(2500) | {"status": "past_due"})
    quote, _ = await confirmed(firm("pro"), plan="max", interval="month")
    assert quote == {"charge_cents": 10000, "credit_cents": 0}
    assert polar.patches[0]["discount_id"] is None


async def test_company_to_personal_says_to_cancel_first(monkeypatch, firm):
    polar = Polar(monkeypatch, {})
    u = firm("pro")
    monkeypatch.setattr(billing, "_subscription", AsyncMock(return_value=company_row(u.id)))
    with pytest.raises(HTTPException) as e:
        await billing.change_plan(billing.ChangeIn(plan="pro", interval="month"), user=u, db=db())
    assert e.value.detail["code"] == "company_running" and not polar.requests


async def test_a_mid_month_upgrade_keeps_the_share_of_pages_it_was_credited_for(bound):  # noqa: F811
    fdb = FakeDb(owner_of_firm(), sub_row())
    await polar_apply.handle(fdb, sub_event(), mock_client({"sub_1": polar_sub()}), NOW)
    fdb.usage = [(FIRM, 1000)]
    later = NOW + timedelta(minutes=5)
    sub = polar_sub("sub_1", "prod_max_m", created=NOW, start=later, modified=later)
    await polar_apply.handle(fdb, sub_event(), mock_client({"sub_1": sub}), later)
    carried = [r for r in fdb.added if isinstance(r, AAPageUsage)]
    assert [(r.user_id, r.pages, r.pool_pages, r.cycle_start) for r in carried] == [(FIRM, 1000, 0, later)]
    end = fdb.row.current_period_end  # a renewal is a fresh month: nothing carried
    sub = polar_sub("sub_1", "prod_max_m", created=NOW, start=end, modified=end)
    await polar_apply.handle(fdb, sub_event(), mock_client({"sub_1": sub}), end)
    assert len([r for r in fdb.added if isinstance(r, AAPageUsage)]) == 1


async def test_half_the_month_left_carries_half_the_pages():
    fdb = FakeDb(None)
    fdb.usage = [(FIRM, 1001)]
    old = (START, START + timedelta(days=30))
    assert await allowance.carry_used(fdb, FIRM, old, START + timedelta(days=15)) == 501
    assert await allowance.carry_used(fdb, FIRM, old, old[1]) == 0


@pytest.mark.parametrize("product, interval", [("prod_max_m", "month"), ("prod_pro_y", "year")])
async def test_an_upgrade_moves_the_billing_date_and_the_page_cycle(bound, product, interval):  # noqa: F811
    fdb = FakeDb(owner_of_firm(), sub_row())
    await polar_apply.handle(fdb, sub_event(), mock_client({"sub_1": polar_sub()}), NOW)
    day15 = NOW + timedelta(days=15)
    sub = polar_sub("sub_1", product, created=NOW, start=day15, modified=day15)
    await polar_apply.handle(fdb, sub_event(), mock_client({"sub_1": sub}), day15)
    r = fdb.row
    assert (r.interval, r.status, r.current_period_start, r.cycle_anchor) == (interval, "active", day15, day15)
    assert compute.cycle_window(view(r), day15)[0] == day15
    assert polar_apply.orphan_ids(r.polar_state) == []  # one subscription throughout


async def test_a_credit_left_behind_is_cleared_by_the_webhook(bound):  # noqa: F811
    sub = polar_sub() | {"discount": {"amounts": {"usd": 1250}, "metadata": {upgrade.CREDIT_KEY: "1"}}}
    for status in (200, 403):  # Polar refusing must not lose the event itself
        patches = []

        def answer(request, status=status, patches=patches):
            if request.method == "PATCH":
                patches.append(json.loads(request.content))
                return httpx.Response(status, json={})
            return httpx.Response(200, json=sub)
        client = PolarClient("tok", "sandbox", transport=httpx.MockTransport(answer))
        assert await polar_apply.handle(FakeDb(owner_of_firm(), sub_row()), sub_event(), client, NOW) == "applied"
        assert patches == [{"discount_id": None}]


def owner_of_firm():
    from tests.test_polar_webhook import owner as firm_owner
    return firm_owner()
