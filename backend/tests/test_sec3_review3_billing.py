"""Upload plan pre-check before streaming, and audited failed-job cleanup."""

import uuid
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from app.models.accounting import AAAuditEvent, AASubscription
from app.models.user import User, UserRole
from app.routers import accounting
from app.services.accounting import pipeline, upload_ingest
from app.services.plans import allowance
from tests.test_sec3_failed_reservations import FailureDB
from tests.test_sec3_job_boundaries import session_factory


class NoSubscription:
    """The pre-check's only query: the firm's subscription, which this firm doesn't have (lapsed, fail closed)."""

    async def execute(self, stmt):
        assert stmt.column_descriptions[0]["entity"] is AASubscription
        return SimpleNamespace(scalar_one_or_none=lambda: None)


async def test_lapsed_plan_is_refused_before_any_file_is_streamed(monkeypatch):
    async def never(*args, **kwargs):
        raise AssertionError("the upload must not be streamed or compressed")

    monkeypatch.setattr(upload_ingest, "stream_upload", never)
    owner = User(id=uuid.uuid4(), role=UserRole.ENTERPRISE, budget=50.0)  # a peso balance no longer admits pages
    with pytest.raises(HTTPException) as error:
        await accounting.create_upload([SimpleNamespace(filename="a.pdf")], company_id=None, shrunk=[],
                                       user=owner, db=NoSubscription())
    assert error.value.status_code == 402 and error.value.detail == allowance.PLAN_ENDED_COPY


@pytest.mark.parametrize("bind_fails", [False, True])
async def test_failed_job_cleanup_is_audited_and_survives_a_failing_firm_binding(monkeypatch, tmp_path, bind_fails):
    db = FailureDB(str(tmp_path / "receipt.jpg"))
    db.file.status = "extracting"
    real_bind = pipeline._bind_job_firm

    async def job(*args):
        raise RuntimeError("reader crashed")

    async def broken_bind(session, firm_id):
        raise ValueError("Upload firm owner is missing or invalid")

    if bind_fails:
        monkeypatch.setattr(pipeline, "_bind_job_firm", broken_bind)
    try:
        with session_factory(monkeypatch, db):
            await pipeline._guarded(job, db.upload.id, str(db.actor.id), db.owner.id)
        assert db.upload.status == "failed" and db.file.status == "error" and db.file.error_message
        events = [e for e in db.events if isinstance(e, AAAuditEvent)]
        assert [e.action for e in events] == ["fail"]
        assert events[0].entity == "upload" and events[0].enterprise_id == db.owner.id
        assert events[0].after["status"] == "failed"
    finally:
        monkeypatch.setattr(pipeline, "_bind_job_firm", real_bind)
        db.close()
