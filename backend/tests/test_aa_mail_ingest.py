"""Inbound client email: the secret-checked route, holding files from unknown senders, reading verified replies."""

import uuid
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from email.message import EmailMessage
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from fastapi import HTTPException

from app.auth.security import RateLimiter
from app.body_limit import BodySizeLimitMiddleware
from app.config import settings
from app.models.accounting import AAMailMessage, AAMailThread
from app.models.user import UserRole
from app.routers import inbound
from app.services.accounting import pipeline, upload_ingest
from app.services.accounting.mail import ingest as mail_ingest
from app.services.accounting.mail.parse import ParsedPart
from app.services.accounting.storage import UploadRejected
from app.services.plans import allowance

SECRET = "s" * 40
MIB = 1024 * 1024
PDF = b"%PDF-1.4\n" + b"0" * 30_000
FIRM = uuid.uuid4()
COMPANY = uuid.uuid4()
THREAD = uuid.uuid4()
STAFF = uuid.uuid4()


def raw_mail(*, sender="client@acme.ph", dmarc="pass", attach=(), message_id="<x1@acme.ph>") -> bytes:
    m = EmailMessage()
    m["Authentication-Results"] = f"mx.cloudflare.net; dmarc={dmarc} header.from=acme.ph"
    m["From"] = f"Client <{sender}>"
    m["To"] = "mabuhay+abcdefghij@autoaccounting.ph"
    m["Subject"] = "Re: Missing documents"
    m["Message-ID"] = message_id
    m.set_content("Here are the receipts.")
    for name, ctype, data in attach:
        maintype, subtype = ctype.split("/")
        m.add_attachment(data, maintype=maintype, subtype=subtype, filename=name)
    return m.as_bytes()


def request(raw: bytes = b"", auth: str | None = f"Inbound {SECRET}", to="mabuhay+abcdefghij@autoaccounting.ph"):
    headers = {"x-aa-envelope-to": to}
    if auth is not None:
        headers["authorization"] = auth
    return SimpleNamespace(headers=headers, body=AsyncMock(return_value=raw))


class FakeDB:
    def __init__(self):
        self.added: list = []
        self.commits = 0
        self.rollbacks = 0

    def add(self, row):
        self.added.append(row)

    async def flush(self):
        pass

    async def commit(self):
        self.commits += 1

    async def rollback(self):
        self.rollbacks += 1

    async def execute(self, stmt):
        raise AssertionError("no direct query expected")

    def messages(self) -> list[AAMailMessage]:
        return [r for r in self.added if isinstance(r, AAMailMessage)]


@pytest.fixture
def world(monkeypatch, tmp_path):
    """One firm with one company and an open thread; every lookup is a fake (no DB)."""
    db = FakeDB()
    company = SimpleNamespace(id=COMPANY, email="client@acme.ph", archived_at=None)
    thread = SimpleNamespace(id=THREAD, company_id=COMPANY, status="open", created_by=STAFF,
                             last_message_at=datetime(2026, 1, 1, tzinfo=timezone.utc), last_direction="out")
    owner = SimpleNamespace(id=FIRM, role=UserRole.ENTERPRISE, is_active=True, platform_disabled_at=None,
                            suspended_with_firm=False)
    state = SimpleNamespace(db=db, company=company, thread=thread, existing=None, trusted=set(),
                            refusal=None, member=True, ingest=AsyncMock(return_value=(uuid.uuid4(), 1)), owner=owner,
                            switches={"mail": True})

    @asynccontextmanager
    async def session():
        yield db

    async def lock_message(_db, firm, message_id):
        return next((m for m in db.messages() if m.id == message_id), None)

    monkeypatch.setattr(settings, "inbound_secret", SECRET)
    monkeypatch.setattr(settings, "accounting_dir", str(tmp_path))
    monkeypatch.setattr(mail_ingest, "async_session", session)
    monkeypatch.setattr(mail_ingest, "firm_for_handle", AsyncMock(side_effect=lambda _db, h: FIRM if h == "mabuhay" else None))
    monkeypatch.setattr(pipeline, "_bind_job_firm", AsyncMock(return_value=owner))
    monkeypatch.setattr(pipeline, "start_extraction", Mock())
    monkeypatch.setattr(mail_ingest, "lookups", AsyncMock(
        side_effect=lambda _db, firm, code, parsed: ((THREAD, FIRM, COMPANY) if code == "abcdefghij" else None, {}, [])))
    monkeypatch.setattr(mail_ingest, "existing_message", AsyncMock(side_effect=lambda *a: state.existing))
    monkeypatch.setattr(mail_ingest, "lock_thread", AsyncMock(side_effect=lambda *a: state.thread))
    monkeypatch.setattr(mail_ingest, "load_thread", AsyncMock(side_effect=lambda *a: state.thread))
    monkeypatch.setattr(mail_ingest, "load_company", AsyncMock(
        side_effect=lambda _db, firm, cid: state.company if cid == COMPANY else None))
    monkeypatch.setattr(mail_ingest, "is_firm_member", AsyncMock(side_effect=lambda *a: state.member))
    monkeypatch.setattr(mail_ingest, "thread_senders", AsyncMock(side_effect=lambda *a: state.trusted))
    monkeypatch.setattr(mail_ingest, "lock_message", lock_message)
    monkeypatch.setattr(mail_ingest.allowance, "refusal", AsyncMock(side_effect=lambda *a: state.refusal))
    monkeypatch.setattr(upload_ingest, "ingest_files", state.ingest)
    monkeypatch.setattr(mail_ingest.features, "firm_switches", AsyncMock(side_effect=lambda *a: state.switches))
    monkeypatch.setattr(mail_ingest, "inbound_firm_limiter", RateLimiter(max_attempts=200, window_seconds=3600))
    state.root = tmp_path
    return state


