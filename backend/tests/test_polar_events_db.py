"""polar_events claims against the dev Postgres, inside a transaction that is rolled back (skipped without a DB)."""

from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
from sqlalchemy.pool import NullPool

from app.database import DB_CONNECT_ARGS, DB_URL
from app.routers import billing


@pytest.fixture
async def db():
    engine = create_async_engine(DB_URL, poolclass=NullPool, connect_args=DB_CONNECT_ARGS)
    try:
        conn = await engine.connect()
    except Exception as e:  # noqa: BLE001 - no database here: nothing to check
        await engine.dispose()
        pytest.skip(f"database not reachable ({type(e).__name__})")
    trans = await conn.begin()
    session = AsyncSession(bind=conn)
    try:
        yield session
    finally:
        await session.close()
        await trans.rollback()
        await conn.close()
        await engine.dispose()


async def _insert(db, event_id, *, age_minutes, error=None, processed=False):
    await db.execute(text(
        "INSERT INTO polar_events (id, type, received_at, processed_at, error) VALUES "
        "(:id, 't', now() - make_interval(mins => :age), CASE WHEN :p THEN now() END, :err)"),
        {"id": event_id, "age": age_minutes, "p": processed, "err": error})


C, D, P = billing.CLAIMED, billing.DUPLICATE, billing.IN_PROGRESS


async def _claim(db, event_id, etype="t"):
    return (await billing.claim_event(db, event_id, etype, {"type": etype}))[0]


async def test_claims(db):
    assert billing.RECLAIM_AFTER == timedelta(minutes=10)
    status, token, attempts = await billing.claim_event(db, "msg_test_new", "order.paid", {"type": "order.paid"})
    assert status == C and token is not None and attempts == 1
    assert await _claim(db, "msg_test_new") == P  # unprocessed, recent: still being applied

    await _insert(db, "msg_test_stale", age_minutes=11)        # an apply that never finished
    assert await _claim(db, "msg_test_stale") == C
    assert await _claim(db, "msg_test_stale") == P  # claimed exactly once

    await _insert(db, "msg_test_recent", age_minutes=2)        # someone is applying it right now
    assert await _claim(db, "msg_test_recent") == P

    await _insert(db, "msg_test_failed", age_minutes=1, error="PolarUnavailable")
    assert await _claim(db, "msg_test_failed") == C
    assert await _claim(db, "msg_test_failed") == P

    await _insert(db, "msg_test_done", age_minutes=60, processed=True)
    assert await _claim(db, "msg_test_done") == D
    await _insert(db, "msg_test_done_err", age_minutes=60, processed=True, error="unknown_customer")
    assert await _claim(db, "msg_test_done_err") == D


async def test_a_slow_finish_never_overwrites_a_reclaim(db):
    """Instance A claims, stalls past RECLAIM_AFTER, B reclaims: A's late finish writes nothing, B's lands."""
    _, token_a, _ = await billing.claim_event(db, "msg_test_slow", "t", {})
    await db.execute(text("UPDATE polar_events SET received_at = now() - interval '11 minutes' WHERE id = :id"),
                     {"id": "msg_test_slow"})
    await db.execute(text("SELECT 1"))
    status, token_b, attempts = await billing.claim_event(db, "msg_test_slow", "t", {})
    assert status == C and token_b != token_a and attempts == 2  # every claim counts an attempt
    now = datetime.now(timezone.utc)
    assert await billing.mark_finished(db, "msg_test_slow", token_a, "KeyError", False, now) is False
    assert await billing.mark_finished(db, "msg_test_slow", token_b, None, True, now) is True
    row = (await db.execute(text("SELECT processed_at, error FROM polar_events WHERE id = 'msg_test_slow'"))).one()
    assert row.processed_at is not None and row.error is None


async def test_reset_for_replay_and_the_failed_list(db):
    await billing.claim_event(db, "msg_test_replay", "order.paid", {"type": "order.paid", "data": {"id": "o"}})
    _, token, _ = await billing.claim_event(db, "msg_test_replay2", "t", {"type": "t"})
    await billing.mark_finished(db, "msg_test_replay2", token, "polar_404", True, datetime.now(timezone.utc))
    failed = await billing.failed_events(db, 100)
    assert "msg_test_replay2" in [r["id"] for r in failed] and "msg_test_replay" not in [r["id"] for r in failed]
    row = next(r for r in failed if r["id"] == "msg_test_replay2")
    assert row["error"] == "polar_404" and row["type"] == "t" and row["attempts"] == 1
    got = await billing.reset_row(db, "msg_test_replay2")
    assert got is not None and got[1] == {"type": "t"} and got[2] == "polar_404"
    r = (await db.execute(text("SELECT processed_at, error, attempts, received_at FROM polar_events "
                               "WHERE id = 'msg_test_replay2'"))).one()
    assert r.processed_at is None and r.error is None and r.attempts == 0 and r.received_at == got[0]
    assert await billing.reset_row(db, "msg_test_missing") is None
