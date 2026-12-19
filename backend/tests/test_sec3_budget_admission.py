"""Pending accepted pages count against the plan before reader work begins."""
import uuid
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from app.models.user import UserRole
from app.routers import accounting
from app.services.accounting import upload_ingest
from app.services.plans import allowance as billing
from tests.test_plans_allowance import FakeDB, sub_row


LIMIT = "You've used this month's pages. They refill on Feb 4, or buy a page pack."


async def test_assert_budget_is_402_with_the_plan_copy_under_the_owner_lock(monkeypatch):
    owner = SimpleNamespace(id=uuid.uuid4(), role=UserRole.ENTERPRISE)
    db = FakeDB(owner, sub_row(), uploads=[(owner.id, "drop", 2001)])

    async def enterprise(*args):
        return owner

    monkeypatch.setattr(accounting, 'get_enterprise_for_user', enterprise)
    with pytest.raises(HTTPException) as error:
        await accounting._assert_budget(db, SimpleNamespace(role=UserRole.EMPLOYEE))
    assert error.value.status_code == 402 and "used this month's pages" in error.value.detail
    assert db.events[0] == ("lock", "owner")


async def test_uploads_and_extract_runs_share_one_pending_set():
    owner = SimpleNamespace(id=uuid.uuid4(), role=UserRole.ENTERPRISE)
    await billing.assert_admission(FakeDB(owner, sub_row(), uploads=[(owner.id, "drop", 1500)]), owner)
    with pytest.raises(ValueError, match="used this month's pages"):  # an upload after an Extract run
        await billing.assert_admission(FakeDB(owner, sub_row(), uploads=[(owner.id, "drop", 1500)],
                                              extracts=[(owner.id, 501)]), owner)


def _refuse(monkeypatch):
    from unittest.mock import AsyncMock

    monkeypatch.setattr(billing, 'assert_admission', AsyncMock(side_effect=billing.PageRefused(LIMIT, "pages_used")))


async def test_create_upload_refuses_before_commit_or_detection(monkeypatch, tmp_path):
    from unittest.mock import AsyncMock, Mock

    owner = SimpleNamespace(id=uuid.uuid4(), role=UserRole.ENTERPRISE)
    rows = []

    class DB:
        commit = AsyncMock()
        rollback = AsyncMock()
        flush = AsyncMock()
        refresh = AsyncMock()

        def add(self, row):
            rows.append(row)

        async def get(self, model, ident):
            return next(row for row in rows if isinstance(row, model))

        async def execute(self, stmt):
            return SimpleNamespace(scalars=lambda: SimpleNamespace(all=lambda: []), all=lambda: [])

    stored = SimpleNamespace(filename='dummy.pdf', stored_path=str(tmp_path / 'dummy.pdf'),
                             file_type='pdf', size=100, sha256='a' * 64, page_count=8)
    monkeypatch.setattr(accounting.settings, 'environment', 'development')
    monkeypatch.setattr(accounting.accounting_upload_limiter, 'check_and_record', lambda *args: True)
    monkeypatch.setattr(upload_ingest, 'upload_dir', lambda *args: tmp_path)
    monkeypatch.setattr(upload_ingest, 'stream_upload', AsyncMock(return_value=stored))
    monkeypatch.setattr(accounting, '_upload_out', AsyncMock(return_value=object()))
    monkeypatch.setattr(accounting.pipeline, 'start_detection', Mock())
    monkeypatch.setattr(accounting.audit, 'record', Mock())
    monkeypatch.setattr(billing, 'upload_refusal', AsyncMock(return_value=None))  # the seat had room before the drop
    _refuse(monkeypatch)
    db = DB()
    with pytest.raises(HTTPException) as error:
        await accounting.create_upload([object()], company_id=None, shrunk=[], user=owner, db=db)
    assert error.value.status_code == 402 and error.value.detail == LIMIT
    db.commit.assert_not_awaited()
    db.rollback.assert_awaited_once()
    accounting.pipeline.start_detection.assert_not_called()


async def test_confirm_rechecks_pages_before_extraction(monkeypatch):
    from unittest.mock import AsyncMock, Mock
    from app.models.accounting import AACompany

    owner = SimpleNamespace(id=uuid.uuid4(), role=UserRole.ENTERPRISE)
    company_id, upload_id = uuid.uuid4(), uuid.uuid4()
    file = SimpleNamespace(id=uuid.uuid4(), page_count=8, status='detected', original_filename='dummy.pdf')
    upload = SimpleNamespace(status='awaiting_confirmation')

    class DB:
        commit = AsyncMock()
        rollback = AsyncMock()
        flush = AsyncMock()
        refresh = AsyncMock()

        async def get(self, model, ident):
            return upload

        async def execute(self, stmt):
            if getattr(stmt, 'is_update', False):
                return SimpleNamespace(rowcount=1)
            column = stmt.column_descriptions[0]
            if column['entity'] is AACompany:
                return SimpleNamespace(scalars=lambda: [company_id])
            return SimpleNamespace(scalars=lambda: SimpleNamespace(all=lambda: [file]))

    _refuse(monkeypatch)
    monkeypatch.setattr(accounting.pipeline, 'start_extraction', Mock())
    monkeypatch.setattr(accounting.audit, 'record', Mock())
    monkeypatch.setattr(accounting, '_upload_out', AsyncMock(return_value=object()))
    db = DB()
    body = accounting.ConfirmIn(assignments=[{'file_ids': [file.id], 'company_id': company_id}])
    with pytest.raises(HTTPException) as error:
        await accounting.confirm_upload(upload_id, body, user=owner, db=db)
    assert error.value.status_code == 402 and error.value.detail == LIMIT
    db.commit.assert_not_awaited()
    accounting.pipeline.start_extraction.assert_not_called()
