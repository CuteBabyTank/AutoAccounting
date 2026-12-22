import asyncio
import uuid
from pathlib import Path
from unittest import mock
from unittest.mock import AsyncMock
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from app.auth.security import RateLimiter
from app.models.user import UserRole
from app.routers import accounting_mail
from app.services import email_service, features

_ID = str(uuid.uuid4())
PATHS = [f"/api/accounting/companies/{_ID}/mail", "/api/accounting/mail/threads",
         f"/api/accounting/mail/threads/{_ID}", f"/api/accounting/mail/threads/{_ID}/status", f"/api/accounting/mail/threads/{_ID}/company",
         f"/api/accounting/mail/messages/{_ID}/add-files"]


@pytest.mark.parametrize("path", PATHS)
def test_mail_routes_in_feature_table(path):
    hits = [key for methods, rx, key in features.ROUTES if rx.match(path)]
    assert hits and hits[0] == "mail"


def test_send_503_when_email_off(monkeypatch):
    monkeypatch.setattr(email_service, "ready", lambda: False)
    user = SimpleNamespace(id=uuid.uuid4(), role=UserRole.ENTERPRISE)
    body = accounting_mail.MailSendIn(subject="s", body="b")
    with pytest.raises(HTTPException) as e:
        asyncio.run(accounting_mail.send_mail(uuid.uuid4(), body, user, object()))
    assert e.value.status_code == 503


def test_unread_rule():
    from datetime import datetime, timedelta, timezone
    now = datetime.now(timezone.utc)
    t = SimpleNamespace(last_direction="in", last_message_at=now)
    assert accounting_mail.is_unread(t, None)
    assert accounting_mail.is_unread(t, now - timedelta(minutes=1))
    assert not accounting_mail.is_unread(t, now)
    assert not accounting_mail.is_unread(SimpleNamespace(last_direction="out", last_message_at=now), None)


def test_limiter_counts_recipients_all_or_nothing():
    lim = RateLimiter(max_attempts=5, window_seconds=60)
    assert lim.check_and_record_n("k", 3)
    assert not lim.check_and_record_n("k", 3)   # doesn't fit: nothing consumed
    assert lim.remaining("k") == 2
    assert lim.check_and_record_n("k", 2)
    assert lim.remaining("k") == 0


# --- Held files and filing an unmatched conversation ------------------------------------------------------

FIRM = uuid.uuid4()
USER = SimpleNamespace(id=uuid.uuid4(), role=UserRole.ENTERPRISE, enterprise_id=None, access=None)


class FakeResult:
    def __init__(self, value):
        self.value = value

    def scalar_one_or_none(self):
        return self.value

    def all(self):
        return self.value

    def scalars(self):
        return SimpleNamespace(all=lambda: self.value)


class FakeDB:
    def __init__(self, *results):
        self.results = list(results)
        self.commits = 0
        self.rollbacks = 0

    async def execute(self, stmt):
        return FakeResult(self.results.pop(0))

    def add(self, row):
        pass

    async def commit(self):
        self.commits += 1

    async def rollback(self):
        self.rollbacks += 1


@pytest.fixture
def mail(monkeypatch, tmp_path):
    from app.config import settings
    from app.services.accounting import audit
    from app.services.accounting.mail import ingest
    monkeypatch.setattr(settings, "accounting_dir", str(tmp_path))
    monkeypatch.setattr(accounting_mail, "scope_for", lambda u: FIRM)
    monkeypatch.setattr(features, "require_area", AsyncMock())
    monkeypatch.setattr(ingest, "firm_mail_off", AsyncMock(return_value=False))
    monkeypatch.setattr(audit, "record", lambda *a, **k: None)
    monkeypatch.setattr(accounting_mail.pipeline, "start_extraction", lambda *a: None)
    owner = SimpleNamespace(id=FIRM, role=UserRole.ENTERPRISE)
    company = SimpleNamespace(id=uuid.uuid4(), archived_at=None)
    thread = SimpleNamespace(id=uuid.uuid4(), company_id=company.id, kind="message")
    msg_id = uuid.uuid4()
    folder = tmp_path / "mail" / str(FIRM) / str(thread.id) / str(msg_id)
    folder.mkdir(parents=True)
    (folder / "0_a.pdf").write_bytes(b"%PDF-1.4")
    held = {"name": "a.pdf", "type": "application/pdf", "state": "held", "path": str(folder.relative_to(tmp_path) / "0_a.pdf")}
    msg = SimpleNamespace(id=msg_id, direction="in", ingest_state="held", hold_reason="unmatched",
                          thread_id=thread.id, attachments=[held], upload_id=None)
    state = SimpleNamespace(root=tmp_path, owner=owner, company=company, thread=thread, msg=msg, ingest=AsyncMock())
    monkeypatch.setattr(ingest, "lock_message", AsyncMock(side_effect=lambda *a: state.msg))
    monkeypatch.setattr(ingest, "load_thread", AsyncMock(side_effect=lambda *a: state.thread))
    monkeypatch.setattr(ingest, "load_company", AsyncMock(side_effect=lambda *a: state.company))
    monkeypatch.setattr(ingest, "ingest_skipping_bad", state.ingest)
    monkeypatch.setattr(accounting_mail.allowance, "upload_refusal", AsyncMock(return_value=None))
    state.ingest.return_value = (uuid.uuid4(), 1, {})
    return state


