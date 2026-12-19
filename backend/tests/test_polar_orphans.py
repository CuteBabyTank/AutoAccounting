"""Polar subscriptions the row drops or never follows while Polar still bills them: cancelled at their period end
after the commit, kept in `polar_state["orphans"]` when that fails, shown on the Plans page (never real Polar)."""

import json
import logging
from datetime import timedelta
from unittest.mock import AsyncMock

import httpx

from app.routers import billing
from app.services.plans import allowance
from app.services.polar import apply as polar_apply
from app.services.polar.client import PolarClient
from tests.test_polar_billing import catalogue, db, manager  # noqa: F401 - fixture
from tests.test_polar_billing import owner as billing_owner
from tests.test_polar_webhook import (  # noqa: F401 - fixture
    FIRM, NOW, FakeDb, bound, company_firm, mock_client, owner, polar_sub, sub_event, sub_row,
)


class Polar:
    """GET answers `state[id]`; PATCH answers `patch_status` and is recorded."""

    def __init__(self, state, patch_status=200):
        self.state, self.patch_status, self.patches = state, patch_status, []

    def handler(self, request: httpx.Request) -> httpx.Response:
        sid = request.url.path.rsplit("/", 1)[1]
        if request.method == "PATCH":
            self.patches.append((sid, json.loads(request.content)))
            return httpx.Response(self.patch_status, json={"id": sid})
        return httpx.Response(200, json=self.state[sid])

    def client(self):
        return PolarClient("tok", "sandbox", transport=httpx.MockTransport(self.handler))


def sessions(fake):
    class Session:
        async def __aenter__(self):
            fake.commit = AsyncMock()
            return fake

        async def __aexit__(self, *a):
            return False
    return Session


async def test_a_dropped_company_level_is_collected_for_cancel(bound):
    fake = await company_firm()
    orphans = []
    newer = {"sub_new": polar_sub("sub_new", "prod_max_m", created=NOW + timedelta(days=1),
                                  modified=NOW + timedelta(days=1))}
    await polar_apply.handle(fake, sub_event(sid="sub_new"), mock_client(newer), NOW, orphans=orphans)
    assert orphans == [(FIRM, "sub_p")]


async def test_a_superseded_subscription_still_billing_is_collected(bound):
    fake = FakeDb(owner(), sub_row())
    b = {"sub_b": polar_sub("sub_b", "prod_max_m", created=NOW + timedelta(minutes=1))}
    await polar_apply.handle(fake, sub_event(sid="sub_b"), mock_client(b), NOW)
    orphans = []
    a = {"sub_a": polar_sub("sub_a", "prod_pro_m", created=NOW)}
    assert await polar_apply.handle(fake, sub_event(sid="sub_a"), mock_client(a), NOW, orphans=orphans) \
        == "superseded"
    assert orphans == [(FIRM, "sub_a")]


async def test_a_superseded_subscription_already_cancelling_is_left_alone(bound):
    fake = await company_firm()
    orphans = []
    old = {"sub_old": polar_sub("sub_old", "prod_pro_m", created=NOW - timedelta(days=60),
                                modified=NOW + timedelta(hours=1), cancel_at_period_end=True)}
    assert await polar_apply.handle(fake, sub_event(sid="sub_old"), mock_client(old), NOW, orphans=orphans) \
        == "superseded"
    ended = {"sub_old": polar_sub("sub_old", "prod_pro_m", status="canceled", created=NOW - timedelta(days=60))}
    await polar_apply.handle(fake, sub_event("subscription.revoked", "sub_old"), mock_client(ended), NOW,
                             orphans=orphans)
    assert orphans == []


async def test_cancel_orphans_cancels_at_period_end(bound, caplog):
    fake = FakeDb(owner(), sub_row())
    polar = Polar({"sub_a": polar_sub("sub_a")})
    with caplog.at_level(logging.INFO, logger="app.services.polar.apply"):
        await polar_apply.cancel_orphans(polar.client(), [(FIRM, "sub_a")], sessions(fake))
    assert polar.patches == [("sub_a", {"cancel_at_period_end": True})]
    assert "polar.orphan_cancel sub=sub_a ok=True" in caplog.text
    assert polar_apply.orphan_ids(fake.row.polar_state) == []


async def test_a_failed_cancel_is_kept_deduped_and_cleared_once_polar_cancels(bound, caplog):
    fake = await company_firm()
    polar = Polar({"sub_a": polar_sub("sub_a", created=NOW - timedelta(days=9))}, patch_status=503)
    with caplog.at_level(logging.INFO, logger="app.services.polar.apply"):
        await polar_apply.cancel_orphans(polar.client(), [(FIRM, "sub_a")], sessions(fake))
        await polar_apply.cancel_orphans(polar.client(), [(FIRM, "sub_a")], sessions(fake))
    assert "polar.orphan_cancel sub=sub_a ok=False" in caplog.text
    assert fake.row.polar_state["orphans"] == ["sub_a"]
    assert fake.row.polar_subscription_ids == {"pro": "sub_p"}  # derive / seats ignore the list
    # Seats and the followed subscription still work with the list in place.
    pro = {"sub_p": polar_sub("sub_p", "prod_cp_m", seats=5, modified=NOW + timedelta(hours=1))}
    await polar_apply.handle(fake, sub_event(sid="sub_p"), mock_client(pro), NOW)
    assert fake.row.seats == {"pro": 5} and fake.row.polar_state["orphans"] == ["sub_a"]
    # The owner cancels it in the portal: Polar's event shows the scheduled cancel, and the list empties.
    cancelling = {"sub_a": polar_sub("sub_a", created=NOW - timedelta(days=9), modified=NOW + timedelta(hours=2),
                                     cancel_at_period_end=True)}
    await polar_apply.handle(fake, sub_event("subscription.canceled", "sub_a"), mock_client(cancelling), NOW)
    assert polar_apply.orphan_ids(fake.row.polar_state) == [] and "orphans" not in fake.row.polar_state
    assert fake.row.polar_subscription_ids == {"pro": "sub_p"}


async def test_derive_ignores_the_orphans_key():
    row = sub_row(polar_state={"orphans": ["sub_x"], "pro": {"id": "sub_p", "plan_key": "company", "interval": "month",
                                                             "status": "active", "seats": 2, "anchor": True,
                                                             "period_start": NOW.isoformat(),
                                                             "period_end": (NOW + timedelta(days=31)).isoformat()}})
    polar_apply.derive(row, now=NOW)
    assert row.polar_subscription_ids == {"pro": "sub_p"} and row.seats == {"pro": 2}


async def test_status_counts_orphans_for_the_owner_only(monkeypatch, catalogue):  # noqa: F811
    u = billing_owner()
    row = sub_row(enterprise_id=u.id, polar_state={"orphans": ["sub_x", "sub_y"]})
    monkeypatch.setattr(allowance, "load", AsyncMock(return_value=(None, None)))
    monkeypatch.setattr(billing, "_subscription", AsyncMock(return_value=row))
    assert (await billing.status(user=u, db=db()))["orphans"] == 2
    assert "orphans" not in await billing.status(user=manager(u.id), db=db())
