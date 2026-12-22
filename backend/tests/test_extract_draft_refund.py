"""A sample that fails after its paid read is refunded and cleaned up, even though the rollback expires the user row."""

import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.models.user import UserRole
from app.routers import accounting_extract as route


class ExpiringUser:
    """Like a loaded ORM row: once the session rolls back, reading `id` would need a sync reload and raises."""

    role = UserRole.ENTERPRISE

    def __init__(self):
        self._id = uuid.uuid4()
        self.expired = False

    @property
    def id(self):
        if self.expired:
            raise RuntimeError("MissingGreenlet: expired attribute read")
        return self._id


async def test_failure_after_the_read_refunds_and_removes_the_sample(monkeypatch):
    user = ExpiringUser()
    uid = user.id

    async def rollback():
        user.expired = True

    db = SimpleNamespace(commit=AsyncMock(), rollback=rollback)
    refund, remove = AsyncMock(), AsyncMock()
    monkeypatch.setattr(route, "_require_manager", lambda u: None)
    monkeypatch.setattr(route, "scope_for", lambda u: uid)
    monkeypatch.setattr(route, "_precheck_budget", AsyncMock())
    monkeypatch.setattr(route, "stream_upload", AsyncMock(
        return_value=SimpleNamespace(page_count=3, stored_path="s.pdf", file_type="pdf")))
    monkeypatch.setattr(route, "_admit_sample", AsyncMock(return_value=1))
    monkeypatch.setattr(route, "_refund_sample", refund)
    monkeypatch.setattr(route, "_lock_firm_first", AsyncMock(side_effect=ValueError("db failed")))
    monkeypatch.setattr(route.builder, "purge_drafts", AsyncMock())
    monkeypatch.setattr(route.builder, "propose", AsyncMock(return_value={}))
    monkeypatch.setattr(route.builder, "remove_sample", remove)
    monkeypatch.setattr(route.formats, "fresh_proposal", lambda p: p)

    with pytest.raises(ValueError, match="db failed"):  # the original error, not one from the cleanup
        await route.create_draft(SimpleNamespace(), None, user, db)

    refund.assert_awaited_once_with(db, uid, uid, 3, 1)
    remove.assert_awaited_once()
