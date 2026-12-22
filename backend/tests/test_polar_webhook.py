"""Polar webhooks: Standard Webhooks signatures, stored-then-applied events, out-of-order safety, page packs."""

import base64
import hashlib
import hmac
import json
import uuid
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from fastapi import FastAPI

from app.config import settings
from app.models.accounting import AAPagePool, AAPagePoolEntry, AAPageUsage, AASubscription
from app.models.plans import Plan
from app.models.user import User, UserRole
from app.routers import billing
from app.services import memberships
from app.services.plans import compute
from app.services.plans.allowance import plan_view, sub_view
from app.services.polar import apply as polar_apply
from app.services.polar import webhook
from app.services.polar.client import PolarClient, PolarUnavailable

NOW = datetime(2026, 12, 19, 3, tzinfo=timezone.utc)

# The Standard Webhooks specification's own example.
SPEC_SECRET = "whsec_MfKQ9r8GKYqrTwjUPD8ILPZIo2LaLaSw"
SPEC_ID = "msg_p5jXN8AQM9LWM0D4loKWxJek"
SPEC_TS = "1614265330"
SPEC_BODY = b'{"test": 2432232314}'
SPEC_SIG = "v1,g0hM9SsE+OTPJTGt/tmIKtSyZlE3uFJELVlNIOLJ1OE="
SPEC_NOW = datetime.fromtimestamp(int(SPEC_TS), tz=timezone.utc)


def headers(sig, msg_id=SPEC_ID, ts=SPEC_TS):
    return {"webhook-id": msg_id, "webhook-timestamp": ts, "webhook-signature": sig}


# --- signatures -------------------------------------------------------------------------------------------------

def test_known_answer_signature():
    assert webhook.sign(SPEC_BODY, SPEC_ID, SPEC_TS, SPEC_SECRET) == SPEC_SIG
    with pytest.raises(ValueError, match="not an event"):  # signature good; the spec body just isn't an event
        webhook.verify(SPEC_BODY, headers(SPEC_SIG), SPEC_SECRET, SPEC_NOW)


def event_body(etype="order.paid", data=None):
    return json.dumps({"type": etype, "timestamp": NOW.isoformat(), "data": data or {}}).encode()


def test_good_signature_returns_the_event():
    body = event_body()
    sig = webhook.sign(body, SPEC_ID, SPEC_TS, SPEC_SECRET)
    assert webhook.verify(body, headers(sig), SPEC_SECRET, SPEC_NOW)["type"] == "order.paid"


def test_wrong_signature_is_refused():
    body = event_body()
    bad = "v1," + base64.b64encode(b"x" * 32).decode()
    with pytest.raises(ValueError, match="bad signature"):
        webhook.verify(body, headers(bad), SPEC_SECRET, SPEC_NOW)
    with pytest.raises(ValueError):
        webhook.verify(body, headers(webhook.sign(body, SPEC_ID, SPEC_TS, SPEC_SECRET)), "whsec_b3RoZXI=", SPEC_NOW)


def test_timestamp_301_seconds_old_is_refused_300_is_fine():
    body = event_body()
    sig = webhook.sign(body, SPEC_ID, SPEC_TS, SPEC_SECRET)
    assert webhook.verify(body, headers(sig), SPEC_SECRET, SPEC_NOW + timedelta(seconds=300))
    with pytest.raises(ValueError, match="timestamp"):
        webhook.verify(body, headers(sig), SPEC_SECRET, SPEC_NOW + timedelta(seconds=301))
    with pytest.raises(ValueError, match="timestamp"):
        webhook.verify(body, headers(sig), SPEC_SECRET, SPEC_NOW - timedelta(seconds=301))


def test_several_signatures_one_valid_is_ok():
    body = event_body()
    good = webhook.sign(body, SPEC_ID, SPEC_TS, SPEC_SECRET)
    other = "v1," + base64.b64encode(b"y" * 32).decode()
    assert webhook.verify(body, headers(f"{other} v2,abc {good}"), SPEC_SECRET, SPEC_NOW)


def test_legacy_raw_secret_is_used_as_utf8_bytes():
    secret = "polar_whs_legacyraw0123456789"
    body = event_body()
    raw = hmac.new(secret.encode(), f"{SPEC_ID}.{SPEC_TS}.".encode() + body, hashlib.sha256).digest()
    sig = "v1," + base64.b64encode(raw).decode()
    assert webhook.verify(body, headers(sig), secret, SPEC_NOW)["type"] == "order.paid"


def test_missing_headers_are_refused():
    with pytest.raises(ValueError, match="missing"):
        webhook.verify(event_body(), {"webhook-id": "x", "webhook-timestamp": SPEC_TS}, SPEC_SECRET, SPEC_NOW)


# --- the route --------------------------------------------------------------------------------------------------

_real_apply_event = billing.apply_event


