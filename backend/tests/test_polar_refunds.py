"""Refunds: Polar returns the money but keeps the subscription running, so a full refund of the current period's
payment ends it at once, and a refunded page pack takes back what is left of its pages."""

import uuid
from datetime import timedelta
from types import SimpleNamespace

import httpx
import pytest

from app.models.accounting import AAPagePoolEntry
from app.routers import billing
from app.services.polar import apply as polar_apply
from app.services.polar.client import PolarClient, PolarRejected, PolarUnavailable
from tests.test_polar_webhook import FIRM, NOW, FakeDb, bound, order, owner, polar_sub  # noqa: F401 - bound: fixture


class Db(FakeDb):
    async def execute(self, stmt):
        d = stmt.column_descriptions[0]
        if d["entity"] is AAPagePoolEntry and d["name"] == "pages":
            params = set(map(str, stmt.compile().params.values()))
            rows = [e.pages for e in self.entries if e.order_id in params]
            return SimpleNamespace(scalar_one_or_none=lambda: rows[0] if rows else None)
        return await super().execute(stmt)


def polar(sub, delete_status=200):
    calls = []

    def answer(request: httpx.Request) -> httpx.Response:
        calls.append(request.method)
        if request.method == "DELETE":
            return httpx.Response(delete_status, json={"id": "sub_1"})
        return httpx.Response(200, json=sub)
    return PolarClient("tok", "sandbox", transport=httpx.MockTransport(answer)), calls


def refund(status="refunded", reason="subscription_create", created=NOW, sub="sub_1", product="prod_pro_m", oid="ord_1"):
    return {"type": "order.refunded", "timestamp": NOW.isoformat(), "data": {
        "id": oid, "product_id": product, "status": status, "subscription_id": sub, "billing_reason": reason,
        "created_at": created.isoformat() if created else None, "customer": {"external_id": str(FIRM)}}}


@pytest.mark.parametrize("reason", ["subscription_create", "subscription_cycle", "subscription_update"])
async def test_a_full_refund_of_the_current_period_ends_the_subscription(bound, reason):  # noqa: F811
    client, calls = polar(polar_sub())
    assert await polar_apply.handle(Db(owner()), refund(reason=reason), client, NOW) == "revoked"
    assert calls == ["GET", "DELETE"]


@pytest.mark.parametrize("event, sub, outcome", [
    (refund(status="partially_refunded"), polar_sub(), "partial_refund"),
    (refund(created=NOW - timedelta(days=31)), polar_sub(), "earlier_period"),       # last month's payment
    (refund(reason="subscription_update", created=NOW + timedelta(days=9)), polar_sub(), "ignored"),  # seats
    (refund(reason="subscription_update", created=NOW - timedelta(seconds=11)), polar_sub(), "ignored"),  # 1st of 2
    (refund(product="prod_max_m", created=NOW - timedelta(hours=1)), polar_sub(), "earlier_plan"),
    (refund(), polar_sub(status="canceled", ended_at=NOW.isoformat()), "already_ended"),
])
async def test_other_refunds_leave_the_subscription_running(bound, event, sub, outcome):  # noqa: F811
    client, calls = polar(sub)
    assert await polar_apply.handle(Db(owner()), event, client, NOW) == outcome
    assert "DELETE" not in calls


async def test_a_scheduled_cancel_still_ends_at_once_when_refunded(bound):  # noqa: F811
    client, calls = polar(polar_sub(cancel_at_period_end=True))
    assert await polar_apply.handle(Db(owner()), refund(), client, NOW) == "revoked"


async def test_refund_naming_nothing_of_ours_never_revokes(bound):  # noqa: F811
    for sub in (polar_sub(customer={"external_id": str(uuid.uuid4())}), polar_sub(product="prod_other")):
        client, calls = polar(sub)
        with pytest.raises(polar_apply.Unapplied):
            await polar_apply.handle(Db(owner()), refund(), client, NOW)
        assert "DELETE" not in calls
    client, calls = polar(polar_sub())
    with pytest.raises(polar_apply.Unapplied, match="bad_event"):
        await polar_apply.handle(Db(owner()), refund(created=None), client, NOW)
    assert "DELETE" not in calls


async def test_revoke_answers():
    await polar({}, 403)[0].revoke("sub_1")  # already revoked: nothing left to do
    for status in (409, 500):  # 409 = locked by a pending update: Polar resends the event
        with pytest.raises(PolarUnavailable) as e:
            await polar({}, status)[0].revoke("sub_1")
        assert billing.classify(e.value) == ("PolarUnavailable", True)
    with pytest.raises(PolarRejected):
        await polar({}, 422)[0].revoke("sub_1")


def pack_refund(**kw):
    return refund(product="prod_pack", sub=None, reason="purchase", **kw)


async def test_a_refunded_pack_takes_its_pages_back_once(bound):  # noqa: F811
    db = Db(owner())
    await polar_apply.handle(db, order(), None, NOW)
    await polar_apply.handle(db, order("ord_2"), None, NOW)
    assert await polar_apply.handle(db, pack_refund(status="partially_refunded"), None, NOW) == "partial_refund"
    assert db.pool.pages == 1000
    assert await polar_apply.handle(db, pack_refund(), None, NOW) == "applied"
    assert await polar_apply.handle(db, pack_refund(), None, NOW) == "duplicate_order"
    assert db.pool.pages == 500 and [e.pages for e in db.entries] == [500, 500, -500]


async def test_pages_already_read_are_not_owed(bound):  # noqa: F811
    db = Db(owner())
    await polar_apply.handle(db, order(), None, NOW)
    db.pool.pages = 120
    await polar_apply.handle(db, pack_refund(), None, NOW)
    assert db.pool.pages == 0 and db.entries[-1].pages == -120


async def test_a_refund_arriving_before_the_payment_event_adds_no_pages(bound):  # noqa: F811
    db = Db(owner())
    assert await polar_apply.handle(db, pack_refund(), None, NOW) == "applied"
    assert await polar_apply.handle(db, order(), None, NOW) == "duplicate_order"
    assert db.pool is None or db.pool.pages == 0


def test_the_stored_payload_keeps_what_a_refund_replay_needs():
    event = refund()
    assert billing.stored_payload(event) == event
