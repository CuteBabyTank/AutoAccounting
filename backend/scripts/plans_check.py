"""Plans and Polar isolation check; creates fixtures and removes them in finally. Never contacts Polar.

Run inside backend: python -m scripts.plans_check
Development + local database only. Two throwaway firms: A on a trial, B on Custom. The app runs in-process (ASGI), so
no server needs to be up. Polar is replaced by an in-memory transport that answers only
`GET /subscriptions/<id>` (any other call fails the check), and the webhook secret is a throwaway one set for the
run. Checks that A's plan / usage / pool are invisible to B, forged webhooks are refused and store nothing, a signed
`subscription.active` for A changes only A, `order.paid` twice adds the page pack once, and a delivery still being
applied elsewhere answers 503. Set ISOLATION_DB_ROLE to
a NOBYPASSRLS role to also check the aa_subscriptions / pool policies (the dev DB role is a superuser).
"""

import asyncio
import json
import os
import re
import sys
import time
import uuid
from datetime import date, datetime, timedelta, timezone

import httpx
from sqlalchemy import delete, func, select, text
from sqlalchemy.engine import make_url

from app.auth.jwt import create_access_token
from app.config import settings
from app.database import async_session
from app.dependencies import bind_session_user
from app.models.accounting import AAAssistantUsage, AAPagePool, AASubscription
from app.models.plans import Plan, PolarEvent, TrialClaim
from app.models.user import User, UserRole
from app.services import memberships
from app.services.plans import trials
from app.services.polar import apply as polar_apply
from app.services.polar import client as polar_client
from app.services.polar import webhook as polar_webhook

DB_HOSTS = {"db", "localhost", "127.0.0.1", "host.docker.internal"}
UA = {"User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 Chrome/126 Safari/537.36"}
SECRET = "plans-check-" + uuid.uuid4().hex  # throwaway; never the configured one


def refuse_unless_safe() -> None:
    if settings.environment != "development":
        sys.exit(f"Refusing to run: ENVIRONMENT is {settings.environment!r}, this check is for development only.")
    db_host = make_url(settings.database_url).host
    if db_host not in DB_HOSTS:
        sys.exit(f"Refusing to run: database host {db_host!r} is not one of {sorted(DB_HOSTS)}.")


def auth(user: uuid.UUID) -> dict:
    return {"Authorization": f"Bearer {create_access_token(str(user), ws=str(user))}", **UA}


async def make_user(email: str, org: str) -> uuid.UUID:
    async with async_session() as db:
        user = User(id=uuid.uuid4(), email=email, role=UserRole.UNVERIFIED, organization_name=org,
                    email_verified_at=datetime.now(timezone.utc))
        db.add(user)
        await db.flush()
        await memberships.create_own_space(db, user)
        await db.commit()
        return user.id


async def seed_trial(firm: uuid.UUID, email: str, now: datetime) -> None:
    async with async_session() as db:
        await bind_session_user(db, str(firm), str(firm))
        await trials.add_trial(db, firm, type("Actor", (), {"id": firm, "email": email})(), now, label="plans check")
        db.add(trials.claim(firm, email, "203.0.113.9", now))
        await db.commit()


async def seed_custom(firm: uuid.UUID, now: datetime) -> None:
    async with async_session() as db:
        await bind_session_user(db, str(firm), str(firm))
        db.add(AASubscription(
            id=uuid.uuid4(), enterprise_id=firm, plan_key="custom", status="custom", seats={}, polar_subscription_ids={},
            polar_state={}, custom_limits={"seats": 3, "pages": 2000, "casper_tokens": 600000},
            cancel_at_period_end=False, cycle_anchor=now, created_at=now, updated_at=now))
        await db.commit()


async def seed_casper(firm: uuid.UUID) -> None:
    async with async_session() as db:
        await bind_session_user(db, str(firm), str(firm))
        db.add(AAAssistantUsage(id=uuid.uuid4(), enterprise_id=firm, user_id=firm, day=date.today(), turns=1, calls=1,
                                prompt_tokens=60000, completion_tokens=0, cached_tokens=0))
        await db.commit()


