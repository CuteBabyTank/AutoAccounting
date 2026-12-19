"""Webhook failures: retryable ones answer 503 (Polar resends), permanent ones are recorded and answer 200, and a
retryable failure on the 5th attempt gives up (200) so one bad event can't get the endpoint disabled. Admin replay."""

import logging
import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from fastapi import HTTPException
from sqlalchemy.exc import DBAPIError, IntegrityError, OperationalError

from app.models.user import User, UserRole
from app.routers import admin_plans, billing
from app.services.polar import apply as polar_apply
from app.services.polar import client as polar_client
from app.services.polar.client import PolarClient, PolarRejected, PolarUnavailable
from tests.test_polar_webhook import (  # noqa: F401 - fixtures
    NOW, Events, FakeDb, bound, client, event_body, owner, polar_sub, post, sub_row,
)


def _db_error(cls, sqlstate=None):
    orig = Exception("db")
    orig.sqlstate = sqlstate
    return cls("SELECT 1", {}, orig)


@pytest.mark.parametrize("exc,error,retry", [
    (PolarUnavailable("Polar answered 503"), "PolarUnavailable", True),
    (PolarRejected(404, "/subscriptions/x"), "polar_404", False),
    (PolarRejected(422, "/subscriptions/x"), "polar_422", False),
    (PolarRejected(400, "/subscriptions/{id}"), "polar_400", False),  # _safe refusals
    (_db_error(IntegrityError), "failed:IntegrityError", False),
    (_db_error(OperationalError), "OperationalError", True),
    (_db_error(DBAPIError, "40P01"), "DBAPIError", True),            # deadlock
    (_db_error(DBAPIError, "40001"), "DBAPIError", True),            # serialization failure
    (_db_error(DBAPIError, "22P02"), "failed:DBAPIError", False),
    (KeyError("boom"), "failed:KeyError", False),
])
def test_classify(exc, error, retry):
    assert billing.classify(exc) == (error, retry)


@pytest.mark.parametrize("status,retry", [(429, True), (401, True), (500, True), (404, False), (403, False)])
async def test_client_status_classes(status, retry):
    c = PolarClient("tok", "sandbox", transport=httpx.MockTransport(lambda r: httpx.Response(status, json={})))
    with pytest.raises(PolarUnavailable) as e:
        await c.get_subscription("sub_1")
    assert billing.classify(e.value)[1] is retry
    assert e.value.status == status


def install_real_apply(monkeypatch, fake, status=None):
    """The real apply_event with a fake session and a Polar answering `status` (or the subscription)."""
    def answer(request):
        if status is not None:
            return httpx.Response(status, json={})
        return httpx.Response(200, json=polar_sub())
    monkeypatch.setattr(polar_client, "get_client",
                        lambda: PolarClient("tok", "sandbox", transport=httpx.MockTransport(answer)))

    class Session:
        async def __aenter__(self):
            fake.commit, fake.rollback = AsyncMock(), AsyncMock()
            return fake

        async def __aexit__(self, *a):
            return False
    monkeypatch.setattr(billing, "async_session", Session)
    monkeypatch.setattr(billing, "run_orphan_cancels", AsyncMock())


_real = billing.apply_event


@pytest.fixture
def events(monkeypatch):
    e = Events()
    e.install(monkeypatch)
    monkeypatch.setattr(billing, "apply_event", _real)
    return e


def sub_body():
    return event_body("subscription.updated", {"id": "sub_1"})


async def test_polar_404_is_recorded_and_200(client, monkeypatch, events, bound, caplog):
    install_real_apply(monkeypatch, FakeDb(owner(), sub_row()), status=404)
    with caplog.at_level(logging.ERROR, logger="billing"):
        r = await post(client, sub_body(), "msg_404")
    assert r.status_code == 200
    assert events.rows["msg_404"] == {"type": "subscription.updated", "error": "polar_404", "processed": True}
    assert "polar.apply_permanent" in caplog.text


@pytest.mark.parametrize("status", [503, 429])
async def test_polar_503_and_429_are_503(client, monkeypatch, events, bound, status):
    install_real_apply(monkeypatch, FakeDb(owner(), sub_row()), status=status)
    r = await post(client, sub_body(), f"msg_{status}")
    assert r.status_code == 503 and events.rows[f"msg_{status}"]["processed"] is False