class Events:
    """polar_events in memory, and what was applied. `attempts[id]` counts claims."""

    def __init__(self):
        self.rows, self.applied, self.attempts, self.payloads = {}, [], {}, {}

    def install(self, monkeypatch, outcome=(None, True)):
        async def store(event_id, etype, payload=None):
            row = self.rows.get(event_id)
            if row is not None:
                if row["processed"]:
                    return billing.DUPLICATE, None, self.attempts.get(event_id, 1)
                if row["error"] is None:
                    return billing.IN_PROGRESS, None, self.attempts.get(event_id, 1)
                row["error"] = None  # a failed apply is claimed again
                self.attempts[event_id] = self.attempts.get(event_id, 0) + 1
                return billing.CLAIMED, NOW, self.attempts[event_id]
            self.rows[event_id] = {"type": etype, "error": None, "processed": False}
            self.attempts[event_id] = self.attempts.get(event_id, 0) + 1
            self.payloads[event_id] = payload
            return billing.CLAIMED, NOW, self.attempts[event_id]

        async def apply(event_id, event, now, orphans=None):
            self.applied.append(event_id)
            return outcome

        async def finish(event_id, token, error, processed, now):
            self.rows[event_id].update(error=error, processed=processed)
            return True
        monkeypatch.setattr(billing, "store_event", store)
        monkeypatch.setattr(billing, "apply_event", apply)
        monkeypatch.setattr(billing, "finish_event", finish)


@pytest.fixture
def client(monkeypatch):
    monkeypatch.setattr(settings, "polar_webhook_secret", SPEC_SECRET)
    app = FastAPI()
    app.include_router(billing.webhook_router, prefix="/api/polar")
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test")


async def post(client, body, msg_id="msg_1", sig=None, now=None):
    ts = str(int((now or datetime.now(timezone.utc)).timestamp()))
    sig = sig or webhook.sign(body, msg_id, ts, SPEC_SECRET)
    return await client.post("/api/polar/webhook", content=body, headers=headers(sig, msg_id, ts))


async def test_route_refuses_a_bad_signature_with_401(client, monkeypatch):
    events = Events()
    events.install(monkeypatch)
    r = await post(client, event_body(), sig="v1," + base64.b64encode(b"z" * 32).decode())
    assert r.status_code == 401 and not events.rows


async def test_route_without_a_secret_is_503(client, monkeypatch):
    monkeypatch.setattr(settings, "polar_webhook_secret", "")
    assert (await post(client, event_body())).status_code == 503


async def test_duplicate_webhook_id_is_applied_once(client, monkeypatch):
    events = Events()
    events.install(monkeypatch)
    assert (await post(client, event_body(), "msg_dup")).status_code == 200
    r = await post(client, event_body(), "msg_dup")
    assert r.status_code == 200 and r.json().get("duplicate") is True
    assert events.applied == ["msg_dup"]


async def test_storing_failure_is_500_and_nothing_applied(client, monkeypatch):
    events = Events()
    events.install(monkeypatch)
    monkeypatch.setattr(billing, "store_event", AsyncMock(side_effect=RuntimeError("db down")))
    assert (await post(client, event_body())).status_code == 500
    assert events.applied == []


async def test_unknown_customer_is_200_and_kept_as_an_error(client, monkeypatch):
    events = Events()
    events.install(monkeypatch)

    class Session:
        async def __aenter__(self): return SimpleNamespace(commit=AsyncMock(), rollback=AsyncMock())
        async def __aexit__(self, *a): return False
    monkeypatch.setattr(billing, "apply_event", _real_apply_event)
    monkeypatch.setattr(billing, "async_session", Session)
    monkeypatch.setattr(polar_apply, "handle", AsyncMock(side_effect=polar_apply.Unapplied("unknown_customer")))
    r = await post(client, event_body("order.paid"), "msg_unknown")
    assert r.status_code == 200
    assert events.rows["msg_unknown"] == {"type": "order.paid", "error": "unknown_customer", "processed": True}


async def test_a_retryable_failure_is_503_kept_unprocessed_then_retried(client, monkeypatch):
    events = Events()
    events.install(monkeypatch)

    class Session:
        async def __aenter__(self): return SimpleNamespace(commit=AsyncMock(), rollback=AsyncMock())
        async def __aexit__(self, *a): return False
    monkeypatch.setattr(billing, "apply_event", _real_apply_event)
    monkeypatch.setattr(billing, "async_session", Session)
    monkeypatch.setattr(polar_apply, "handle", AsyncMock(side_effect=PolarUnavailable("Polar answered 503")))
    assert (await post(client, event_body("subscription.updated"), "msg_crash")).status_code == 503
    assert events.rows["msg_crash"]["error"] == "PolarUnavailable" and events.rows["msg_crash"]["processed"] is False
    # Polar's retry claims it again and applies it.
    monkeypatch.setattr(polar_apply, "handle", AsyncMock(return_value="applied"))
    assert (await post(client, event_body("subscription.updated"), "msg_crash")).status_code == 200
    assert events.rows["msg_crash"] == {"type": "subscription.updated", "error": None, "processed": True}


async def test_a_duplicate_still_being_applied_is_503_so_polar_retries(client, monkeypatch):
    events = Events()
    events.install(monkeypatch)
    events.rows["msg_busy"] = {"type": "order.paid", "error": None, "processed": False}
    r = await post(client, event_body(), "msg_busy")
    assert r.status_code == 503 and events.applied == []


async def test_a_processed_duplicate_is_200(client, monkeypatch):
    events = Events()
    events.install(monkeypatch)
    events.rows["msg_done"] = {"type": "order.paid", "error": "unknown_customer", "processed": True}
    r = await post(client, event_body(), "msg_done")
    assert r.status_code == 200 and r.json().get("duplicate") is True and events.applied == []


