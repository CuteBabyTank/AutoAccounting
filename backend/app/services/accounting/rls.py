"""Row-level security for the aa_* tables (defence in depth behind the router's scoping).

Every row belongs to a firm (the enterprise owner's user id). The policy admits
rows of the space bound via ``app.current_firm_id`` (default: the user's own firm) when the user bound via
``app.current_user_id`` holds a live, active membership there (``memberships``, a platform table without RLS).
Unbound sessions, and people with no membership in the bound space, see nothing.

Applied from ``startup_migrations`` after ``create_all`` rather than alembic:
``start.sh`` runs alembic before the app creates these tables.
"""

_FIRM_EXPR = (
    "(SELECT m.firm_id FROM memberships m "
    "WHERE m.user_id = NULLIF(current_setting('app.current_user_id', true), '')::uuid "
    "AND m.firm_id = COALESCE(NULLIF(current_setting('app.current_firm_id', true), '')::uuid, "
    "NULLIF(current_setting('app.current_user_id', true), '')::uuid) "
    "AND m.removed_at IS NULL AND m.is_active)"
)

_FIRM_TABLES = ("aa_companies", "aa_uploads", "aa_files", "aa_documents", "aa_periods", "aa_outputs", "aa_assets",
                "aa_accounts", "aa_journal_entries", "aa_book_closes", "aa_employees", "aa_bank_statements",
                "aa_bank_lines", "aa_bank_rules", "aa_bank_reconciliations", "aa_contacts", "aa_work_items",
                "aa_tasks", "aa_firm_settings", "aa_notification_states", "aa_coa_templates",
                "aa_opening_items", "aa_recurring_entries", "aa_checklist_templates", "aa_import_batches",
                "aa_assistant_usage", "aa_assistant_actions", "aa_extract_formats", "aa_extract_drafts",
                "aa_extract_runs", "aa_extract_files", "aa_extract_records", "aa_mail_threads", "aa_mail_messages",
                "aa_mail_reads", "aa_billing_schedules", "aa_billing_statements", "aa_payment_methods",
                "aa_subscriptions", "aa_page_usage", "aa_page_pool", "aa_page_pool_entries")
_COMPANY_TABLES = ("aa_supplier_rules", "aa_atc_defaults")  # no enterprise_id: scoped through their company
_APPEND_ONLY_TABLES = ("aa_audit_events",)  # read and insert only: nobody rewrites history


def _company_scope(table: str) -> str:
    return f"EXISTS (SELECT 1 FROM aa_companies c WHERE c.id = {table}.company_id AND c.enterprise_id = {_FIRM_EXPR})"


def _policy(table: str, condition: str) -> list[str]:
    return [
        f"ALTER TABLE {table} ENABLE ROW LEVEL SECURITY",
        f"ALTER TABLE {table} FORCE ROW LEVEL SECURITY",
        f"DROP POLICY IF EXISTS {table}_firm ON {table}",
        f"CREATE POLICY {table}_firm ON {table} FOR ALL USING ({condition}) WITH CHECK ({condition})",
    ]


def _append_only_policy(table: str, condition: str) -> list[str]:
    """SELECT and INSERT policies only: under FORCE RLS, UPDATE and DELETE match no rows."""
    return [
        f"ALTER TABLE {table} ENABLE ROW LEVEL SECURITY",
        f"ALTER TABLE {table} FORCE ROW LEVEL SECURITY",
        f"DROP POLICY IF EXISTS {table}_firm ON {table}",
        f"DROP POLICY IF EXISTS {table}_insert ON {table}",
        f"CREATE POLICY {table}_firm ON {table} FOR SELECT USING ({condition})",
        f"CREATE POLICY {table}_insert ON {table} FOR INSERT WITH CHECK ({condition})",
    ]


def rls_statements() -> list[str]:
    statements: list[str] = []
    for table in _FIRM_TABLES:
        statements += _policy(table, f"enterprise_id = {_FIRM_EXPR}")
    for table in _COMPANY_TABLES:
        statements += _policy(table, _company_scope(table))
    for table in _APPEND_ONLY_TABLES:
        statements += _append_only_policy(table, f"enterprise_id = {_FIRM_EXPR}")
    # Platform reporting needs cross-firm reads, never cross-firm writes.
    statements += [
        "DROP POLICY IF EXISTS aa_assistant_usage_admin_read ON aa_assistant_usage",
        "CREATE POLICY aa_assistant_usage_admin_read ON aa_assistant_usage FOR SELECT USING ("
        "EXISTS (SELECT 1 FROM users u WHERE u.role = 'admin' AND u.id = "
        "NULLIF(current_setting('app.current_user_id', true), '')::uuid))",
        "DROP POLICY IF EXISTS aa_extract_formats_admin_read ON aa_extract_formats",
        "CREATE POLICY aa_extract_formats_admin_read ON aa_extract_formats FOR SELECT USING ("
        "EXISTS (SELECT 1 FROM users u WHERE u.role = 'admin' AND u.id = "
        "NULLIF(current_setting('app.current_user_id', true), '')::uuid))",
        "DROP POLICY IF EXISTS aa_subscriptions_admin_read ON aa_subscriptions",
        "CREATE POLICY aa_subscriptions_admin_read ON aa_subscriptions FOR SELECT USING ("
        "EXISTS (SELECT 1 FROM users u WHERE u.role = 'admin' AND u.id = "
        "NULLIF(current_setting('app.current_user_id', true), '')::uuid))",
        # The platform admin's Plans page reads every firm's page usage and pool balance (reads only).
        "DROP POLICY IF EXISTS aa_page_usage_admin_read ON aa_page_usage",
        "CREATE POLICY aa_page_usage_admin_read ON aa_page_usage FOR SELECT USING ("
        "EXISTS (SELECT 1 FROM users u WHERE u.role = 'admin' AND u.id = "
        "NULLIF(current_setting('app.current_user_id', true), '')::uuid))",
        "DROP POLICY IF EXISTS aa_page_pool_admin_read ON aa_page_pool",
        "CREATE POLICY aa_page_pool_admin_read ON aa_page_pool FOR SELECT USING ("
        "EXISTS (SELECT 1 FROM users u WHERE u.role = 'admin' AND u.id = "
        "NULLIF(current_setting('app.current_user_id', true), '')::uuid))",
        # Superseded by the aa_mail_handles directory table.
        "DROP FUNCTION IF EXISTS aa_firm_by_mail_handle(text)",
    ]
    return statements
