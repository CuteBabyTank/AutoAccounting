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


def test_backfill_reactivates_staff_accounts_after_moving_their_flag():
    # Staff deactivation moves to the membership; the account itself turns back on (platform disables stay).
    sql = "\n".join(backfill_statements())
    assert "UPDATE users SET is_active = true" in sql and "platform_disabled_at IS NULL" in sql
