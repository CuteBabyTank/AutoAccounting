"""Polar billing routes (owner only), the Polar client's error mapping, and the webhook's abuse-middleware pass."""

import json
import uuid
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from fastapi import HTTPException
from starlette.requests import Request
from starlette.responses import Response

from app.config import settings
from app.models.user import User, UserRole
from app.routers import billing
from app.services import invites
from app.services.plans import allowance
from app.services.polar import client as polar_client
from app.services.polar.client import PolarClient, PolarRejected, PolarUnavailable
from tests.test_polar_webhook import plans, sub_row

NOW = datetime(2026, 12, 19, 3, tzinfo=timezone.utc)


def owner():
    u = User(id=uuid.uuid4(), email="owner@example.test", role=UserRole.ENTERPRISE, is_active=True)
    u.space_id = u.id
    return u


def manager(firm):
    u = User(id=uuid.uuid4(), email="m@example.test", role=UserRole.MANAGER, is_active=True, enterprise_id=firm)
    u.space_id = firm
    return u


class Polar:
    """A MockTransport Polar recording requests; `answer(request)` may be replaced per test."""

    def __init__(self, status=200, body=None):
        self.requests, self.status, self.body = [], status, body

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.requests.append((request.method, request.url.path, json.loads(request.content or b"null")))
        if isinstance(self.status, Exception):
            raise self.status
        if request.method == "GET":
            return httpx.Response(self.status, json=self.body or {"id": "sub_p", "seats": 3})
        return httpx.Response(self.status, json=self.body or {"url": "https://polar.test/checkout/1",
                                                              "customer_portal_url": "https://polar.test/portal"})

    def install(self, monkeypatch, configured=True):
        monkeypatch.setattr(polar_client, "configured", lambda: configured)
        monkeypatch.setattr(polar_client, "get_client",
                            lambda: PolarClient("tok", "sandbox", transport=httpx.MockTransport(self.handler)))


@pytest.fixture
def catalogue(monkeypatch):
    found = {p.key: p for p in plans()}
    found["company"].seat_levels = {"pro": {"price_month_cents": 2200}, "max": {"price_month_cents": 9000}}
    monkeypatch.setattr(billing, "_plans", AsyncMock(return_value=found))
    monkeypatch.setattr(settings, "frontend_url", "https://app.example.test,http://localhost:3001")


def people(monkeypatch, firm, *levels):
    table = {firm: "pro"}
    for lvl in levels:
        table[uuid.uuid4()] = lvl
    monkeypatch.setattr(allowance, "seat_levels", AsyncMock(return_value=table))


def db():
    return SimpleNamespace(commit=AsyncMock(), add=lambda row: None, execute=AsyncMock())


# --- checkout ---------------------------------------------------------------------------------------------------

async def test_checkout_by_a_manager_is_403(monkeypatch, catalogue):
    Polar().install(monkeypatch)
    with pytest.raises(HTTPException) as e:
        await billing.checkout(billing.CheckoutIn(plan="pro", interval="month"), user=manager(uuid.uuid4()), db=db())
    assert e.value.status_code == 403


async def test_checkout_for_another_firms_space_is_403_even_for_an_owner(monkeypatch, catalogue):
    """An owner working in someone else's space acts there as a member, never as its owner."""
    Polar().install(monkeypatch)
    u = owner()
    u.role, u.space_id = UserRole.EMPLOYEE, uuid.uuid4()
    with pytest.raises(HTTPException) as e:
        await billing.checkout(billing.CheckoutIn(plan="pro", interval="month"), user=u, db=db())
    assert e.value.status_code == 403


async def test_company_checkout_with_one_seat_is_422(monkeypatch, catalogue):
    Polar().install(monkeypatch)
    u = owner()
    people(monkeypatch, u.id)
    monkeypatch.setattr(billing, "_subscription", AsyncMock(return_value=sub_row(enterprise_id=u.id)))
    body = billing.CheckoutIn(plan="company", interval="month", seats={"pro": 1})
    with pytest.raises(HTTPException) as e:
        await billing.checkout(body, user=u, db=db())
    assert e.value.status_code == 422 and e.value.detail["code"] == "min_seats"