async def test_a_lost_finish_is_503(client, monkeypatch):
    """The apply committed but recording it failed: Polar retries (the apply is idempotent)."""
    events = Events()
    events.install(monkeypatch)
    monkeypatch.setattr(billing, "finish_event", AsyncMock(side_effect=RuntimeError("db down")))
    assert (await post(client, event_body(), "msg_lost")).status_code == 503


# --- applying events --------------------------------------------------------------------------------------------

FIRM = uuid.uuid4()


def plans():
    return [
        Plan(key="pro", name="Pro", kind="personal", pages=2000, casper_tokens=600000, min_seats=1,
             polar_product_ids={"month": "prod_pro_m", "year": "prod_pro_y"}, sort=10),
        Plan(key="max", name="Max", kind="personal", pages=10000, casper_tokens=3000000, min_seats=1,
             polar_product_ids={"month": "prod_max_m", "year": "prod_max_y"}, sort=20),
        Plan(key="company", name="Company", kind="seats", pages=0, casper_tokens=0, min_seats=2,
             seat_levels={"pro": {"pages": 2000, "casper_tokens": 600000},
                          "max": {"pages": 10000, "casper_tokens": 3000000}},
             polar_product_ids={"pro": {"month": "prod_cp_m", "year": "prod_cp_y"},
                                "max": {"month": "prod_cm_m", "year": "prod_cm_y"}}, sort=30),
        Plan(key="pack", name="Page pack", kind="pack", pages=500, casper_tokens=0, min_seats=1,
             polar_product_ids={"once": "prod_pack"}, sort=40),
        Plan(key="custom", name="Custom", kind="custom", pages=0, casper_tokens=0, min_seats=1, sort=50),
    ]


def sub_row(**kw):
    base = dict(id=uuid.uuid4(), enterprise_id=FIRM, plan_key="trial", status="trial", seats={"pro": 1},
                polar_subscription_ids={}, cancel_at_period_end=False, custom_limits=None,
                pending_change=None, updated_from_event_at=None, created_at=NOW - timedelta(days=3))
    base.update(kw)
    return AASubscription(**base)


def polar_sub(sid="sub_1", product="prod_pro_m", status="active", modified=NOW, seats=None, created=NOW,
              start=NOW, **kw):
    out = {"id": sid, "status": status, "product_id": product, "customer_id": "cus_1",
           "customer": {"external_id": str(FIRM)}, "current_period_start": start.isoformat(),
           "current_period_end": (start + timedelta(days=31)).isoformat(), "cancel_at_period_end": False,
           "modified_at": modified.isoformat() if modified else None, "seats": seats, "ended_at": None,
           "created_at": created.isoformat()}
    out.update(kw)
    return out


def mock_client(state: dict) -> PolarClient:
    """A client whose GET /subscriptions/{id} answers `state[id]` (never the real Polar)."""
    def answer(request: httpx.Request) -> httpx.Response:
        assert request.method == "GET" and request.url.path.startswith("/v1/subscriptions/")
        return httpx.Response(200, json=state[request.url.path.rsplit("/", 1)[1]])
    return PolarClient("tok", "sandbox", transport=httpx.MockTransport(answer))


class FakeDb:
    """Just enough of a session for apply: users, the plan catalogue, one subscription row, the page pool."""

    def __init__(self, owner, row=None):
        self.owner, self.row, self.pool, self.entries, self.audits, self.added = owner, row, None, [], [], []
        self.refresh, self.flush = AsyncMock(), AsyncMock()
        self.usage = []  # (person, seat-funded pages) this cycle

    def add(self, obj):
        self.added.append(obj)
        if isinstance(obj, AASubscription):
            self.row = obj
        elif isinstance(obj, AAPagePool):
            self.pool = obj
        elif isinstance(obj, AAPagePoolEntry):
            self.entries.append(obj)
        else:
            self.audits.append(obj)

    async def execute(self, stmt):
        entity = stmt.column_descriptions[0]["entity"]
        name = stmt.column_descriptions[0]["name"]
        params = set(map(str, stmt.compile().params.values()))
        if entity is Plan:
            rows = plans()
        elif entity is User:
            rows = [self.owner] if self.owner and str(self.owner.id) in params else []
        elif entity is AASubscription:
            rows = [self.row] if self.row else []
        elif entity is AAPagePool:
            rows = [self.pool] if self.pool else []
        elif entity is AAPagePoolEntry and name == "id":
            rows = [e.id for e in self.entries if e.order_id in params]
        elif entity is AAPageUsage:
            rows = self.usage
        else:
            raise AssertionError(f"unexpected query {entity}")
        return SimpleNamespace(all=lambda: rows, scalars=lambda: SimpleNamespace(all=lambda: rows),
                               scalar_one_or_none=lambda: rows[0] if rows else None)


def owner():
    return User(id=FIRM, email="owner@example.test", role=UserRole.ENTERPRISE, is_active=True)


@pytest.fixture
def bound(monkeypatch):
    binds = []

    async def bind(db, user_id, firm_id=None):
        binds.append((user_id, firm_id))
    monkeypatch.setattr(polar_apply, "bind_session_user", bind)
    monkeypatch.setattr(memberships, "membership_or_none",
                        AsyncMock(side_effect=lambda db, f, u, lock=False: object() if f == u == FIRM else None))
    return binds