async def subscription(firm: uuid.UUID) -> dict | None:
    async with async_session() as db:
        await bind_session_user(db, str(firm), str(firm))
        row = (await db.execute(select(AASubscription).where(AASubscription.enterprise_id == firm))).scalar_one_or_none()
        if row is None:
            return None
        return {"plan_key": row.plan_key, "status": row.status, "seats": dict(row.seats or {}),
                "state": dict(row.polar_state or {}), "updated_from_event_at": row.updated_from_event_at}


async def pool(firm: uuid.UUID) -> int:
    async with async_session() as db:
        await bind_session_user(db, str(firm), str(firm))
        row = (await db.execute(select(AAPagePool).where(AAPagePool.enterprise_id == firm))).scalar_one_or_none()
        return row.pages if row else 0


async def stored_events(prefix: str) -> int:
    async with async_session() as db:
        return int((await db.execute(select(func.count()).select_from(PolarEvent)
                                     .where(PolarEvent.id.like(prefix + "%")))).scalar_one())


async def rls_count(role: str, user: uuid.UUID, table: str, target: uuid.UUID) -> int:
    async with async_session() as db:
        await bind_session_user(db, str(user), str(user))
        await db.execute(text(f'SET LOCAL ROLE "{role}"'))
        n = (await db.execute(text(f"SELECT count(*) FROM {table} WHERE enterprise_id = :t"), {"t": target})).scalar_one()
        await db.rollback()
        return int(n)


def signed(event: dict, msg_id: str, secret: str = SECRET, stamp: int | None = None) -> tuple[bytes, dict]:
    body = json.dumps(event).encode()
    ts = str(int(time.time()) if stamp is None else stamp)
    return body, {"Content-Type": "application/json", "webhook-id": msg_id, "webhook-timestamp": ts,
                  "webhook-signature": polar_webhook.sign(body, msg_id, ts, secret), **UA}