async def test_company_has_one_kind_of_seat(monkeypatch, catalogue):
    """A second kind would be a second Polar subscription."""
    polar = Polar()
    polar.install(monkeypatch)
    u = owner()
    people(monkeypatch, u.id)
    monkeypatch.setattr(billing, "_subscription", AsyncMock(return_value=None))
    for seats, code in (({"pro": 2, "max": 2}, "one_level"), ({"max": 1}, "min_seats"), ({}, "min_seats")):
        with pytest.raises(HTTPException) as e:
            await billing.checkout(billing.CheckoutIn(plan="company", interval="month", seats=seats), user=u, db=db())
        assert e.value.status_code == 422 and e.value.detail["code"] == code
    assert polar.requests == []
    # All Max works whatever level people's memberships hold: they all sit on the firm's kind of seat.
    await billing.checkout(billing.CheckoutIn(plan="company", interval="month", seats={"max": 2}), user=u, db=db())
    assert polar.requests[0][2]["products"] == ["prod_cm_m"] and polar.requests[0][2]["seats"] == 2


async def test_company_checkout_needs_a_seat_per_person(monkeypatch, catalogue):
    Polar().install(monkeypatch)
    u = owner()
    people(monkeypatch, u.id, "pro", "pro")
    monkeypatch.setattr(billing, "_subscription", AsyncMock(return_value=None))
    body = billing.CheckoutIn(plan="company", interval="month", seats={"pro": 2})
    with pytest.raises(HTTPException) as e:
        await billing.checkout(body, user=u, db=db())
    assert e.value.status_code == 422 and e.value.detail["code"] == "seats_short"


async def test_checkout_without_a_token_is_503(monkeypatch, catalogue):
    Polar().install(monkeypatch, configured=False)
    with pytest.raises(HTTPException) as e:
        await billing.checkout(billing.CheckoutIn(plan="pro", interval="month"), user=owner(), db=db())
    assert e.value.status_code == 503 and e.value.detail == "Billing isn't set up yet"


async def test_polar_down_is_502(monkeypatch, catalogue):
    Polar(status=500).install(monkeypatch)
    u = owner()
    people(monkeypatch, u.id)
    monkeypatch.setattr(billing, "_subscription", AsyncMock(return_value=sub_row(enterprise_id=u.id)))
    with pytest.raises(HTTPException) as e:
        await billing.checkout(billing.CheckoutIn(plan="pro", interval="month"), user=u, db=db())
    assert e.value.status_code == 502 and e.value.detail == "Billing is unavailable right now"


async def test_checkout_sends_products_list_firm_and_success_url(monkeypatch, catalogue):
    polar = Polar()
    polar.install(monkeypatch)
    u = owner()
    people(monkeypatch, u.id, "pro")
    monkeypatch.setattr(billing, "_subscription", AsyncMock(return_value=sub_row(enterprise_id=u.id)))
    body = billing.CheckoutIn(plan="company", interval="year", seats={"pro": 2})
    out = await billing.checkout(body, user=u, db=db())
    assert out == {"url": "https://polar.test/checkout/1"}
    method, path, sent = polar.requests[0]
    assert (method, path) == ("POST", "/v1/checkouts/")
    assert sent["products"] == ["prod_cp_y"] and sent["seats"] == 2
    assert sent["external_customer_id"] == str(u.id)
    assert sent["metadata"] == {"firm_id": str(u.id), "plan_key": "company", "level": "pro"}
    assert sent["success_url"] == "https://app.example.test/accounting/plans?checkout={CHECKOUT_ID}"