def sub_event(etype="subscription.updated", sid="sub_1"):
    return {"type": etype, "timestamp": NOW.isoformat(), "data": {"id": sid}}


async def test_a_renewal_is_unpaid_until_its_order(bound):
    db = FakeDb(owner(), sub_row())
    state = {"sub_1": polar_sub()}
    client = mock_client(state)
    await polar_apply.handle(db, sub_event(), client, NOW)
    assert db.row.polar_state["personal"]["unpaid_since"] is None  # paid at checkout
    later = NOW + timedelta(days=31)
    state["sub_1"] = polar_sub(start=later, modified=later)
    await polar_apply.handle(db, sub_event(), client, later)
    state["sub_1"] = polar_sub(start=later, modified=later + timedelta(minutes=1))
    await polar_apply.handle(db, sub_event(), client, later)  # another event in the same period keeps it
    entry = db.row.polar_state["personal"]
    assert entry["unpaid_since"] and polar_apply.renewing(entry, state["sub_1"], later + timedelta(minutes=5))
    assert not polar_apply.renewing(entry, state["sub_1"], later + timedelta(days=2))  # a lost event isn't forever
    paid = {"type": "order.paid", "data": {"id": "o1", "product_id": "prod_pro_m", "subscription_id": "sub_1",
                                           "billing_reason": "subscription_cycle",
                                           "customer": {"external_id": str(FIRM)}}}
    assert await polar_apply.handle(db, paid, client, later) == "applied"
    assert db.row.polar_state["personal"]["unpaid_since"] is None
    restart = later + timedelta(days=3)
    state["sub_1"] = polar_sub(product="prod_max_m", start=restart, modified=restart)
    await polar_apply.handle(db, sub_event(), client, restart)  # an upgrade is charged on the spot
    assert db.row.polar_state["personal"]["unpaid_since"] is None


async def test_the_state_applied_is_the_one_after_the_lock(bound):
    """A Company upgrade pays one seat, then the rest, under the owner lock: an event read in between waits, and
    must not show the firm one seat (the page would offer to buy another)."""
    db = FakeDb(owner(), sub_row())
    state = {"sub_1": polar_sub(product="prod_cm_m", seats=1)}

    async def locked(*a, **k):
        state["sub_1"] = polar_sub(product="prod_cm_m", seats=2)
    db.refresh = AsyncMock(side_effect=locked)
    assert await polar_apply.handle(db, sub_event(), mock_client(state), NOW) == "applied"
    assert db.row.seats == {"max": 2}


async def test_subscription_event_applies_the_refetched_state_bound_to_the_owner(bound):
    db = FakeDb(owner(), sub_row())
    state = {"sub_1": polar_sub(product="prod_max_y")}
    assert await polar_apply.handle(db, sub_event(), mock_client(state), NOW) == "applied"
    r = db.row
    assert (r.plan_key, r.status, r.interval, r.polar_subscription_ids) == ("max", "active", "year", {"personal": "sub_1"})
    assert r.current_period_start == NOW and r.cycle_anchor == NOW and r.polar_customer_id == "cus_1"
    assert bound == [(str(FIRM), str(FIRM))]
    db.refresh.assert_awaited()  # the owner row lock
    assert db.audits and db.audits[0].user_label.startswith("AutoAccounting (Polar")


async def test_older_event_after_newer_is_ignored(bound):
    db = FakeDb(owner(), sub_row())
    newer = {"sub_1": polar_sub(product="prod_max_m", modified=NOW)}
    assert await polar_apply.handle(db, sub_event(), mock_client(newer), NOW) == "applied"
    older = {"sub_1": polar_sub(product="prod_pro_m", modified=NOW - timedelta(minutes=5))}
    assert await polar_apply.handle(db, sub_event(), mock_client(older), NOW) == "stale"
    assert db.row.plan_key == "max" and db.row.updated_from_event_at == NOW


async def test_two_seat_levels_are_tracked_apart(bound):
    """A Company firm's max-seat event modified earlier than the pro one still applies (another subscription)."""
    db = FakeDb(owner(), sub_row())
    pro = {"sub_p": polar_sub("sub_p", "prod_cp_m", seats=3, modified=NOW)}
    await polar_apply.handle(db, sub_event(sid="sub_p"), mock_client(pro), NOW)
    mx = {"sub_m": polar_sub("sub_m", "prod_cm_m", seats=1, modified=NOW - timedelta(hours=1))}
    assert await polar_apply.handle(db, sub_event(sid="sub_m"), mock_client(mx), NOW) == "applied"
    assert db.row.plan_key == "company" and db.row.seats == {"pro": 3, "max": 1}
    gone = {"sub_m": polar_sub("sub_m", "prod_cm_m", status="canceled", modified=NOW + timedelta(hours=1))}
    assert await polar_apply.handle(db, sub_event("subscription.revoked", "sub_m"), mock_client(gone), NOW) == "applied"
    assert db.row.status == "active" and db.row.seats == {"pro": 3} and db.row.polar_subscription_ids == {"pro": "sub_p"}