async def main():
    refuse_unless_safe()
    from app.main import app  # after the guards: importing it builds the whole app

    marker = uuid.uuid4().hex[:10]
    made: list[uuid.UUID] = []
    passed = 0
    polar_calls: list[str] = []
    now = datetime.now(timezone.utc)
    sub_id = f"sub_chk_{marker}"
    prod_pro, prod_pack = f"prod_chk_pro_{marker}", f"prod_chk_pack_{marker}"
    saved = (settings.polar_webhook_secret, polar_client.get_client, polar_apply.product_map)

    def ok(name: str, cond: bool, detail=""):
        nonlocal passed
        assert cond, f"FAIL {name}: {detail}"
        passed += 1
        print(f"OK {name}", flush=True)

    # Polar is a function of this process only: one subscription, no network.
    state = {"modified": "2026-12-19T01:00:00Z"}

    def polar_handler(request: httpx.Request) -> httpx.Response:
        polar_calls.append(f"{request.method} {request.url.path}")
        if request.method == "GET" and request.url.path.endswith(f"/subscriptions/{sub_id}"):
            return httpx.Response(200, json={
                "id": sub_id, "status": "active", "product_id": prod_pro, "customer_id": f"cus_chk_{marker}",
                "customer": {"external_id": str(a)}, "seats": None, "cancel_at_period_end": False,
                "current_period_start": now.isoformat(), "current_period_end": (now + timedelta(days=30)).isoformat(),
                "created_at": now.isoformat(), "modified_at": state["modified"]})
        return httpx.Response(500, json={"detail": "unexpected call"})

    def fake_client() -> polar_client.PolarClient:
        return polar_client.PolarClient("chk-token", "sandbox", transport=httpx.MockTransport(polar_handler))

    def fake_map(plans):
        return {prod_pro: polar_apply.Product("pro", "month", "personal"),
                prod_pack: polar_apply.Product("pack", None, "pack")}

    try:
        a = await make_user(f"plans-chk-a-{marker}@example.com", f"Plans A {marker}")
        made.append(a)
        b = await make_user(f"plans-chk-b-{marker}@example.com", f"Plans B {marker}")
        made.append(b)
        async with async_session() as db:
            custom = (await db.execute(select(Plan).where(Plan.key == "custom"))).scalar_one_or_none()
        if custom is None:
            sys.exit("The plans table has no custom row: start the backend once so the plan seeds run.")
        await seed_trial(a, f"plans-chk-a-{marker}@example.com", now)
        await seed_custom(b, now)
        await seed_casper(a)

        settings.polar_webhook_secret = SECRET
        polar_client.get_client = fake_client
        polar_apply.product_map = fake_map

        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test", timeout=60) as c:
            # 1. The plan, usage and pool of one firm are not the other's.
            ra = (await c.get("/api/billing/status", headers=auth(a))).json()
            rb = (await c.get("/api/billing/status", headers=auth(b))).json()
            ok("A sees its trial", ra["plan_key"] == "trial" and ra["status"] == "trial", ra)
            ok("B sees its Custom plan, not A's trial", rb["plan_key"] == "custom" and rb["trial_ends_at"] is None, rb)
            ua = (await c.get("/api/billing/usage", headers=auth(a))).json()
            ub = (await c.get("/api/billing/usage", headers=auth(b))).json()
            ok("A's pages limit is the trial's, B's the Custom one",
               ua["me"]["pages"]["limit"] == 1000 and ub["me"]["pages"]["limit"] == 2000, (ua["me"], ub["me"]))
            ok("A's Casper use is invisible to B", ua["me"]["casper"]["used_pct"] > 0 and ub["me"]["casper"]["used_pct"] == 0,
               (ua["me"]["casper"], ub["me"]["casper"]))
            ok("a trial claim blocks the same address with a +tag", await _can_start(
                f"plans-chk-a-{marker}+x@example.com") == "trial_used")
            ok("a disposable address is refused", await _can_start(f"someone{marker}@mailinator.com") == "disposable")

            # 2. A forged webhook is refused and stores nothing.
            ev = {"type": "subscription.active", "timestamp": now.isoformat(), "data": {"id": sub_id}}
            body, h = signed(ev, f"msg_chk_{marker}_forged", secret="not-the-secret")
            r = await c.post("/api/polar/webhook", content=body, headers=h)
            ok("a webhook signed with another secret gets 401", r.status_code == 401, r.status_code)
            body, h = signed(ev, f"msg_chk_{marker}_nosig")
            del h["webhook-signature"]
            r = await c.post("/api/polar/webhook", content=body, headers=h)
            ok("a webhook with no signature gets 401", r.status_code == 401, r.status_code)
            body, h = signed(ev, f"msg_chk_{marker}_old", stamp=int(time.time()) - 3600)
            r = await c.post("/api/polar/webhook", content=body, headers=h)
            ok("a correctly signed but stale webhook gets 401", r.status_code == 401, r.status_code)
            ok("refused webhooks stored nothing", await stored_events(f"msg_chk_{marker}") == 0)
            ok("refusals never reached Polar", polar_calls == [], polar_calls)

            # 3. A signed subscription.active for A changes only A.
            before_b = await subscription(b)
            body, h = signed(ev, f"msg_chk_{marker}_sub")
            r = await c.post("/api/polar/webhook", content=body, headers=h)
            ok("a signed subscription.active is accepted", r.status_code == 200 and r.json().get("ok"), (r.status_code, r.text))
            sa, sb = await subscription(a), await subscription(b)
            ok("A is now on Pro, active", sa["plan_key"] == "pro" and sa["status"] == "active"
               and sa["state"].get("personal", {}).get("id") == sub_id, sa)
            ok("B's row is untouched", sb == before_b, (before_b, sb))
            rb2 = (await c.get("/api/billing/status", headers=auth(b))).json()
            ok("B still reads Custom through the API", rb2["plan_key"] == "custom" and rb2["state"] == rb["state"], rb2)
            ok("Polar was asked once, for A's subscription only", polar_calls == [f"GET /v1/subscriptions/{sub_id}"], polar_calls)
            r = await c.post("/api/polar/webhook", content=body, headers=h)
            ok("the same delivery again is a duplicate", r.status_code == 200 and r.json().get("duplicate") is True, r.text)
            ok("a duplicate delivery did not call Polar again", len(polar_calls) == 1, polar_calls)

            # 4. order.paid twice adds the pack once.
            order = {"type": "order.paid", "timestamp": now.isoformat(), "data": {
                "id": f"ord_chk_{marker}", "product_id": prod_pack, "customer": {"external_id": str(a)}}}
            for n in (1, 2):
                body, h = signed(order, f"msg_chk_{marker}_order{n}")
                r = await c.post("/api/polar/webhook", content=body, headers=h)
                ok(f"order.paid delivery {n} answers 200", r.status_code == 200, (r.status_code, r.text))
            ok("the pack's 500 pages were added once", await pool(a) == 500, await pool(a))
            ok("B's pool stays empty", await pool(b) == 0, await pool(b))
            ua2 = (await c.get("/api/billing/usage", headers=auth(a))).json()
            ub2 = (await c.get("/api/billing/usage", headers=auth(b))).json()
            ok("A's usage shows the pool, B's does not", ua2["pool"] == 500 and ub2["pool"] == 0, (ua2["pool"], ub2["pool"]))
            ok("an order for another firm's id never lands on B", (await subscription(b)) == before_b)
            ok("no call went anywhere but A's subscription", set(polar_calls) == {f"GET /v1/subscriptions/{sub_id}"}, polar_calls)

            # 5. A delivery another instance is still applying (stored, unprocessed, recent) answers 503: Polar retries.
            busy = f"msg_chk_{marker}_busy"
            async with async_session() as db:
                db.add(PolarEvent(id=busy, type="subscription.active"))
                await db.commit()
            calls = len(polar_calls)
            body, h = signed(ev, busy)
            r = await c.post("/api/polar/webhook", content=body, headers=h)
            ok("a delivery still being applied elsewhere gets 503", r.status_code == 503, (r.status_code, r.text))
            ok("an in-progress duplicate did not call Polar", len(polar_calls) == calls, polar_calls)

        role = os.environ.get("ISOLATION_DB_ROLE", "").strip()
        if role:
            if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", role):
                sys.exit("ISOLATION_DB_ROLE must be a plain role name.")
            ok("rls: A sees its own subscription", await rls_count(role, a, "aa_subscriptions", a) == 1)
            ok("rls: A sees no subscription of B", await rls_count(role, a, "aa_subscriptions", b) == 0)
            ok("rls: B sees no pool of A", await rls_count(role, b, "aa_page_pool", a) == 0)
        else:
            print("SKIP rls (ISOLATION_DB_ROLE not set)", flush=True)
        print(f"ALL {passed} CHECKS PASSED")
    finally:
        settings.polar_webhook_secret, polar_client.get_client, polar_apply.product_map = saved
        try:
            async with async_session() as db:
                await db.execute(delete(PolarEvent).where(PolarEvent.id.like(f"msg_chk_{marker}%")))
                for user_id in made:
                    await db.execute(delete(TrialClaim).where(TrialClaim.user_id == user_id))
                await db.commit()
        except Exception as exc:  # noqa: BLE001
            print(f"CLEANUP FAILED for events and claims: {exc!r}", file=sys.stderr, flush=True)
        # Users cascade to memberships, subscriptions, pools, usage and audit rows. One session each.
        for uid in made[::-1]:
            try:
                async with async_session() as db:
                    await db.execute(delete(User).where(User.id == uid))
                    await db.commit()
            except Exception as exc:  # noqa: BLE001
                print(f"CLEANUP FAILED for user {uid}: {exc!r}", file=sys.stderr, flush=True)


async def _can_start(email: str) -> str | None:
    async with async_session() as db:
        return await trials.can_start(email, "198.51.100.7", db, datetime.now(timezone.utc))


if __name__ == "__main__":
    asyncio.run(main())