async def test_checkout_refuses_a_second_paid_plan(monkeypatch, catalogue):
    Polar().install(monkeypatch)
    u = owner()
    paid = sub_row(enterprise_id=u.id, plan_key="pro", status="active", polar_subscription_ids={"personal": "s"})
    monkeypatch.setattr(billing, "_subscription", AsyncMock(return_value=paid))
    with pytest.raises(HTTPException) as e:
        await billing.checkout(billing.CheckoutIn(plan="max", interval="month"), user=u, db=db())
    assert e.value.status_code == 409 and e.value.detail["code"] == "has_plan"


async def test_checkout_without_product_ids_is_503(monkeypatch, catalogue):
    Polar().install(monkeypatch)
    bare = {p.key: p for p in plans()}
    bare["pro"].polar_product_ids = None
    monkeypatch.setattr(billing, "_plans", AsyncMock(return_value=bare))
    u = owner()
    people(monkeypatch, u.id)
    monkeypatch.setattr(billing, "_subscription", AsyncMock(return_value=None))
    with pytest.raises(HTTPException) as e:
        await billing.checkout(billing.CheckoutIn(plan="pro", interval="month"), user=u, db=db())
    assert e.value.status_code == 503


# --- seats ------------------------------------------------------------------------------------------------------

def company_row(firm, seats=None, ids=None):
    return sub_row(enterprise_id=firm, plan_key="company", status="active", interval="month",
                   seats=seats or {"pro": 3}, polar_subscription_ids=ids or {"pro": "sub_p"})


async def test_seat_remove_below_occupied_is_409(monkeypatch, catalogue):
    polar = Polar(body={"id": "sub_p", "seats": 3})
    polar.install(monkeypatch)
    u = owner()
    people(monkeypatch, u.id, "pro", "pro")  # three Pro seats taken
    monkeypatch.setattr(billing, "_subscription", AsyncMock(return_value=company_row(u.id)))
    with pytest.raises(HTTPException) as e:
        await billing.change_seats(billing.SeatsIn(level="pro", remove=1), user=u, db=db())
    assert e.value.status_code == 409 and e.value.detail["code"] == "seats_in_use"
    assert [r[0] for r in polar.requests] == ["GET"]  # nothing changed at Polar


async def test_a_seat_is_charged_now_once_confirmed(monkeypatch, catalogue):
    polar = Polar(body={"id": "sub_p", "seats": 3})
    polar.install(monkeypatch)
    u = owner()
    people(monkeypatch, u.id, "pro")
    row = company_row(u.id)
    row.polar_state = {"pro": {"id": "sub_p", "seats": 3}}
    monkeypatch.setattr(billing, "_subscription", AsyncMock(return_value=row))
    session = db()
    now = datetime.now(timezone.utc)
    polar.body |= {"current_period_start": (now - timedelta(days=15)).isoformat(),
                   "current_period_end": (now + timedelta(days=15)).isoformat()}
    quote = await billing.change_seats(billing.SeatsIn(level="pro", add=1), user=u, db=session)
    assert quote == {"confirm": {"charge_cents": 1100}}  # half of the month left
    assert {m for m, _, _ in polar.requests} == {"GET"} and row.seats == {"pro": 3}
    assert await billing.change_seats(billing.SeatsIn(level="pro", add=1, charge_cents=1100), user=u, db=session) == \
        {"level": "pro", "seats": 4}
    assert polar.requests[-1] == ("PATCH", "/v1/subscriptions/sub_p", {"seats": 4, "proration_behavior": "invoice"})
    session.commit.assert_awaited()
    # Written at once (the webhook confirms later), so the invite right after finds the new seat.
    assert row.seats == {"pro": 4} and row.polar_state["pro"]["seats"] == 4
    company = allowance.plan_view(next(p for p in plans() if p.key == "company"))
    assert invites.seat_refusal(allowance.sub_view(row), company, "pro", 3, NOW) is None
    assert invites.seat_refusal(allowance.sub_view(row), company, "pro", 4, NOW)["code"] == "no_seat"


