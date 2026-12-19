from app.services.accounting import rls, schema
from app.services.plans import seed


def _plan(key):
    return next(p for p in seed.SEED_PLANS if p["key"] == key)


def test_seed_values():
    pro, mx, co, tr, pack = (_plan(k) for k in ("pro", "max", "company", "trial", "pack"))
    assert (pro["price_month_cents"], pro["price_year_cents"], pro["pages"], pro["casper_tokens"]) == (2500, 25000, 2000, 600000)
    assert (mx["price_month_cents"], mx["price_year_cents"], mx["pages"], mx["casper_tokens"]) == (10000, 100000, 10000, 3000000)
    assert pro["min_seats"] == 1 and pro["max_seats"] == 1
    assert co["seat_levels"]["pro"]["price_month_cents"] == 2200
    assert co["seat_levels"]["max"]["price_month_cents"] == 9000
    assert co["min_seats"] == 2
    assert tr["pages"] == 1000
    assert (pack["pages"], pack["price_month_cents"]) == (500, 500)


def test_seed_is_idempotent():
    stmts = seed.seed_statements()
    assert len(stmts) == len(seed.SEED_PLANS) - 1  # `custom` is inserted only by the one-shot backfill
    assert all("ON CONFLICT (key) DO NOTHING" in s for s in stmts)
    assert not any("'custom'" in s.split("VALUES")[1][:12] for s in stmts)


def test_backfill_is_one_shot_and_never_reads_subscriptions():
    stmts = schema.subscription_backfill_statements()
    assert len(stmts) == 1
    sql = stmts[0]
    assert sql.startswith("WITH seeded AS (INSERT INTO plans")
    assert "VALUES ('custom'" in sql and "ON CONFLICT (key) DO NOTHING RETURNING key)" in sql
    assert "EXISTS (SELECT 1 FROM seeded)" in sql
    assert "FROM aa_subscriptions" not in sql  # FORCE RLS would hide the rows at startup
    assert "INSERT INTO aa_subscriptions" in sql


def test_backfill_custom_for_existing_firms():
    sql = schema.subscription_backfill_statements()[0]
    assert "'status'" not in sql and "'custom', 'custom', now()" in sql
    assert "'pages', 2000" in sql and "'casper_tokens', 600000" in sql
    assert "(SELECT count(*) FROM memberships m2 WHERE m2.firm_id = u.id AND m2.removed_at IS NULL)" in sql
    assert "m.firm_id = m.user_id" in sql and "u.role <> 'admin'" in sql
    assert "m.removed_at IS NULL AND m.is_active" in sql


def test_startup_runs_seed_then_backfill_then_rls():
    import asyncio

    from app import startup_migrations

    ran: list[str] = []

    class Conn:
        async def execute(self, stmt):
            ran.append(str(stmt))

    asyncio.run(startup_migrations._ensure_accounting_rls(Conn()))
    seed_i = next(i for i, s in enumerate(ran) if s.startswith("INSERT INTO plans"))
    fill_i = next(i for i, s in enumerate(ran) if s.startswith("WITH seeded AS"))
    rls_i = next(i for i, s in enumerate(ran) if "ENABLE ROW LEVEL SECURITY" in s and "aa_subscriptions" in s)
    assert seed_i < fill_i < rls_i


def test_new_tables_have_rls():
    for t in ("aa_subscriptions", "aa_page_usage", "aa_page_pool", "aa_page_pool_entries"):
        assert t in rls._FIRM_TABLES
    for t in ("plans", "trial_claims", "polar_events"):
        assert t not in rls._FIRM_TABLES
    sql = "\n".join(rls.rls_statements())
    assert "CREATE POLICY aa_subscriptions_admin_read ON aa_subscriptions FOR SELECT" in sql