ATTACHED = (("receipt.pdf", "application/pdf", PDF), ("notes.docx",
            "application/vnd.openxmlformats-officedocument.wordprocessingml.document", b"PK" + b"0" * 100),
            ("logo.png", "image/png", b"\x89PNG" + b"0" * 500))


async def test_wrong_secret_401(world):
    with pytest.raises(HTTPException) as error:
        await inbound.inbound_email(request(raw_mail(), auth="Inbound wrong"))
    assert error.value.status_code == 401
    with pytest.raises(HTTPException) as error:
        await inbound.inbound_email(request(raw_mail(), auth=None))
    assert error.value.status_code == 401
    assert world.db.added == []


async def test_secret_unset_503(world, monkeypatch):
    monkeypatch.setattr(settings, "inbound_secret", "")
    with pytest.raises(HTTPException) as error:
        await inbound.inbound_email(request(raw_mail()))
    assert error.value.status_code == 503
    assert not inbound.secret_ok("Inbound ")


async def test_unknown_handle_is_dropped_with_200(world):
    out = await inbound.inbound_email(request(raw_mail(), to="nobody@autoaccounting.ph"))
    assert out == {"ok": True, "outcome": "drop"}
    out = await inbound.inbound_email(request(raw_mail(), to="postmaster@autoaccounting.ph"))
    assert out == {"ok": True, "outcome": "drop"}
    assert world.db.added == []


async def test_duplicate_message_id_is_noop(world, monkeypatch):
    world.existing = SimpleNamespace(id=uuid.uuid4(), thread_id=THREAD, ingest_state="read")
    monkeypatch.setattr(mail_ingest, "_store", AsyncMock(side_effect=AssertionError("must not store twice")))
    out = await inbound.inbound_email(request(raw_mail(attach=ATTACHED)))
    assert out == {"ok": True, "outcome": "thread"}
    assert world.db.added == [] and world.db.commits == 0
    world.ingest.assert_not_awaited()


async def test_unknown_sender_attachments_held(world):
    out = await inbound.inbound_email(request(raw_mail(sender="stranger@acme.ph", attach=ATTACHED)))
    assert out["ok"] and out["outcome"] == "thread"
    world.ingest.assert_not_awaited()
    (msg,) = world.db.messages()
    assert msg.sender_ok is False and msg.ingest_state == "held" and msg.hold_reason == "sender"
    pdf = next(a for a in msg.attachments if a["name"] == "receipt.pdf")
    assert pdf["state"] == "held"
    assert (world.root / pdf["path"]).read_bytes() == PDF
    assert pdf["path"].startswith(f"mail/{FIRM}/{THREAD}/{msg.id}/")
    assert (world.root / "mail" / str(FIRM) / str(THREAD) / f"{msg.id}.eml").exists()
    docx = next(a for a in msg.attachments if a["name"] == "notes.docx")
    assert docx["state"] == "skipped" and "PDF" in docx["reason"]
    assert all(a["name"] != "logo.png" for a in msg.attachments)  # signature-sized image: silently skipped


async def test_dmarc_fail_holds_even_for_company_address(world):
    await inbound.inbound_email(request(raw_mail(dmarc="fail", attach=ATTACHED)))
    (msg,) = world.db.messages()
    assert msg.hold_reason == "sender"
    world.ingest.assert_not_awaited()