async def test_seat_remove_writes_the_new_count(monkeypatch, catalogue):
    Polar(body={"id": "sub_p", "seats": 4}).install(monkeypatch)
    u = owner()
    people(monkeypatch, u.id, "pro")
    row = company_row(u.id, seats={"pro": 4})
    monkeypatch.setattr(billing, "_subscription", AsyncMock(return_value=row))
    await billing.change_seats(billing.SeatsIn(level="pro", remove=1), user=u, db=db())
    assert row.seats == {"pro": 3}


async def test_seats_of_the_other_kind_are_refused(monkeypatch, catalogue):
    polar = Polar()
    polar.install(monkeypatch)
    u = owner()
    monkeypatch.setattr(billing, "_subscription", AsyncMock(return_value=company_row(u.id)))
    with pytest.raises(HTTPException) as e:
        await billing.change_seats(billing.SeatsIn(level="max", add=1), user=u, db=db())
    assert e.value.status_code == 409 and e.value.detail["code"] == "one_level" and polar.requests == []


async def test_seats_need_company(monkeypatch, catalogue):
    Polar().install(monkeypatch)
    u = owner()
    monkeypatch.setattr(billing, "_subscription", AsyncMock(return_value=sub_row(enterprise_id=u.id)))
    with pytest.raises(HTTPException) as e:
        await billing.change_seats(billing.SeatsIn(level="pro", add=1), user=u, db=db())
    assert e.value.status_code == 409 and e.value.detail["code"] == "not_company"


# --- change, portal ---------------------------------------------------------------------------------------------

async def test_company_to_personal_with_members_is_409(monkeypatch, catalogue):
    Polar().install(monkeypatch)
    u = owner()
    people(monkeypatch, u.id, "pro")
    monkeypatch.setattr(billing, "_subscription", AsyncMock(return_value=company_row(u.id)))
    with pytest.raises(HTTPException) as e:
        await billing.change_plan(billing.ChangeIn(plan="pro", interval="month"), user=u, db=db())
    assert e.value.status_code == 409 and e.value.detail["code"] == "has_members"


def on_max(monkeypatch, u, **kw):
    state = {"personal": {"id": "s1", "plan_key": "max", "interval": "month", "status": "active", "seats": 1}}
    row = sub_row(enterprise_id=u.id, plan_key="max", status="active", interval="month",
                  polar_subscription_ids={"personal": "s1"}, polar_state=state, **kw)
    monkeypatch.setattr(billing, "_subscription", AsyncMock(return_value=row))
    return row


async def test_a_downgrade_waits_for_the_billing_date_and_can_be_dropped(monkeypatch, catalogue):
    at = "2027-01-22T17:53:07Z"
    polar = Polar(body={"id": "s1", "pending_update": {"product_id": "prod_pro_m", "applies_at": at}})
    polar.install(monkeypatch)
    u = owner()
    row = on_max(monkeypatch, u)
    assert await billing.change_plan(billing.ChangeIn(plan="pro", interval="month"), user=u, db=db()) == {"ok": True}
    assert polar.requests[1:] == [("PATCH", "/v1/subscriptions/s1",
                                   {"product_id": "prod_pro_m", "proration_behavior": "next_period"})]
    found = await billing._plans(None)
    assert row.plan_key == "max"  # until then
    assert billing._scheduled(row, found) == {"plan_key": "pro", "plan_name": found["pro"].name, "interval": "month",
                                              "at": at, "level": None}
    row.cancel_at_period_end = True  # cancelled in the portal meanwhile: the plan ends instead
    assert billing._scheduled(row, found) is None
    row.cancel_at_period_end = False
    assert await billing.change_plan(billing.ChangeIn(plan="max", interval="month"), user=u, db=db()) == {"ok": True}
    assert polar.requests[2][2] == {"pending_update": None} and billing._scheduled(row, found) is None
    await billing.change_plan(billing.ChangeIn(plan="max", interval="month"), user=u, db=db())
    assert len(polar.requests) == 3  # nothing left to drop