def _add_files(mail):
    return asyncio.run(accounting_mail.add_files(mail.msg.id, USER, FakeDB(mail.owner)))


def test_add_files_requires_company(mail):
    mail.thread.company_id = None
    with pytest.raises(HTTPException) as e:
        _add_files(mail)
    assert e.value.status_code == 409 and e.value.detail == "File this conversation under a company first."
    mail.ingest.assert_not_awaited()


def test_add_files_only_when_held(mail):
    mail.msg.ingest_state = "read"
    with pytest.raises(HTTPException) as e:
        _add_files(mail)
    assert e.value.status_code == 409
    mail.ingest.assert_not_awaited()


def test_add_files_archived_company_is_409(mail):
    from datetime import datetime, timezone
    mail.company.archived_at = datetime.now(timezone.utc)
    with pytest.raises(HTTPException) as e:
        _add_files(mail)
    assert e.value.status_code == 409


def test_add_files_budget_refusal_is_409_with_message(mail):
    from app.services.accounting import upload_ingest
    mail.ingest.side_effect = upload_ingest.BudgetExceeded("Out of budget.")
    with pytest.raises(HTTPException) as e:
        _add_files(mail)
    assert e.value.status_code == 409 and e.value.detail == "Out of budget."
    assert mail.msg.ingest_state == "held"


def test_add_files_files_held_parts_and_lists_lost(mail):
    mail.msg.attachments.append({"name": "lost.pdf", "type": "application/pdf", "state": "held"})
    out = _add_files(mail)
    kwargs = mail.ingest.await_args.kwargs
    assert kwargs["uploaded_by"] == USER.id and kwargs["actor"] is USER and kwargs["datas"] == [b"%PDF-1.4"]
    assert kwargs["source"] == "email_held"  # the caller's own seat, not the owner's
    accounting_mail.allowance.upload_refusal.assert_awaited_with(mock.ANY, mail.owner, USER.id)
    assert out["lost"] == ["lost.pdf"] and out["added"] == 1
    assert mail.msg.ingest_state == "added" and mail.msg.attachments[0]["state"] == "added"
    assert mail.msg.attachments[1]["state"] == "held" and mail.msg.upload_id is not None


def test_add_files_refused_when_the_callers_seat_is_out_of_pages(mail, monkeypatch):
    monkeypatch.setattr(accounting_mail.allowance, "upload_refusal", AsyncMock(return_value="No pages left."))
    with pytest.raises(HTTPException) as e:
        _add_files(mail)
    assert e.value.status_code == 409 and e.value.detail == "No pages left."
    mail.ingest.assert_not_awaited()


def test_add_files_refused_when_mail_switched_off(mail, monkeypatch):
    from app.services.accounting.mail import ingest
    monkeypatch.setattr(ingest, "firm_mail_off", AsyncMock(return_value=True))
    with pytest.raises(HTTPException) as e:
        _add_files(mail)
    assert e.value.status_code == 503


def test_file_unmatched_thread_once(mail, monkeypatch):
    from app.services.accounting.mail import ingest
    thread = SimpleNamespace(id=uuid.uuid4(), company_id=None, kind="message")
    monkeypatch.setattr(ingest, "lock_thread", AsyncMock(return_value=thread))
    monkeypatch.setattr(accounting_mail, "_thread_or_404", AsyncMock(return_value=thread))
    monkeypatch.setattr(accounting_mail.assignment, "lock_firm", AsyncMock())
    mid = uuid.uuid4()
    own = str(Path("mail") / str(FIRM) / str(thread.id) / str(mid))
    held = [{"state": "held", "path": own + "/0_a.pdf"}, {"state": "held"}, {"state": "skipped"}]
    body = accounting_mail.FileThreadIn(company_id=mail.company.id)

    def call():
        return asyncio.run(accounting_mail.file_thread(thread.id, body, USER, FakeDB(mail.company, [(mid, held)])))

    assert call() == {"held_files": 1}
    assert thread.company_id == mail.company.id
    with pytest.raises(HTTPException) as e:
        call()
    assert e.value.status_code == 409 and e.value.detail == "This conversation is already filed under a company."