@pytest.mark.parametrize("reason", ["plan_lapsed", "pages_used"])
async def test_page_refusal_holds_files(world, reason):
    world.refusal = allowance.PageRefused("No pages.", reason)
    out = await inbound.inbound_email(request(raw_mail(attach=ATTACHED)))
    assert out == {"ok": True, "outcome": "thread"}
    (msg,) = world.db.messages()
    assert msg.sender_ok is True and msg.ingest_state == "held" and msg.hold_reason == reason
    world.ingest.assert_not_awaited()


@pytest.mark.parametrize("reason", ["plan_lapsed", "pages_used"])
async def test_admission_refusal_at_filing_holds_files(world, reason):
    world.ingest.side_effect = upload_ingest.BudgetExceeded("No pages.", reason)
    await inbound.inbound_email(request(raw_mail(attach=ATTACHED)))
    (msg,) = world.db.messages()
    assert msg.ingest_state == "held" and msg.hold_reason == reason


async def test_archived_company_holds_files(world):
    world.company.archived_at = datetime.now(timezone.utc)
    await inbound.inbound_email(request(raw_mail(attach=ATTACHED)))
    (msg,) = world.db.messages()
    assert msg.hold_reason == "archived"


async def test_rate_limit_holds_files(world, monkeypatch):
    monkeypatch.setattr(mail_ingest, "inbound_firm_limiter", RateLimiter(max_attempts=0, window_seconds=3600))
    await inbound.inbound_email(request(raw_mail(attach=ATTACHED)))
    (msg,) = world.db.messages()
    assert msg.hold_reason == "rate"


@pytest.mark.parametrize("change", ["mail_off", "upload_off", "inactive", "platform_disabled", "suspended"])
async def test_mail_off_or_suspended_holds_files(world, change):
    if change == "mail_off":
        world.switches = {"mail": False}
    elif change == "upload_off":
        world.switches = {"mail": True, "upload": False}
    elif change == "inactive":
        world.owner.is_active = False
    elif change == "platform_disabled":
        world.owner.platform_disabled_at = datetime.now(timezone.utc)
    else:
        world.owner.suspended_with_firm = True
    out = await inbound.inbound_email(request(raw_mail(attach=ATTACHED)))
    assert out == {"ok": True, "outcome": "thread"}  # still kept: client mail is never lost
    (msg,) = world.db.messages()
    assert msg.ingest_state == "held" and msg.hold_reason == "off"
    pdf = next(a for a in msg.attachments if a["name"] == "receipt.pdf")
    assert pdf["state"] == "held" and (world.root / pdf["path"]).read_bytes() == PDF
    world.ingest.assert_not_awaited()
    pipeline.start_extraction.assert_not_called()


async def test_verified_reply_reads_files(world):
    out = await inbound.inbound_email(request(raw_mail(attach=ATTACHED)))
    assert out == {"ok": True, "outcome": "thread"}
    world.ingest.assert_awaited_once()
    kwargs = world.ingest.await_args.kwargs
    assert kwargs["source"] == "email" and kwargs["ent"] == FIRM and kwargs["company"] is world.company
    assert kwargs["uploaded_by"] == STAFF and kwargs["actor"] is None and kwargs["shrunk"] == [False]
    assert [f.filename for f in kwargs["files"]] == ["receipt.pdf"]
    (msg,) = world.db.messages()
    assert msg.ingest_state == "read" and msg.hold_reason == ""
    assert msg.upload_id == world.ingest.return_value[0]
    assert next(a for a in msg.attachments if a["name"] == "receipt.pdf")["state"] == "read"
    assert world.db.commits == 2  # the message first, then the filed files
    pipeline.start_extraction.assert_called_once_with(msg.upload_id, str(STAFF), FIRM)


async def test_closed_thread_reopens(world):
    world.thread.status = "closed"
    await inbound.inbound_email(request(raw_mail()))
    assert world.thread.status == "open" and world.thread.last_direction == "in"
    (msg,) = world.db.messages()
    assert msg.ingest_state == "none"  # nothing to read
    world.ingest.assert_not_awaited()


async def test_bare_handle_unknown_sender_goes_to_unmatched(world):
    out = await inbound.inbound_email(request(raw_mail(attach=ATTACHED), to="mabuhay@autoaccounting.ph"))
    assert out["outcome"] == "unmatched"
    (thread,) = [r for r in world.db.added if isinstance(r, AAMailThread)]
    assert thread.company_id is None and thread.enterprise_id == FIRM
    (msg,) = world.db.messages()
    assert msg.hold_reason == "unmatched"


