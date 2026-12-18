from app.services.accounting.schema import backfill_statements


def _backfill() -> str:
    return "\n".join(s for s in backfill_statements() if "memberships" in s)


def test_backfill_runs_only_on_an_empty_table():
    sql = _backfill()
    assert "INSERT INTO memberships" in sql
    assert "NOT EXISTS (SELECT 1 FROM memberships)" in sql


def test_backfill_maps_owners_admins_and_staff():
    sql = _backfill()
    assert "role IN ('admin', 'enterprise')" in sql  # own firm, role enterprise
    assert "role IN ('manager', 'employee')" in sql and "enterprise_id IS NOT NULL" in sql
    for column in ("access", "is_active", "suspended_with_firm"):
        assert column in sql


def test_backfill_reactivates_staff_accounts_only_with_the_one_time_insert():
    # Staff deactivation moves to the membership; the account itself turns back on (platform disables stay),
    # but only for the rows the first-run insert just copied, never on later restarts.
    stmts = [s for s in backfill_statements() if "UPDATE users SET is_active = true" in s]
    assert len(stmts) == 1
    sql = stmts[0]
    assert "INSERT INTO memberships" in sql and "RETURNING" in sql
    assert "NOT EXISTS (SELECT 1 FROM memberships)" in sql
    assert "platform_disabled_at IS NULL" in sql