@pytest.mark.parametrize("status,cancel,etype,ours", [
    ("trialing", False, "subscription.updated", "active"),
    ("active", False, "subscription.active", "active"),
    ("active", True, "subscription.canceled", "canceled"),
    ("past_due", False, "subscription.updated", "past_due"),
    ("unpaid", False, "subscription.updated", "lapsed"),
    ("canceled", True, "subscription.canceled", "canceled"),
    ("canceled", False, "subscription.revoked", "lapsed"),
    ("incomplete_expired", False, "subscription.updated", "lapsed"),
    ("incomplete", False, "subscription.created", None),
])
def test_status_mapping(status, cancel, etype, ours):
    assert polar_apply.map_status(etype, {"status": status, "cancel_at_period_end": cancel}) == ours


async def test_revoked_lapses_the_plan(bound):
    db = FakeDb(owner(), sub_row())
    await polar_apply.handle(db, sub_event(), mock_client({"sub_1": polar_sub()}), NOW)
    gone = {"sub_1": polar_sub(status="canceled", modified=NOW + timedelta(days=1))}
    await polar_apply.handle(db, sub_event("subscription.revoked"), mock_client(gone), NOW)
    assert db.row.status == "lapsed" and db.row.polar_subscription_ids == {}


async def test_custom_firm_paying_for_pro_gets_pro_at_once(bound):
    """A Polar payment ends Custom at once: no 30-day notice, the plan's own limits apply."""
    custom = {"seats": 4, "pages": 7000, "casper_tokens": 900000}
    db = FakeDb(owner(), sub_row(plan_key="custom", status="custom", custom_limits=custom, seats={}))
    await polar_apply.handle(db, sub_event(), mock_client({"sub_1": polar_sub()}), NOW)
    r = db.row
    assert (r.plan_key, r.status) == ("pro", "active") and r.pending_change is None
    sub, plan = sub_view(r), plan_view(plans()[0])
    assert compute.seat_limits(sub, plan, "pro", NOW) == (2000, 600000)
    assert compute.seat_capacity(sub, plan, NOW) == {"pro": 1}


async def test_admin_move_off_custom_then_payment_clears_the_notice(bound):
    """Moved off Custom by the admin (30-day notice), then the owner pays: the notice and its banner go."""
    custom = {"seats": 4, "pages": 7000, "casper_tokens": 900000}
    db = FakeDb(owner(), sub_row(plan_key="company", status="custom", custom_limits=custom, seats={"pro": 4},
                                 pending_change=compute.pending_change("company", NOW)))
    pro = {"sub_p": polar_sub("sub_p", "prod_cp_m", seats=4)}
    await polar_apply.handle(db, sub_event(sid="sub_p"), mock_client(pro), NOW)
    r = db.row
    assert (r.plan_key, r.status, r.pending_change, r.seats) == ("company", "active", None, {"pro": 4})
    assert compute.seat_limits(sub_view(r), plan_view(plans()[2]), "pro", NOW) == (2000, 600000)


async def test_a_scheduled_cancel_still_clears_the_notice(bound):
    custom = {"seats": 1, "pages": 7000, "casper_tokens": 900000}
    db = FakeDb(owner(), sub_row(plan_key="pro", status="custom", custom_limits=custom,
                                 pending_change=compute.pending_change("pro", NOW)))
    canceled = {"sub_1": polar_sub(cancel_at_period_end=True)}
    await polar_apply.handle(db, sub_event("subscription.canceled"), mock_client(canceled), NOW)
    assert db.row.status == "canceled" and db.row.pending_change is None


async def test_unknown_customer_or_product_is_unapplied(bound):
    db = FakeDb(owner(), sub_row())
    stranger = {"sub_1": polar_sub(customer={"external_id": str(uuid.uuid4())})}
    with pytest.raises(polar_apply.Unapplied, match="unknown_customer"):
        await polar_apply.handle(db, sub_event(), mock_client(stranger), NOW)
    junk = {"sub_1": polar_sub(customer={"external_id": "not-a-uuid"})}
    with pytest.raises(polar_apply.Unapplied, match="unknown_customer"):
        await polar_apply.handle(db, sub_event(), mock_client(junk), NOW)
    odd = {"sub_1": polar_sub(product="prod_other")}
    with pytest.raises(polar_apply.Unapplied, match="unknown_product"):
        await polar_apply.handle(db, sub_event(), mock_client(odd), NOW)
    assert bound == [] and db.row.plan_key == "trial"  # nothing bound or written for strangers


def order(order_id="ord_1", product="prod_pack", external=None):
    return {"type": "order.paid", "timestamp": NOW.isoformat(),
            "data": {"id": order_id, "product_id": product, "customer": {"external_id": external or str(FIRM)}}}


async def test_order_paid_twice_adds_500_pages_once(bound):
    db = FakeDb(owner())
    assert await polar_apply.handle(db, order(), None, NOW) == "applied"
    assert await polar_apply.handle(db, order(), None, NOW) == "duplicate_order"
    assert db.pool.pages == 500 and len(db.entries) == 1
    assert (db.entries[0].reason, db.entries[0].order_id) == ("pack", "ord_1")
    assert bound and all(b == (str(FIRM), str(FIRM)) for b in bound)
    assert await polar_apply.handle(db, order("ord_2"), None, NOW) == "applied"
    assert db.pool.pages == 1000