async def test_ingest_crash_holds_files_and_still_answers_200(world):
    world.ingest.side_effect = RuntimeError("disk full")
    out = await inbound.inbound_email(request(raw_mail(attach=ATTACHED)))
    assert out == {"ok": True, "outcome": "thread"}
    (msg,) = world.db.messages()
    assert msg.ingest_state == "held" and msg.hold_reason == "error"
    pdf = next(a for a in msg.attachments if a["name"] == "receipt.pdf")
    assert (world.root / pdf["path"]).read_bytes() == PDF
    pipeline.start_extraction.assert_not_called()


async def test_rejected_file_is_skipped_and_the_rest_read(world):
    second = ("scan.pdf", "application/pdf", PDF + b"1")
    calls = []

    async def ingest(_db, **kwargs):
        names = [f.filename for f in kwargs["files"]]
        calls.append(names)
        if "receipt.pdf" in names:
            raise UploadRejected("'receipt.pdf' couldn't be opened as a PDF")
        return uuid.uuid4(), 1

    world.ingest.side_effect = ingest
    await inbound.inbound_email(request(raw_mail(attach=(*ATTACHED, second))))
    assert calls == [["receipt.pdf", "scan.pdf"], ["scan.pdf"]]
    (msg,) = world.db.messages()
    states = {a["name"]: a["state"] for a in msg.attachments}
    assert states["receipt.pdf"] == "skipped" and states["scan.pdf"] == "read" and msg.ingest_state == "read"


def _reading_message(world, raw: bytes) -> AAMailMessage:
    """A message stored by an earlier delivery whose filing died part way (its .eml is on disk)."""
    message_id = uuid.uuid4()
    eml = world.root / "mail" / str(FIRM) / str(THREAD) / f"{message_id}.eml"
    eml.parent.mkdir(parents=True)
    eml.write_bytes(raw)
    msg = AAMailMessage(id=message_id, enterprise_id=FIRM, thread_id=THREAD, ingest_state="reading",
                        eml_path=str(eml), attachments=[{"name": "receipt.pdf", "size": len(PDF),
                                                         "type": "application/pdf", "state": "reading"}])
    world.db.added.append(msg)
    world.existing = msg
    return msg


async def test_interrupted_reading_is_finished_by_the_retry(world):
    msg = _reading_message(world, raw_mail(attach=ATTACHED[:1]))
    await inbound.inbound_email(request(raw_mail(attach=ATTACHED[:1])))
    world.ingest.assert_awaited_once()
    assert msg.ingest_state == "read" and len(world.db.messages()) == 1


async def test_duplicate_reading_uses_stored_eml(world):
    msg = _reading_message(world, raw_mail(attach=ATTACHED[:1]))
    swapped = (("receipt.pdf", "application/pdf", b"%PDF-1.4\n" + b"9" * 40_000),)
    await inbound.inbound_email(request(raw_mail(attach=swapped)))  # same Message-ID, other file
    world.ingest.assert_awaited_once()
    (filed,) = world.ingest.await_args.kwargs["files"]
    assert await filed.read() == PDF  # the stored message's attachment, not the re-posted one
    assert msg.ingest_state == "read"


async def test_duplicate_reading_with_unreadable_eml_is_held(world):
    msg = _reading_message(world, raw_mail(attach=ATTACHED[:1]))
    msg.eml_path = "/etc/passwd"  # outside the accounting root: never read
    await inbound.inbound_email(request(raw_mail(attach=ATTACHED[:1])))
    world.ingest.assert_not_awaited()
    assert msg.ingest_state == "held" and msg.hold_reason == "error"
    assert msg.attachments[0]["state"] == "held"


async def test_too_many_files_in_one_email_are_skipped(world, monkeypatch):
    monkeypatch.setattr(settings, "max_batch_size", 2)
    pdfs = tuple((f"s{i}.pdf", "application/pdf", PDF + bytes([i])) for i in range(3))
    await inbound.inbound_email(request(raw_mail(attach=pdfs)))
    (filed_list,) = [c.kwargs["files"] for c in world.ingest.await_args_list]
    assert [f.filename for f in filed_list] == ["s0.pdf", "s1.pdf"]
    (msg,) = world.db.messages()
    last = next(a for a in msg.attachments if a["name"] == "s2.pdf")
    assert last["state"] == "skipped" and last["reason"] == mail_ingest.TOO_MANY


async def test_integrity_error_without_a_stored_message_is_raised(world):
    from sqlalchemy.exc import IntegrityError

    async def boom():
        raise IntegrityError("insert", {}, Exception("x"))

    world.db.commit = boom
    with pytest.raises(IntegrityError):
        await inbound.inbound_email(request(raw_mail(attach=ATTACHED)))
    assert world.db.rollbacks >= 1
    assert not list(world.root.rglob("*.eml"))  # nothing left behind for the retry to trip over