async def test_a_downgrade_never_restarts_a_cancelled_plan(monkeypatch, catalogue):
    polar = Polar()
    polar.install(monkeypatch)
    u = owner()
    on_max(monkeypatch, u, cancel_at_period_end=True)
    with pytest.raises(HTTPException) as e:
        await billing.change_plan(billing.ChangeIn(plan="pro", interval="month"), user=u, db=db())
    assert e.value.status_code == 409 and e.value.detail["code"] == "cancelling"
    assert [m for m, _, _ in polar.requests] == ["GET"]


async def test_dropping_a_change_polar_no_longer_has_is_fine():
    c = PolarClient("tok", "sandbox", transport=httpx.MockTransport(lambda r: httpx.Response(422, json={})))
    await c.clear_scheduled("s1")


async def test_portal_returns_the_session_url(monkeypatch, catalogue):
    polar = Polar()
    polar.install(monkeypatch)
    u = owner()
    assert await billing.portal(user=u) == {"url": "https://polar.test/portal"}
    assert polar.requests[0][2] == {"external_customer_id": str(u.id),
                                    "return_url": "https://app.example.test/accounting/plans"}


async def test_status_shows_prices_only_to_the_owner(monkeypatch, catalogue):
    u = owner()
    monkeypatch.setattr(allowance, "load", AsyncMock(return_value=(None, None)))
    monkeypatch.setattr(polar_client, "configured", lambda: False)
    monkeypatch.setattr(billing, "_subscription", AsyncMock(return_value=None))
    mine = await billing.status(user=u, db=db())
    theirs = await billing.status(user=manager(u.id), db=db())
    assert mine["is_owner"] and "prices" in mine and mine["billing_configured"] is False
    assert not theirs["is_owner"] and "prices" not in theirs and theirs["state"] == "lapsed"


# --- the client -------------------------------------------------------------------------------------------------

@pytest.mark.parametrize("status,error", [(401, PolarUnavailable), (503, PolarUnavailable), (422, PolarRejected)])
async def test_client_error_mapping(status, error):
    c = PolarClient("tok", "sandbox", transport=httpx.MockTransport(lambda r: httpx.Response(status, json={})))
    with pytest.raises(error):
        await c.get_subscription("sub_1")


async def test_client_transport_error_is_unavailable():
    def boom(request):
        raise httpx.ConnectError("no route")
    c = PolarClient("tok", "production", transport=httpx.MockTransport(boom))
    with pytest.raises(PolarUnavailable):
        await c.customer_portal("x", "https://a")


async def test_client_sends_bearer_to_the_chosen_server():
    seen = []

    def answer(request):
        seen.append((str(request.url), request.headers["authorization"]))
        return httpx.Response(200, json={"id": "s"})
    await PolarClient("tok", "production", transport=httpx.MockTransport(answer)).get_subscription("s")
    await PolarClient("tok", "sandbox", transport=httpx.MockTransport(answer)).get_subscription("s")
    assert seen == [("https://api.polar.sh/v1/subscriptions/s", "Bearer tok"),
                    ("https://sandbox-api.polar.sh/v1/subscriptions/s", "Bearer tok")]


async def test_client_refuses_path_like_ids():
    c = PolarClient("tok", "sandbox", transport=httpx.MockTransport(lambda r: httpx.Response(200, json={})))
    with pytest.raises(PolarRejected):
        await c.get_subscription("../customers")


# --- abuse middleware -------------------------------------------------------------------------------------------

async def _through_middleware(monkeypatch, path, headers, method="POST"):
    from app import main
    monkeypatch.setattr(settings, "environment", "production")
    monkeypatch.setattr(settings, "origin_lock", False)
    scope = {"type": "http", "method": method, "path": path, "raw_path": path.encode(), "query_string": b"",
             "headers": [(k.lower().encode(), v.encode()) for k, v in headers.items()],
             "client": ("203.0.113.9", 1234), "server": ("test", 443), "scheme": "https"}

    async def call_next(request):
        return Response("ok")
    return (await main.abuse_protection_middleware(Request(scope), call_next)).status_code