async def test_order_for_a_subscription_is_ignored(bound):
    db = FakeDb(owner())
    assert await polar_apply.handle(db, order(product="prod_pro_m"), None, NOW) == "ignored"
    assert db.pool is None


async def test_order_from_an_unknown_customer_is_unapplied(bound):
    db = FakeDb(owner())
    with pytest.raises(polar_apply.Unapplied, match="unknown_customer"):
        await polar_apply.handle(db, order(external=str(uuid.uuid4())), None, NOW)
    assert db.pool is None


def test_product_map_reads_every_shape():
    found = polar_apply.product_map(plans())
    assert found["prod_pro_y"] == polar_apply.Product("pro", "year", "personal")
    assert found["prod_cm_m"] == polar_apply.Product("company", "month", "max")
    assert found["prod_pack"] == polar_apply.Product("pack", None, "pack")
    assert len(found) == 9


# --- one row, several Polar subscriptions (fix round 1) ---------------------------------------------------------

def view(row):
    return sub_view(row)


async def test_cancelling_the_max_level_never_ends_an_active_pro_level(bound):
    db = FakeDb(owner(), sub_row())
    pro = {"sub_p": polar_sub("sub_p", "prod_cp_m", seats=3)}
    await polar_apply.handle(db, sub_event(sid="sub_p"), mock_client(pro), NOW)
    mid = NOW + timedelta(days=5)
    before = compute.cycle_window(view(db.row), mid)
    later = NOW + timedelta(days=10)
    mx = {"sub_m": polar_sub("sub_m", "prod_cm_m", seats=1, created=later, start=later, modified=later)}
    await polar_apply.handle(db, sub_event(sid="sub_m"), mock_client(mx), later)
    assert compute.cycle_window(view(db.row), mid) == before  # buying Max seats doesn't move the page cycle
    cancel = {"sub_m": polar_sub("sub_m", "prod_cm_m", seats=1, created=later, start=later,
                                 modified=later + timedelta(hours=1), cancel_at_period_end=True)}
    await polar_apply.handle(db, sub_event("subscription.canceled", "sub_m"), mock_client(cancel), later)
    r = db.row
    max_end = later + timedelta(days=31)
    assert r.status == "active" and r.cancel_at_period_end is False
    assert compute.plan_state(view(r), max_end + timedelta(days=1)) == "active"
    assert compute.cycle_window(view(r), mid) == before
    gone = {"sub_m": polar_sub("sub_m", "prod_cm_m", status="canceled", created=later, start=later,
                               modified=max_end)}
    await polar_apply.handle(db, sub_event("subscription.revoked", "sub_m"), mock_client(gone), max_end)
    assert (r.status, r.seats, r.polar_subscription_ids) == ("active", {"pro": 3}, {"pro": "sub_p"})
    assert compute.cycle_window(view(r), mid) == before


async def test_the_first_levels_end_keeps_the_page_cycle(bound):
    """Pro (Dec 19) + Max (Dec 29); Pro ends Jan 19: the cycle keeps stepping from Dec 19, no free refill."""
    db = FakeDb(owner(), sub_row())
    dec29, jan19 = NOW + timedelta(days=10), NOW + timedelta(days=31)
    await polar_apply.handle(db, sub_event(sid="sub_p"), mock_client({"sub_p": polar_sub("sub_p", "prod_cp_m")}), NOW)
    mx = {"sub_m": polar_sub("sub_m", "prod_cm_m", created=dec29, start=dec29, modified=dec29)}
    await polar_apply.handle(db, sub_event(sid="sub_m"), mock_client(mx), dec29)
    gone = {"sub_p": polar_sub("sub_p", "prod_cp_m", status="canceled", modified=jan19)}
    await polar_apply.handle(db, sub_event("subscription.revoked", "sub_p"), mock_client(gone), jan19)
    r = db.row
    assert r.seats == {"max": 1} and r.status == "active" and r.cycle_anchor == NOW
    assert compute.cycle_window(view(r), jan19 + timedelta(days=1)) == (jan19, NOW + timedelta(days=62))


async def test_a_renewed_first_level_ending_mid_cycle_keeps_that_cycle(bound):
    db = FakeDb(owner(), sub_row())
    dec29, jan19 = NOW + timedelta(days=10), NOW + timedelta(days=31)
    await polar_apply.handle(db, sub_event(sid="sub_p"), mock_client({"sub_p": polar_sub("sub_p", "prod_cp_m")}), NOW)
    mx = {"sub_m": polar_sub("sub_m", "prod_cm_m", created=dec29, start=dec29, modified=dec29)}
    await polar_apply.handle(db, sub_event(sid="sub_m"), mock_client(mx), dec29)
    renewed = {"sub_p": polar_sub("sub_p", "prod_cp_m", start=jan19, modified=jan19)}
    await polar_apply.handle(db, sub_event(sid="sub_p"), mock_client(renewed), jan19)
    jan20 = jan19 + timedelta(days=1)
    before = compute.cycle_window(view(db.row), jan20)
    assert before == (jan19, NOW + timedelta(days=62))
    jan25 = jan19 + timedelta(days=6)
    gone = {"sub_p": polar_sub("sub_p", "prod_cp_m", status="canceled", start=jan19, modified=jan25)}
    await polar_apply.handle(db, sub_event("subscription.revoked", "sub_p"), mock_client(gone), jan25)
    assert compute.cycle_window(view(db.row), jan25 + timedelta(days=1))[0] == before[0]