def test_file_thread_archived_or_foreign_company(mail, monkeypatch):
    from datetime import datetime, timezone
    from app.services.accounting.mail import ingest
    thread = SimpleNamespace(id=uuid.uuid4(), company_id=None, kind="message")
    monkeypatch.setattr(ingest, "lock_thread", AsyncMock(return_value=thread))
    monkeypatch.setattr(accounting_mail, "_thread_or_404", AsyncMock(return_value=thread))
    monkeypatch.setattr(accounting_mail.assignment, "lock_firm", AsyncMock())
    body = accounting_mail.FileThreadIn(company_id=uuid.uuid4())
    with pytest.raises(HTTPException) as e:
        asyncio.run(accounting_mail.file_thread(thread.id, body, USER, FakeDB(None)))
    assert e.value.status_code == 404
    mail.company.archived_at = datetime.now(timezone.utc)
    with pytest.raises(HTTPException) as e:
        asyncio.run(accounting_mail.file_thread(thread.id, body, USER, FakeDB(mail.company)))
    assert e.value.status_code == 409 and thread.company_id is None


def test_add_files_rate_limited_429(mail, monkeypatch):
    from app.services.accounting import upload_ingest
    monkeypatch.setattr(upload_ingest, "upload_limiter", RateLimiter(max_attempts=0, window_seconds=60))
    with pytest.raises(HTTPException) as e:
        _add_files(mail)
    assert e.value.status_code == 429 and e.value.headers == {"Retry-After": "60"}
    mail.ingest.assert_not_awaited()


def test_add_files_over_cap_400(mail, monkeypatch):
    from app.config import settings
    monkeypatch.setattr(settings, "max_batch_size", 0)
    with pytest.raises(HTTPException) as e:
        _add_files(mail)
    assert e.value.status_code == 400
    mail.ingest.assert_not_awaited()


def test_add_files_production_without_storage_503(mail, monkeypatch):
    from app.config import settings
    monkeypatch.setattr(settings, "environment", "production")
    monkeypatch.setattr(settings, "accounting_dir", "")
    with pytest.raises(HTTPException) as e:
        _add_files(mail)
    assert e.value.status_code == 503


def test_held_path_in_another_messages_folder_is_lost(mail):
    other = mail.root / "mail" / str(FIRM) / str(mail.thread.id) / str(uuid.uuid4())
    other.mkdir(parents=True)
    (other / "0_a.pdf").write_bytes(b"secret")
    mail.msg.attachments[0]["path"] = str(other.relative_to(mail.root) / "0_a.pdf")
    with pytest.raises(HTTPException) as e:  # nothing of its own left to file
        _add_files(mail)
    assert e.value.status_code == 409
    mail.ingest.assert_not_awaited()
    mail.msg.attachments.append({"name": "b.pdf", "state": "held", "path": "../../etc/passwd"})
    assert accounting_mail._held_with_path(mail.msg.attachments, other.parent / str(mail.msg.id)) == []


class _OneRow:
    def __init__(self, row):
        self.row = row

    async def execute(self, q):
        self.sql = str(q)
        return SimpleNamespace(scalar_one_or_none=lambda: self.row)


@pytest.mark.parametrize("role,billing,visible", [
    (UserRole.MANAGER, True, True), (UserRole.ENTERPRISE, True, True),
    (UserRole.EMPLOYEE, True, False), (UserRole.MANAGER, False, False),
])
def test_statement_threads_hidden_without_billing(monkeypatch, role, billing, visible):
    """Ruling R: a statement thread is "not found" (same answer as a missing id) for people outside billing."""
    monkeypatch.setattr(features, "effective_for", AsyncMock(return_value={"mail": True, "billing": billing}))
    user = SimpleNamespace(id=uuid.uuid4(), role=role, access=None)
    thread = SimpleNamespace(id=uuid.uuid4(), kind="statement", company_id=uuid.uuid4())
    run = lambda row: asyncio.run(accounting_mail._thread_or_404(_OneRow(row), user, uuid.uuid4(), uuid.uuid4()))  # noqa: E731
    if visible:
        assert run(thread) is thread
    else:
        with pytest.raises(HTTPException) as hidden:
            run(thread)
        with pytest.raises(HTTPException) as missing:
            run(None)
        assert (hidden.value.status_code, hidden.value.detail) == (missing.value.status_code, missing.value.detail)
    plain = SimpleNamespace(id=uuid.uuid4(), kind="message", company_id=None)
    assert run(plain) is plain


def test_maybe_sent_after_the_stale_window():
    from datetime import datetime, timezone
    from app.services.accounting.mail import outbox
    now = datetime.now(timezone.utc)
    base = dict(id=uuid.uuid4(), direction="out", from_addr="", to_addrs=[], cc_addrs=[], body_text="",
                quoted_text="", sender_ok=True, attachments=[], ingest_state="none", hold_reason="", upload_id=None)
    fresh = SimpleNamespace(**base, status="sending", created_at=now)
    stale = SimpleNamespace(**base, status="sending", created_at=now - outbox.SENDING_STALE)
    done = SimpleNamespace(**base, status="sent", created_at=now - outbox.SENDING_STALE)
    assert [accounting_mail.message_out(m)["maybe_sent"] for m in (fresh, stale, done)] == [False, True, False]