async def test_integrity_error_is_recorded_and_200(client, monkeypatch, events):
    install_real_apply(monkeypatch, FakeDb(owner(), sub_row()))
    monkeypatch.setattr(polar_apply, "handle", AsyncMock(side_effect=_db_error(IntegrityError)))
    r = await post(client, sub_body(), "msg_dup_key")
    assert r.status_code == 200
    assert events.rows["msg_dup_key"]["error"] == "failed:IntegrityError" and events.rows["msg_dup_key"]["processed"]


async def test_a_programming_error_is_recorded_and_200(client, monkeypatch, events):
    install_real_apply(monkeypatch, FakeDb(owner(), sub_row()))
    monkeypatch.setattr(polar_apply, "handle", AsyncMock(side_effect=KeyError("boom")))
    r = await post(client, sub_body(), "msg_bug")
    assert r.status_code == 200 and events.rows["msg_bug"]["error"] == "failed:KeyError"


async def test_the_fifth_retryable_failure_gives_up_with_200(client, monkeypatch, events, bound):
    install_real_apply(monkeypatch, FakeDb(owner(), sub_row()), status=503)
    for n in range(1, 5):
        assert (await post(client, sub_body(), "msg_flaky")).status_code == 503
        events.rows["msg_flaky"]["error"] = "PolarUnavailable"  # as finish wrote it: claimable again
        assert events.attempts["msg_flaky"] == n
    r = await post(client, sub_body(), "msg_flaky")
    assert r.status_code == 200 and events.attempts["msg_flaky"] == billing.MAX_ATTEMPTS
    assert events.rows["msg_flaky"] == {"type": "subscription.updated", "error": "gave_up:PolarUnavailable",
                                        "processed": True}


async def test_the_stored_payload_keeps_only_what_apply_reads(client, monkeypatch, events):
    body = event_body("order.paid", {"id": "ord_1", "product_id": "prod_pack", "units": 2,
                                     "customer": {"external_id": "x", "email": "a@b.test", "name": "Ana"},
                                     "billing_address": {"line1": "1 Street"}})
    monkeypatch.setattr(billing, "apply_event", AsyncMock(return_value=(None, True)))
    await post(client, body, "msg_payload")
    stored = events.payloads["msg_payload"]
    assert stored["type"] == "order.paid"
    assert stored["data"] == {"id": "ord_1", "product_id": "prod_pack", "units": 2, "customer": {"external_id": "x"}}


# --- admin replay -----------------------------------------------------------------------------------------------

def admin():
    return User(id=uuid.uuid4(), email="admin@example.test", role=UserRole.ADMIN, is_active=True)


async def test_replay_resets_and_applies_once(monkeypatch):
    calls = []
    payload = {"type": "order.paid", "timestamp": NOW.isoformat(), "data": {"id": "ord_1"}}

    async def reset(event_id):
        calls.append(("reset", event_id))
        return NOW, payload, "polar_404"

    async def apply(event_id, event, now, orphans=None):
        calls.append(("apply", event_id, event["type"]))
        return None, True

    async def finish(event_id, token, error, processed, now):
        calls.append(("finish", event_id, token, error, processed))
        return True
    monkeypatch.setattr(billing, "reset_event", reset)
    monkeypatch.setattr(billing, "apply_event", apply)
    monkeypatch.setattr(billing, "finish_event", finish)
    added = []
    db = SimpleNamespace(add=added.append, commit=AsyncMock())
    out = await admin_plans.replay_polar_event("msg_1", db=db, admin=admin())
    assert out == {"id": "msg_1", "processed": True, "error": None}
    assert [c[0] for c in calls] == ["reset", "apply", "finish"]
    assert calls[2][2] == NOW  # finished under the replay's own claim
    assert added and added[0].action == "polar_replay" and added[0].entity == "platform_settings"
    db.commit.assert_awaited()


async def test_replay_of_an_unknown_event_is_404(monkeypatch):
    monkeypatch.setattr(billing, "reset_event", AsyncMock(return_value=None))
    with pytest.raises(HTTPException) as e:
        await admin_plans.replay_polar_event("msg_none", db=SimpleNamespace(add=lambda r: None, commit=AsyncMock()),
                                             admin=admin())
    assert e.value.status_code == 404