async def test_a_row_with_ids_but_no_state_still_follows_its_subscription(bound):
    db = FakeDb(owner(), sub_row(plan_key="pro", status="active", polar_subscription_ids={"personal": "sub_x"}))
    gone = {"sub_x": polar_sub("sub_x", "prod_pro_m", status="canceled", modified=NOW)}
    assert await polar_apply.handle(db, sub_event("subscription.revoked", "sub_x"), mock_client(gone), NOW) \
        == "applied"
    assert db.row.status == "lapsed" and db.row.polar_subscription_ids == {}


async def test_dropped_subscriptions_are_logged_by_id(bound, caplog):
    db = await company_firm()
    newer = {"sub_new": polar_sub("sub_new", "prod_max_m", created=NOW + timedelta(days=1),
                                  modified=NOW + timedelta(days=1))}
    with caplog.at_level("WARNING", logger="app.services.polar.apply"):
        await polar_apply.handle(db, sub_event(sid="sub_new"), mock_client(newer), NOW)
    assert f"polar.replaced firm={FIRM} dropped=sub_p by=sub_new" in caplog.text


async def test_a_level_moved_to_a_personal_product_logs_what_it_dropped(bound, caplog):
    db = await company_firm()
    mx = {"sub_m": polar_sub("sub_m", "prod_cm_m", created=NOW + timedelta(days=1), modified=NOW)}
    await polar_apply.handle(db, sub_event(sid="sub_m"), mock_client(mx), NOW)
    moved = {"sub_p": polar_sub("sub_p", "prod_pro_m", modified=NOW + timedelta(days=2))}
    with caplog.at_level("WARNING", logger="app.services.polar.apply"):
        await polar_apply.handle(db, sub_event(sid="sub_p"), mock_client(moved), NOW)
    assert f"polar.replaced firm={FIRM} dropped=sub_m by=sub_p" in caplog.text
    assert db.row.polar_subscription_ids == {"personal": "sub_p"} and db.row.plan_key == "pro"


async def test_all_levels_cancelled_run_to_the_latest_end(bound):
    db = FakeDb(owner(), sub_row())
    later = NOW + timedelta(days=10)
    for sid, product, created in (("sub_p", "prod_cp_m", NOW), ("sub_m", "prod_cm_m", later)):
        state = {sid: polar_sub(sid, product, created=created, start=created, modified=created,
                                cancel_at_period_end=True)}
        await polar_apply.handle(db, sub_event(sid=sid), mock_client(state), created)
    assert db.row.status == "canceled" and db.row.current_period_end == later + timedelta(days=31)


async def company_firm(bound_db=None):
    db = bound_db or FakeDb(owner(), sub_row())
    pro = {"sub_p": polar_sub("sub_p", "prod_cp_m", seats=3, created=NOW)}
    await polar_apply.handle(db, sub_event(sid="sub_p"), mock_client(pro), NOW)
    return db


def snapshot(row):
    return (row.plan_key, row.status, dict(row.seats), dict(row.polar_subscription_ids), row.current_period_end,
            row.cancel_at_period_end)


async def test_an_old_personal_plans_scheduled_cancel_leaves_company_alone(bound):
    db = await company_firm()
    before = snapshot(db.row)
    old = {"sub_old": polar_sub("sub_old", "prod_pro_m", created=NOW - timedelta(days=60),
                                modified=NOW + timedelta(hours=1), cancel_at_period_end=True)}
    assert await polar_apply.handle(db, sub_event("subscription.updated", "sub_old"), mock_client(old), NOW) \
        == "superseded"
    assert snapshot(db.row) == before
    ended = {"sub_old": polar_sub("sub_old", "prod_pro_m", status="canceled", created=NOW - timedelta(days=60),
                                  modified=NOW + timedelta(days=2))}
    assert await polar_apply.handle(db, sub_event("subscription.revoked", "sub_old"), mock_client(ended), NOW) \
        == "superseded"
    assert snapshot(db.row) == before
    renewal = {"sub_old": polar_sub("sub_old", "prod_pro_m", created=NOW - timedelta(days=60),
                                    modified=NOW + timedelta(days=3))}
    assert await polar_apply.handle(db, sub_event("subscription.updated", "sub_old"), mock_client(renewal), NOW) \
        == "superseded"
    assert snapshot(db.row) == before


async def test_a_newer_active_personal_plan_replaces_company(bound):
    db = await company_firm()
    newer = {"sub_new": polar_sub("sub_new", "prod_max_m", created=NOW + timedelta(days=1),
                                  modified=NOW + timedelta(days=1))}
    assert await polar_apply.handle(db, sub_event(sid="sub_new"), mock_client(newer), NOW) == "applied"
    assert (db.row.plan_key, db.row.polar_subscription_ids, db.row.seats) == ("max", {"personal": "sub_new"},
                                                                               {"pro": 1})


async def test_a_newer_scheduled_cancel_never_replaces(bound):
    db = await company_firm()
    before = snapshot(db.row)
    newer = {"sub_new": polar_sub("sub_new", "prod_max_m", created=NOW + timedelta(days=1),
                                  modified=NOW + timedelta(days=1), cancel_at_period_end=True)}
    assert await polar_apply.handle(db, sub_event(sid="sub_new"), mock_client(newer), NOW) == "superseded"
    assert snapshot(db.row) == before


