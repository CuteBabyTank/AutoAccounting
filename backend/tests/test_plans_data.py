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
    assert len(stmts) == len(seed.SEED_PLANS) >= 5
    assert all("ON CONFLICT (key) DO NOTHING" in s for s in stmts)


def test_backfill_custom_for_existing_firms():
    sql = "\n".join(schema.subscription_backfill_statements())
    assert "INSERT INTO aa_subscriptions" in sql
    assert "'custom'" in sql and "2000" in sql and "600000" in sql
    assert "m.firm_id = m.user_id" in sql
    assert "u.role <> 'admin'" in sql
    assert "m.removed_at IS NULL AND m.is_active" in sql
    assert "NOT EXISTS (SELECT 1 FROM aa_subscriptions s WHERE s.enterprise_id" in sql


def test_new_tables_have_rls():
    for t in ("aa_subscriptions", "aa_page_usage", "aa_page_pool", "aa_page_pool_entries"):
        assert t in rls._FIRM_TABLES
    for t in ("plans", "trial_claims", "polar_events"):
        assert t not in rls._FIRM_TABLES
    sql = "\n".join(rls.rls_statements())
    assert "CREATE POLICY aa_subscriptions_admin_read ON aa_subscriptions FOR SELECT" in sql
