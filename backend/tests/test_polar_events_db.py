"""polar_events claims against the dev Postgres, inside a transaction that is rolled back (skipped without a DB)."""

from datetime import timedelta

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


async def test_claims(db):
    assert billing.RECLAIM_AFTER == timedelta(minutes=10)
    assert await billing.claim_event(db, "msg_test_new", "order.paid") is True
    assert await billing.claim_event(db, "msg_test_new", "order.paid") is False  # in progress: duplicate

    await _insert(db, "msg_test_stale", age_minutes=11)        # an apply that never finished
    assert await billing.claim_event(db, "msg_test_stale", "t") is True
    assert await billing.claim_event(db, "msg_test_stale", "t") is False  # claimed exactly once

    await _insert(db, "msg_test_recent", age_minutes=2)        # someone is applying it right now
    assert await billing.claim_event(db, "msg_test_recent", "t") is False

    await _insert(db, "msg_test_failed", age_minutes=1, error="PolarUnavailable")
    assert await billing.claim_event(db, "msg_test_failed", "t") is True
    assert await billing.claim_event(db, "msg_test_failed", "t") is False

    await _insert(db, "msg_test_done", age_minutes=60, processed=True)
    assert await billing.claim_event(db, "msg_test_done", "t") is False
    await _insert(db, "msg_test_done_err", age_minutes=60, processed=True, error="unknown_customer")
    assert await billing.claim_event(db, "msg_test_done_err", "t") is False