async def test_parallel_personal_checkouts_settle_on_the_newest(bound):
    db = FakeDb(owner(), sub_row())
    a = {"sub_a": polar_sub("sub_a", "prod_pro_m", created=NOW, modified=NOW)}
    b = {"sub_b": polar_sub("sub_b", "prod_max_m", created=NOW + timedelta(minutes=1), modified=NOW)}
    await polar_apply.handle(db, sub_event(sid="sub_b"), mock_client(b), NOW)
    assert await polar_apply.handle(db, sub_event(sid="sub_a"), mock_client(a), NOW) == "superseded"
    assert db.row.polar_subscription_ids == {"personal": "sub_b"} and db.row.plan_key == "max"


async def test_a_late_revoke_of_an_ended_plan_leaves_custom_alone(bound):
    """The admin set Custom while the old Polar plan's last event was still to come: applying it later (Polar's
    retry or the admin replay) must not lapse the firm."""
    custom = {"seats": 2, "pages": 3000, "casper_tokens": 600000}
    ended = NOW - timedelta(days=40)
    old = {"sub_1": polar_sub(status="canceled", start=ended, modified=NOW + timedelta(hours=1),
                              ended_at=(ended + timedelta(days=31)).isoformat())}
    for state in ({}, {"pro": {"id": "sub_1", "status": "canceled", "plan_key": "pro", "interval": "month",
                               "seats": 1, "period_end": (ended + timedelta(days=31)).isoformat(),
                               "created_at": ended.isoformat(), "modified_at": ended.isoformat()}}):
        db = FakeDb(owner(), sub_row(plan_key="custom", status="custom", custom_limits=custom, seats={"pro": 2},
                                     polar_state=state))
        for kind in ("subscription.canceled", "subscription.revoked"):
            await polar_apply.handle(db, sub_event(kind), mock_client(old), NOW)
        assert (db.row.plan_key, db.row.status, db.row.custom_limits) == ("custom", "custom", custom)
        assert compute.lapse_reason(sub_view(db.row), NOW) is None



def test_whsec_secret_also_matches_polar_sdk_raw_bytes_key():
    """Polar's SDK keys with the secret's own bytes even when it starts with whsec_."""
    import base64 as b64
    import hashlib
    import hmac as hm
    secret = "whsec_" + b64.b64encode(b"k" * 24).decode()
    body, mid, ts = b'{"type": "x", "data": {}}', "msg_1", str(int(NOW.timestamp()))
    raw = b64.b64encode(hm.new(secret.encode(), f"{mid}.{ts}.".encode() + body, hashlib.sha256).digest()).decode()
    headers = {"webhook-id": mid, "webhook-timestamp": ts}
    for sig in (f"v1,{raw}", webhook.sign(body, mid, ts, secret)):
        assert webhook.verify(body, headers | {"webhook-signature": sig}, secret, NOW)["type"] == "x"
    with pytest.raises(ValueError):
        webhook.verify(body, headers | {"webhook-signature": f"v1,{raw}"}, secret + "x", NOW)



async def test_order_for_an_unknown_product_is_kept_as_an_error(bound):
    db = FakeDb(owner(), sub_row())
    with pytest.raises(polar_apply.Unapplied) as e:
        await polar_apply.handle(db, order(product="prod_nobody_knows"), None, NOW)
    assert e.value.code == "unknown_product"


async def test_the_row_keeps_polars_period_after_later_events(bound):
    """The first plan's `anchor` mark is stored, so later events (a cancel, its undo, a renewal) keep Polar's period."""
    db = FakeDb(owner(), sub_row())
    await polar_apply.handle(db, sub_event(), mock_client({"sub_1": polar_sub()}), NOW)
    assert db.row.polar_state["personal"]["anchor"] is True and db.row.current_period_start == NOW
    for minutes, cancel in ((1, True), (2, False)):
        state = {"sub_1": polar_sub(modified=NOW + timedelta(minutes=minutes), cancel_at_period_end=cancel)}
        await polar_apply.handle(db, sub_event(), mock_client(state), NOW)
        assert db.row.current_period_start == NOW
    moved = NOW + timedelta(days=33)  # Polar's next period, not simply a month after the first
    await polar_apply.handle(db, sub_event(), mock_client({"sub_1": polar_sub(start=moved, modified=moved)}), moved)
    assert db.row.current_period_start == moved
    assert compute.cycle_window(view(db.row), moved)[0] == moved


async def test_moving_the_same_subscription_to_company_keeps_the_period(bound):
    db = FakeDb(owner(), sub_row())
    await polar_apply.handle(db, sub_event(), mock_client({"sub_1": polar_sub()}), NOW)
    later = NOW + timedelta(days=3)
    moved = {"sub_1": polar_sub(product="prod_cp_m", seats=2, modified=later)}
    await polar_apply.handle(db, sub_event(), mock_client(moved), later)
    r = db.row
    assert (r.plan_key, r.seats, set(polar_apply.followed(r.polar_state))) == ("company", {"pro": 2}, {"pro"})
    assert r.current_period_start == NOW and r.polar_state["pro"]["anchor"] is True
