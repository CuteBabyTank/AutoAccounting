"""Idempotent startup schema setup.

Policy: additive changes live here (``services/accounting/schema.py`` for aa_*
columns); destructive changes belong in alembic/. Everything must be safe to run
repeatedly.
"""

from sqlalchemy import text


async def _ensure_accounting_rls(conn) -> None:
    """Additive aa_* columns, then row-level security (idempotent; tables exist after create_all)."""
    from app.services.accounting.rls import rls_statements
    from app.services.accounting.schema import backfill_statements, column_statements, subscription_backfill_statements
    from app.services.plans.seed import seed_statements
    for statement in (column_statements() + backfill_statements() + seed_statements()
                      + subscription_backfill_statements() + rls_statements()):
        await conn.execute(text(statement))


async def run_all(engine) -> None:
    """create_all → aa_* columns + RLS, each in its own transaction."""
    from app.database import Base
    from app import models  # noqa: F401  registers every table on Base.metadata
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    async with engine.begin() as conn:
        await _ensure_accounting_rls(conn)
    await repair_unmembered(engine)


async def repair_unmembered(engine) -> None:
    """Log (ids and counts only) anyone with a role but no live membership, then give a membership to those with
    no membership row at all. Never re-adds a person whose memberships were all removed. Also log (never change)
    live memberships the `users` mirror contradicts: a removal or demotion the old revision made during the rollout."""
    import logging

    from app.services.accounting.schema import mirror_mismatch_query, repair_unmembered_statement, unmembered_query
    log = logging.getLogger("auth.audit")
    async with engine.begin() as conn:
        rows = (await conn.execute(text(unmembered_query()))).all()
        if rows:
            log.warning("spaces.unmembered count=%s ids=%s", rows[0][0], [str(r[1]) for r in rows])
            await conn.execute(text(repair_unmembered_statement()))
        rows = (await conn.execute(text(mirror_mismatch_query()))).all()
        if rows:
            log.error("spaces.mirror_mismatch count=%s ids=%s", rows[0][0], [str(r[1]) for r in rows])