SIGNED = {"webhook-id": "msg_1", "webhook-timestamp": "1", "webhook-signature": "v1,x"}


async def test_webhook_passes_the_bot_check_with_the_three_headers(monkeypatch):
    ua = {"user-agent": "python-httpx/0.28"}
    assert await _through_middleware(monkeypatch, "/api/polar/webhook", {**ua, **SIGNED}) == 200
    assert await _through_middleware(monkeypatch, "/api/polar/webhook", ua) == 403
    partial = {k: v for k, v in SIGNED.items() if k != "webhook-signature"}
    assert await _through_middleware(monkeypatch, "/api/polar/webhook", {**ua, **partial}) == 403
    assert await _through_middleware(monkeypatch, "/api/billing/status", {**ua, **SIGNED}) == 403
    assert await _through_middleware(monkeypatch, "/api/polar/webhook", {**ua, **SIGNED}, method="PUT") == 403
    assert await _through_middleware(monkeypatch, "/api/polar/webhook", SIGNED) == 403  # empty UA, always


def test_polar_server_must_be_sandbox_or_production(monkeypatch):
    from app import config
    monkeypatch.setattr(config.settings, "polar_server", "staging")  # the module's own (some tests reload config)
    with pytest.raises(SystemExit):
        config.validate_secrets_at_startup()


# --- fix round 1 ------------------------------------------------------------------------------------------------

@pytest.mark.parametrize("days_left,refused", [(5, True), (-1, False)])
async def test_checkout_while_a_cancelled_plan_still_runs_is_409(monkeypatch, catalogue, days_left, refused):
    Polar().install(monkeypatch)
    u = owner()
    people(monkeypatch, u.id)
    row = sub_row(enterprise_id=u.id, plan_key="pro", status="canceled", polar_subscription_ids={"personal": "s"},
                  current_period_end=datetime.now(timezone.utc) + timedelta(days=days_left))
    monkeypatch.setattr(billing, "_subscription", AsyncMock(return_value=row))
    if refused:
        with pytest.raises(HTTPException) as e:
            await billing.checkout(billing.CheckoutIn(plan="max", interval="month"), user=u, db=db())
        assert e.value.status_code == 409 and e.value.detail == {
            "code": "has_plan", "message": "You already have a plan. Change it on the Plans page."}
    else:
        assert "url" in await billing.checkout(billing.CheckoutIn(plan="max", interval="month"), user=u, db=db())


async def test_seat_changes_lock_the_owner_row_first(monkeypatch, catalogue):
    Polar(body={"id": "sub_p", "seats": 3}).install(monkeypatch)
    u = owner()
    people(monkeypatch, u.id, "pro")
    order = []
    session = db()
    session.execute = AsyncMock(side_effect=lambda stmt: order.append(str(stmt)))

    async def sub(db_, firm):
        order.append("subscription")
        return company_row(u.id)
    monkeypatch.setattr(billing, "_subscription", sub)
    await billing.change_seats(billing.SeatsIn(level="pro", add=1), user=u, db=session)
    assert "FOR UPDATE" in order[0] and "users" in order[0] and order[1] == "subscription"


async def test_a_declined_seat_adds_nothing(monkeypatch, catalogue):
    def answer(request):
        return httpx.Response(200 if request.method == "GET" else 402, json={"id": "sub_p", "seats": 3})
    monkeypatch.setattr(polar_client, "configured", lambda: True)
    monkeypatch.setattr(polar_client, "get_client",
                        lambda: PolarClient("tok", "sandbox", transport=httpx.MockTransport(answer)))
    u = owner()
    row = company_row(u.id)
    monkeypatch.setattr(billing, "_subscription", AsyncMock(return_value=row))
    with pytest.raises(HTTPException) as e:
        await billing.change_seats(billing.SeatsIn(level="pro", add=1, charge_cents=2200), user=u, db=db())
    assert e.value.status_code == 409 and e.value.detail["code"] == "payment_failed" and row.seats == {"pro": 3}