async def test_integrity_error_with_a_stored_message_is_a_duplicate(world, monkeypatch):
    from sqlalchemy.exc import IntegrityError
    calls = {"n": 0}

    async def existing(*a):  # nothing at first, then the other delivery's message after the failed commit
        calls["n"] += 1
        return None if calls["n"] == 1 else SimpleNamespace(id=uuid.uuid4())

    async def boom():
        raise IntegrityError("insert", {}, Exception("x"))

    monkeypatch.setattr(mail_ingest, "existing_message", existing)
    world.db.commit = boom
    out = await inbound.inbound_email(request(raw_mail()))
    assert out["ok"] is True
    world.ingest.assert_not_awaited()


async def test_uploader_is_creator_only_while_still_a_member(world):
    await inbound.inbound_email(request(raw_mail(attach=ATTACHED)))
    assert world.ingest.await_args.kwargs["uploaded_by"] == STAFF
    world.ingest.reset_mock()
    world.member = False
    await inbound.inbound_email(request(raw_mail(attach=ATTACHED, message_id="<x2@acme.ph>")))
    assert world.ingest.await_args.kwargs["uploaded_by"] == FIRM


def test_upload_names_get_an_extension_and_stay_distinct():
    parts = [(0, ParsedPart("scan", "application/pdf", b"")), (1, ParsedPart("scan.pdf", "application/pdf", b"")),
             (2, ParsedPart("scan.pdf", "application/pdf", b""))]
    assert mail_ingest.upload_names(parts) == ["scan.pdf", "scan (2).pdf", "scan (3).pdf"]


def test_known_senders_are_our_recipients_and_accepted_senders():
    rows = [("out", "sent", "firm@autoaccounting.ph", ["A@acme.ph"], ["b@acme.ph"], True),
            ("out", "failed", "", ["never@x.ph"], [], True),
            ("in", "received", "c@acme.ph", [], [], True),
            ("in", "received", "spoof@x.ph", [], [], False)]
    assert mail_ingest.known_senders(rows) == {"a@acme.ph", "b@acme.ph", "c@acme.ph"}


def test_worker_user_agent_is_not_a_bot():
    from app.main import _bot_ua
    assert not _bot_ua("aa-edge-mail/1")
    assert _bot_ua("curl/8.0")


async def _consume(scope, receive, send):
    while True:
        message = await receive()
        if not message.get("more_body", False):
            break
    await send({"type": "http.response.start", "status": 200, "headers": []})
    await send({"type": "http.response.body", "body": b"ok"})


async def _send(path, size, *, content_type, headers=()):
    from tests.test_sec3_body_limits import middleware, request as asgi_request
    return (await asgi_request(middleware(_consume), path, [b"x" * size], content_type=content_type,
                               headers=headers)).status


async def test_body_limit_public_row(monkeypatch):
    form = "multipart/form-data; boundary=x"
    assert await _send("/api/pay/x/proof", 9 * MIB, content_type=form) == 200
    assert await _send("/api/pay/x/proof", 11 * MIB, content_type=form) == 413
    assert await _send("/api/pay/x/other", 2 * MIB, content_type=form) == 413
    assert await _send("/api/accounting/uploads", 2 * MIB, content_type=form) == 413


async def test_body_limit_inbound_needs_the_secret(monkeypatch):
    monkeypatch.setattr(settings, "inbound_secret", SECRET)
    ok = ((b"authorization", f"Inbound {SECRET}".encode()),)
    bad = ((b"authorization", b"Inbound nope"),)
    assert await _send("/api/inbound/email", 20 * MIB, content_type="message/rfc822", headers=ok) == 200
    assert await _send("/api/inbound/email", 2 * MIB, content_type="message/rfc822", headers=bad) == 413
    assert await _send("/api/inbound/email", 27 * MIB, content_type="message/rfc822", headers=ok) == 413


def test_public_flag_defaults_off():
    mw = BodySizeLimitMiddleware(None, max_bytes=1, multipart_max_bytes=1, route_limits=(("POST", "/a", False, 5),))
    assert mw.route_limits[0][4] is False


def test_every_hold_reason_fits_the_column():
    width = AAMailMessage.__table__.c.hold_reason.type.length
    assert all(len(r) <= width for r in mail_ingest.HOLD_REASONS)
    assert {"plan_lapsed", "pages_used"} <= set(mail_ingest.HOLD_REASONS)
