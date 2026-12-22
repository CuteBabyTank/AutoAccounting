"""Bound employee preview echoes and re-admit retried pages before extraction."""

import io
import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from fastapi import HTTPException, UploadFile

from app.models.accounting import AACompany, AAFile
from app.models.user import User, UserRole
from app.routers import accounting, accounting_employees
from app.services.plans import allowance as billing


@pytest.mark.parametrize("row_count", [2, 7])
async def test_employee_preview_bounds_cells_and_rows(monkeypatch, row_count):
    company_id = uuid.uuid4()
    owner = SimpleNamespace(id=uuid.uuid4(), role=UserRole.ENTERPRISE)
    company = SimpleNamespace(payroll_mapping={})
    monkeypatch.setattr(accounting_employees, "company_or_404", AsyncMock(return_value=company))
    cells = ["A" * 2000, "B" * 201, "C" * 200, "Short", ""]
    data = "Last name,First name,Middle name,Address,TIN\n" + (",".join(cells) + "\n") * row_count
    file = UploadFile(filename="employees.csv", file=io.BytesIO(data.encode()))

    preview = await accounting_employees.preview_import(company_id, 2026, file, user=owner, db=object())

    assert preview.rows == row_count
    assert len(preview.sample) == min(row_count, 5)
    for row in preview.sample:
        assert row == ["A" * 199 + "…", "B" * 199 + "…", "C" * 200, "Short", ""]
    assert preview.headers == ["Last name", "First name", "Middle name", "Address", "TIN"]


@pytest.mark.parametrize(
    "limit,pending_pages,refused",
    [(10, [3], True), (10, [2], False)],
    ids=["pending-and-retried-pages-exceed-the-seat", "exactly-the-seat"],
)
async def test_retry_admits_flushed_pages_under_firm_lock(monkeypatch, limit, pending_pages, refused):
    owner = SimpleNamespace(id=uuid.uuid4(), role=UserRole.ENTERPRISE, budget=0.0)
    upload_id = uuid.uuid4()
    file = SimpleNamespace(id=uuid.uuid4(), company_id=uuid.uuid4(), page_count=8,
                           status="error", error_message="Reader unavailable", original_filename="dummy.pdf",
                           retries=0)
    events = []

    class DB:
        locked = False
        stored_status = "error"

        async def execute(self, stmt):
            if getattr(stmt, "is_update", False):
                assert self.locked
                return SimpleNamespace(rowcount=1)
            column = stmt.column_descriptions[0]
            if column["entity"] is User:
                assert stmt._for_update_arg is not None
                assert owner.id in stmt.compile().params.values()
                self.locked = True
                events.append("lock")
                return None
            assert self.locked
            if column["entity"] is AACompany:
                return SimpleNamespace(first=lambda: None)
            assert column["entity"] is AAFile
            return SimpleNamespace(scalars=lambda: SimpleNamespace(all=lambda: [file]))

        async def flush(self):
            assert self.locked
            self.stored_status = file.status
            events.append("flush")

        async def commit(self):
            assert self.stored_status == "uploaded"
            events.append("commit")

    db = DB()

    async def admission(session, firm_owner):
        # The real check reads the flushed rows: the retried file is pending only once its status is stored.
        assert session is db and firm_owner is owner and db.locked
        events.append("admission")
        pages = pending_pages + ([file.page_count] if db.stored_status == "uploaded" else [])
        if sum(pages) > limit:
            raise billing.PageRefused("You've used this month's pages.", "pages_used")

    async def enterprise(*args):
        return owner

    monkeypatch.setattr(accounting, "get_enterprise_for_user", enterprise)
    monkeypatch.setattr(billing, "assert_admission", admission)
    monkeypatch.setattr(accounting.audit, "record", lambda *args, **kwargs: events.append("audit"))
    extraction = Mock(side_effect=lambda *args: events.append("extract"))
    monkeypatch.setattr(accounting.pipeline, "start_extraction", extraction)
    result = object()
    monkeypatch.setattr(accounting, "_upload_out", AsyncMock(return_value=result))

    if refused:
        with pytest.raises(HTTPException) as error:
            await accounting.retry_upload(upload_id, user=owner, db=db)
        assert error.value.status_code == 402
        assert "used this month's pages" in error.value.detail
        assert events == ["lock", "flush", "admission"]
        extraction.assert_not_called()
    else:
        assert await accounting.retry_upload(upload_id, user=owner, db=db) is result
        assert events == ["lock", "flush", "admission", "audit", "commit", "extract"]
        extraction.assert_called_once_with(upload_id, str(owner.id), owner.id)
        assert file.status == "uploaded" and file.error_message is None
    assert owner.budget == 0.0  # the peso balance is never read or debited


async def test_retry_stops_after_the_per_file_cap(monkeypatch):
    owner = SimpleNamespace(id=uuid.uuid4(), role=UserRole.ENTERPRISE)
    gate = Mock()
    monkeypatch.setattr(accounting.upload_ingest, "upload_gate", gate)
    monkeypatch.setattr(accounting, "lock_firm", AsyncMock())
    monkeypatch.setattr(accounting, "_scope", lambda u: owner.id)
    file = SimpleNamespace(id=uuid.uuid4(), company_id=uuid.uuid4(), status="error",
                           retries=accounting.MAX_FILE_RETRIES)

    class DB:
        async def execute(self, stmt):
            return SimpleNamespace(scalars=lambda: SimpleNamespace(all=lambda: [file]))

    with pytest.raises(HTTPException) as e:
        await accounting.retry_upload(uuid.uuid4(), user=owner, db=DB())
    assert e.value.status_code == 409 and "already retried 5 times" in e.value.detail
    gate.assert_called_once_with(owner, 1)  # rate-limited like an upload
