"""Polar's sandbox in production hands out nothing real: only the firms in POLAR_SANDBOX_FIRMS may use billing, and
the webhook ignores everyone else's events. "unset" (Secret Manager can't hold an empty value) means not set."""

import uuid
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException

from app.config import Settings, settings
from app.routers import billing
from app.services.plans import allowance
from app.services.polar import apply as polar_apply
from app.services.polar import client as polar_client
from tests.test_polar_billing import Polar, catalogue, db, owner  # noqa: F401 - fixture
from tests.test_polar_webhook import FIRM, NOW, FakeDb, bound, mock_client, order, polar_sub, sub_event, sub_row  # noqa: F401
from tests.test_polar_webhook import owner as firm_owner


@pytest.fixture
def sandbox_prod(monkeypatch):
    monkeypatch.setattr(settings, "environment", "production")
    monkeypatch.setattr(settings, "polar_server", "sandbox")
    monkeypatch.setattr(settings, "polar_access_token", "tok")
    monkeypatch.setattr(settings, "polar_sandbox_firms", "")


def test_firm_allowed_only_in_the_list_while_sandbox_runs_in_production(monkeypatch, sandbox_prod):
    a, b = uuid.uuid4(), uuid.uuid4()
    monkeypatch.setattr(settings, "polar_sandbox_firms", f" {a} , not-a-uuid,")
    assert polar_client.firm_allowed(a) and not polar_client.firm_allowed(b)
    assert polar_client.configured_for(a) and not polar_client.configured_for(b)
    monkeypatch.setattr(settings, "polar_server", "production")
    assert polar_client.firm_allowed(b)
    monkeypatch.setattr(settings, "polar_server", "sandbox")
    monkeypatch.setattr(settings, "environment", "development")
    assert polar_client.firm_allowed(b)


@pytest.mark.parametrize("call", [
    lambda u, d: billing.checkout(billing.CheckoutIn(plan="pro", interval="month"), user=u, db=d),
    lambda u, d: billing.change_seats(billing.SeatsIn(level="pro", add=1), user=u, db=d),
    lambda u, d: billing.change_plan(billing.ChangeIn(plan="max", interval="month"), user=u, db=d),
    lambda u, d: billing.portal(user=u),
    lambda u, d: billing.buy_pack(user=u, db=d),
])
async def test_owner_routes_are_503_for_firms_not_in_the_list(monkeypatch, catalogue, sandbox_prod, call):  # noqa: F811
    polar = Polar()
    monkeypatch.setattr(polar_client, "get_client", lambda: polar_client.PolarClient("tok", "sandbox"))
    with pytest.raises(HTTPException) as e:
        await call(owner(), db())
    assert e.value.status_code == 503 and e.value.detail == "Billing isn't set up yet" and not polar.requests


async def test_status_says_not_configured_for_firms_not_in_the_list(monkeypatch, catalogue, sandbox_prod):  # noqa: F811
    u = owner()
    monkeypatch.setattr(allowance, "load", AsyncMock(return_value=(None, None)))
    monkeypatch.setattr(billing, "_subscription", AsyncMock(return_value=None))
    assert (await billing.status(user=u, db=db()))["billing_configured"] is False
    monkeypatch.setattr(settings, "polar_sandbox_firms", str(u.id))
    assert (await billing.status(user=u, db=db()))["billing_configured"] is True


async def test_webhook_ignores_firms_not_in_the_list(monkeypatch, sandbox_prod, bound):
    fake = FakeDb(firm_owner(), sub_row())
    with pytest.raises(polar_apply.Unapplied, match="sandbox_not_allowed"):
        await polar_apply.handle(fake, sub_event(), mock_client({"sub_1": polar_sub()}), NOW)
    with pytest.raises(polar_apply.Unapplied, match="sandbox_not_allowed"):
        await polar_apply.handle(fake, order(), None, NOW)
    assert fake.row.plan_key == "trial" and fake.pool is None and bound == []
    monkeypatch.setattr(settings, "polar_sandbox_firms", str(FIRM))
    assert await polar_apply.handle(fake, sub_event(), mock_client({"sub_1": polar_sub()}), NOW) == "applied"


@pytest.mark.parametrize("raw", ["", "unset", " unset "])
def test_unset_secrets_mean_not_configured(monkeypatch, raw):
    monkeypatch.setenv("POLAR_ACCESS_TOKEN", raw)
    monkeypatch.setenv("POLAR_WEBHOOK_SECRET", raw)
    s = Settings()
    assert s.polar_access_token == "" and s.polar_webhook_secret == ""
    monkeypatch.setenv("POLAR_ACCESS_TOKEN", "polar_oat_real")
    assert Settings().polar_access_token == "polar_oat_real"
