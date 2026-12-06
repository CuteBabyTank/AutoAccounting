"""Billing statements: totals, line cleaning, the PDF, sending, and the routes' guards."""

import asyncio
import io
import uuid
from datetime import date, datetime, timezone
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock

import fitz
import pytest
from fastapi import HTTPException

from app.models.user import UserRole
from app.services import features
from app.services.accounting import audit
from app.services.accounting.billing import pdf as billing_pdf
from app.services.accounting.billing import statements
from app.services.accounting.mail import outbox

NOT_OFFICIAL = "This is not an official receipt or sales invoice."
FIRM = uuid.uuid4()


def _stmt(**kw):
    base = dict(
        id=uuid.uuid4(), enterprise_id=FIRM, company_id=uuid.uuid4(), schedule_id=None, number="BS-0001",
        status="draft", issue_date=date(2027, 1, 5), due_date=date(2027, 1, 20), period_label="January 2027",
        lines=[{"description": "Accounting services January 2027", "amount": "8000.00"}],
        subtotal=Decimal("8000.00"), vat=Decimal("960.00"), total=Decimal("8960.00"), pay_token="tok",
        thread_id=None, sent_at=None, paid_at=None, paid_note="", proof_path=None, proof_at=None, send_error="",
        voided_at=None, sending_at=None, created_by=None, created_at=datetime.now(timezone.utc))
    base.update(kw)
    return SimpleNamespace(**base)


# --- totals and lines -----------------------------------------------------------------------------------------

def test_totals_with_and_without_vat():
    lines = [{"description": "Fee", "amount": Decimal("8000")}]
    assert statements.totals(lines, False) == (Decimal("8000.00"), Decimal("0.00"), Decimal("8000.00"))
    assert statements.totals(lines, True) == (Decimal("8000.00"), Decimal("960.00"), Decimal("8960.00"))


def test_totals_vat_rounds_half_up():
    lines = [{"description": "a", "amount": Decimal("0.04")}, {"description": "b", "amount": Decimal("0.00")}]
    # 0.04 * 0.12 = 0.0048 -> 0.00; 1.25 * 0.12 = 0.15
    assert statements.totals(lines, True)[1] == Decimal("0.00")
    assert statements.totals([{"description": "a", "amount": Decimal("1.25")}], True)[1] == Decimal("0.15")
    assert statements.totals([{"description": "a", "amount": Decimal("0.125")}], True)[1] == Decimal("0.02")


def test_clean_lines_rejects():
    with pytest.raises(ValueError):
        statements.clean_lines([])
    with pytest.raises(ValueError):
        statements.clean_lines([{"description": "x", "amount": "1"}] * 21)
    with pytest.raises(ValueError):
        statements.clean_lines([{"description": "x", "amount": "0"}])
    with pytest.raises(ValueError):
        statements.clean_lines([{"description": "   ", "amount": "10"}])
    for bad in ("100000000.00", "NaN", "Infinity", "abc", None, "-5"):
        with pytest.raises(ValueError):
            statements.clean_lines([{"description": "x", "amount": bad}])
    with pytest.raises(ValueError):
        statements.clean_lines([{"description": "x" * 201, "amount": "1"}])


def test_clean_lines_strips_and_quantizes():
    out = statements.clean_lines([{"description": "  Retainer  ", "amount": "8000.005"},
                                  {"description": "Filing", "amount": 99999999.99}])
    assert out == [{"description": "Retainer", "amount": Decimal("8000.01")},
                   {"description": "Filing", "amount": Decimal("99999999.99")}]


def test_stored_lines_are_json_strings():
    assert statements.lines_json([{"description": "a", "amount": Decimal("1.50")}]) == [
        {"description": "a", "amount": "1.50"}]


def test_number_format():
    assert statements.format_number("BS-", 12) == "BS-0012"
    assert statements.format_number("", 12345) == "12345"


# --- PDF ------------------------------------------------------------------------------------------------------

def _firm():
    return {"name": "Santos & Co. CPAs", "address": "12 Ayala Ave, Makati", "tin": "123-456-789-000"}


def _company():
    return {"name": "Mabuhay Builders Inc.", "address": "Quezon City", "tin": "987-654-321-000"}


def test_pdf_has_not_official_line():
    data = billing_pdf.render_statement(_stmt(), _firm(), _company(), [
        {"label": "BDO", "details": "Account 0012-3456-7890\nSantos & Co.", "qr_path": None}])
    doc = fitz.open(stream=data, filetype="pdf")
    text = doc.get_page_text(0)
    assert "BILLING STATEMENT" in text
    assert NOT_OFFICIAL in text
    assert text.count(NOT_OFFICIAL) == 2          # under the header and in the footer
    assert "Santos & Co. CPAs will issue its BIR official receipt / invoice separately." in text
    assert "BS-0001" in text and "Mabuhay Builders Inc." in text
    assert "VAT 12%" in text and "PHP 8,960.00" in text
    assert "invoice" not in text.replace("sales invoice", "").replace("receipt / invoice", "").lower()


def test_pdf_without_vat_has_no_vat_line():
    data = billing_pdf.render_statement(_stmt(vat=Decimal("0.00"), total=Decimal("8000.00")), _firm(), _company(), [])
    text = fitz.open(stream=data, filetype="pdf").get_page_text(0)
    assert "VAT 12%" not in text and "PHP 8,000.00" in text


def test_pdf_draws_qr_image(tmp_path, monkeypatch):
    from PIL import Image

    from app.config import settings
    monkeypatch.setattr(settings, "accounting_dir", str(tmp_path))
    qr = tmp_path / "billing" / str(FIRM) / "methods" / "m.png"
    qr.parent.mkdir(parents=True)
    Image.new("RGB", (300, 300), "black").save(qr)
    data = billing_pdf.render_statement(_stmt(), _firm(), _company(), [
        {"label": "GCash", "details": "0917 000 0000", "qr_path": str(qr.relative_to(tmp_path))}])
    page = fitz.open(stream=data, filetype="pdf")[0]
    imgs = page.get_images()
    assert len(imgs) == 1
    rect = page.get_image_rects(imgs[0][0])[0]
    assert round(rect.width) == 110 and round(rect.height) == 110


def test_pdf_ignores_qr_outside_root(tmp_path, monkeypatch):
    from app.config import settings
    monkeypatch.setattr(settings, "accounting_dir", str(tmp_path / "root"))
    data = billing_pdf.render_statement(_stmt(), _firm(), _company(), [
        {"label": "GCash", "details": "", "qr_path": "../../etc/passwd"}])
    assert fitz.open(stream=data, filetype="pdf")[0].get_images() == []


def test_pdf_many_lines_and_methods_spill_onto_pages():
    lines = [{"description": f"Service {i}", "amount": "100.00"} for i in range(20)]
    methods = [{"label": f"Bank {i}", "details": "line\n" * 6, "qr_path": None} for i in range(10)]
    doc = fitz.open(stream=billing_pdf.render_statement(_stmt(lines=lines), _firm(), _company(), methods),
                    filetype="pdf")
    assert doc.page_count >= 2
    for page in doc:
        assert NOT_OFFICIAL in page.get_text()


# --- send -----------------------------------------------------------------------------------------------------

class FakeDB:
    def __init__(self, events=None):
        self.added = []
        self.flushes = 0
        self.events = events if events is not None else []

    def add(self, row):
        self.added.append(row)

    async def flush(self):
        self.flushes += 1

    async def commit(self):
        self.events.append("commit")


def _company_row(**kw):
    base = dict(id=uuid.uuid4(), enterprise_id=FIRM, registered_name="Mabuhay Builders Inc.",
                email="ap@mabuhay.ph", archived_at=None, address="QC", tin="987654321", branch_code="00000")
    base.update(kw)
    return SimpleNamespace(**base)


@pytest.fixture
def sending(monkeypatch):
    """The outbox stubbed: queue records the call (as the real one stores a "sending" message), deliver answers
    with ``state.error`` (None = accepted), and the statement re-lock returns the same row."""
    state = SimpleNamespace(company=_company_row(), calls=[], error=None, events=[], stmt=None)
    monkeypatch.setattr(statements, "_company", AsyncMock(side_effect=lambda db, s: state.company))
    monkeypatch.setattr(statements, "firm_details", AsyncMock(return_value=_firm()))
    monkeypatch.setattr(statements, "payment_methods", AsyncMock(return_value=[]))
    monkeypatch.setattr(statements, "_thread", AsyncMock(return_value=None))
    monkeypatch.setattr(audit, "record", lambda *a, **k: None)

    async def queue_to_company(db, **kw):
        state.calls.append(kw)
        state.events.append("queue")
        thread = SimpleNamespace(id=uuid.uuid4(), status="open", last_message_at=None, last_direction="out")
        msg = SimpleNamespace(status="sending", error_code="")
        return outbox.Outgoing(thread=thread, msg=msg, raw=b"raw", recipients=[kw["to"]])

    async def deliver(out):
        state.events.append(("deliver", out.msg.status, state.stmt.sending_at is not None if state.stmt else None))
        return state.error

    async def lock(db, ent, sid):
        state.events.append("lock")
        return state.stmt

    monkeypatch.setattr(outbox, "queue_to_company", queue_to_company)
    monkeypatch.setattr(outbox, "deliver", deliver)
    monkeypatch.setattr(statements, "lock", lock)
    return state


def _send(sending, stmt, **kw):
    sending.stmt = stmt
    asyncio.run(statements.send(FakeDB(sending.events), stmt, user=None, **kw))


def test_send_refuses_without_email(sending):
    sending.company = _company_row(email="")
    stmt = _stmt()
    with pytest.raises(ValueError, match="email"):
        _send(sending, stmt)
    assert stmt.status == "draft" and sending.calls == [] and stmt.sending_at is None


def test_send_refuses_archived_or_not_draft(sending):
    sending.company = _company_row(archived_at=datetime.now(timezone.utc))
    with pytest.raises(ValueError, match="archived"):
        _send(sending, _stmt())
    sending.company = _company_row()
    with pytest.raises(ValueError):
        _send(sending, _stmt(status="sent"))
    assert sending.calls == []


def test_send_emails_pdf_and_marks_sent(sending, monkeypatch):
    from app.config import settings
    monkeypatch.setattr(type(settings), "public_app_url", property(lambda self: "https://app.example"))
    stmt = _stmt()
    _send(sending, stmt)
    call = sending.calls[0]
    assert call["kind"] == "statement" and call["to"] == "ap@mabuhay.ph" and call["cc"] == []
    assert call["subject"] == "Billing statement BS-0001 · January 2027"
    assert "Pay Now: https://app.example/pay/tok" in call["body"]
    assert NOT_OFFICIAL in call["body"] and "PHP 8,960.00" in call["body"] and "Jan 20, 2027" in call["body"]
    (name, mime, data), = call["attachments"]
    assert name == "BS-0001.pdf" and mime == "application/pdf" and data.startswith(b"%PDF")
    assert stmt.status == "sent" and stmt.sent_at is not None and stmt.thread_id is not None
    assert stmt.send_error == "" and stmt.sending_at is None


def test_send_commits_sending_before_the_provider_call(sending):
    """The message (status "sending") and the statement's sending mark are committed before the provider sees
    anything, and the answer is recorded under a fresh lock afterwards."""
    _send(sending, _stmt())
    assert sending.events == ["queue", "commit", ("deliver", "sending", True), "lock"]


def test_send_failure_leaves_draft_with_error(sending):
    sending.error = "Throttling"
    stmt = _stmt()
    _send(sending, stmt)
    assert stmt.status == "draft" and stmt.sent_at is None and stmt.sending_at is None
    assert "Throttling" in stmt.send_error and stmt.thread_id is not None    # a retry continues the same thread


def test_sending_statement_is_never_resent_automatically(sending):
    now = datetime.now(timezone.utc)
    fresh = _stmt(sending_at=now)
    with pytest.raises(ValueError, match="right now"):
        _send(sending, fresh)
    with pytest.raises(ValueError, match="right now"):
        _send(sending, fresh, again=True)            # still in flight: not even by hand
    stale = _stmt(sending_at=now - outbox.SENDING_STALE)
    assert statements.send_state(stale) == "unsure" and statements.send_state(fresh) == "sending"
    with pytest.raises(ValueError, match="may already have been sent"):
        _send(sending, stale)
    assert sending.calls == []
    _send(sending, stale, again=True)                # a manager's explicit Send again
    assert stale.status == "sent" and stale.sending_at is None


def test_answer_for_a_statement_voided_meanwhile_only_settles_the_message(sending):
    stmt = _stmt()
    sending.stmt = stmt
    out = asyncio.run(statements.begin_send(FakeDB(), stmt, user=None))
    stmt.status = "void"
    statements.finish_send(FakeDB(), stmt, out, None, user=None)
    assert out.msg.status == "sent" and stmt.status == "void"


def test_outbox_deliver_and_settle(monkeypatch):
    from app.services import email_service
    thread = SimpleNamespace(id=uuid.uuid4(), status="closed", last_message_at=None, last_direction="in")
    out = outbox.Outgoing(thread=thread, msg=SimpleNamespace(status="sending", error_code=""), raw=b"x",
                          recipients=["a@b.ph"])

    async def refuse(raw, *, to):
        raise email_service.EmailSendError("ses refused code=Throttling")

    monkeypatch.setattr(email_service, "send_raw", refuse)
    code = asyncio.run(outbox.deliver(out))
    assert code == "Throttling"
    outbox.settle(out, code)
    assert out.msg.status == "failed" and out.msg.error_code == "Throttling" and thread.status == "closed"

    async def boom(raw, *, to):
        raise OSError("socket")

    monkeypatch.setattr(email_service, "send_raw", boom)
    assert asyncio.run(outbox.deliver(out)) == "send_failed"
    monkeypatch.setattr(email_service, "send_raw", AsyncMock())
    assert asyncio.run(outbox.deliver(out)) is None
    outbox.settle(out, None)
    assert out.msg.status == "sent" and thread.status == "open" and thread.last_direction == "out"


# --- routes ---------------------------------------------------------------------------------------------------

_ID = str(uuid.uuid4())
PATHS = [("GET", "/api/accounting/billing/statements"), ("POST", "/api/accounting/billing/statements"),
         ("GET", f"/api/accounting/billing/statements/{_ID}"), ("GET", f"/api/accounting/billing/statements/{_ID}/pdf"),
         ("POST", f"/api/accounting/billing/statements/{_ID}/send"),
         ("POST", "/api/accounting/billing/statements/send-ready"),
         ("POST", f"/api/accounting/billing/statements/{_ID}/paid"),
         ("POST", f"/api/accounting/billing/statements/{_ID}/void"),
         ("GET", f"/api/accounting/billing/statements/{_ID}/proof"),
         ("GET", "/api/accounting/billing/schedules"), ("POST", "/api/accounting/billing/schedules"),
         ("PATCH", f"/api/accounting/billing/schedules/{_ID}"), ("DELETE", f"/api/accounting/billing/schedules/{_ID}"),
         ("GET", "/api/accounting/billing/settings"), ("PUT", "/api/accounting/billing/settings"),
         ("GET", "/api/accounting/billing/payment-methods"), ("POST", "/api/accounting/billing/payment-methods"),
         ("PATCH", f"/api/accounting/billing/payment-methods/{_ID}"),
         ("DELETE", f"/api/accounting/billing/payment-methods/{_ID}"),
         ("GET", f"/api/accounting/billing/payment-methods/{_ID}/qr")]


@pytest.mark.parametrize("method,path", PATHS)
def test_billing_routes_in_feature_table(method, path):
    assert features.feature_for_route(method, path) == "billing"


def test_every_billing_route_is_listed():
    from fastapi.routing import APIRoute

    from app.routers import accounting_billing
    listed = {(m, p.replace(_ID, "{id}")) for m, p in PATHS}
    for r in accounting_billing.router.routes:
        assert isinstance(r, APIRoute)
        import re
        path = re.sub(r"\{[^}]+\}", "{id}", "/api/accounting" + r.path)
        for m in r.methods:
            assert (m, path) in listed, (m, path)


def test_employee_refused_everywhere():
    from app.routers import accounting_billing
    emp = SimpleNamespace(id=uuid.uuid4(), role=UserRole.EMPLOYEE, enterprise_id=FIRM, access=None)
    with pytest.raises(HTTPException) as e:
        accounting_billing.guard(emp)
    assert e.value.status_code == 403
    for role in (UserRole.ENTERPRISE, UserRole.MANAGER):
        user = SimpleNamespace(id=FIRM if role == UserRole.ENTERPRISE else uuid.uuid4(), role=role,
                               enterprise_id=None if role == UserRole.ENTERPRISE else FIRM)
        assert accounting_billing.guard(user) == FIRM


def test_every_billing_handler_calls_the_guard():
    import inspect

    from app.routers import accounting_billing
    for r in accounting_billing.router.routes:
        assert "guard(user)" in inspect.getsource(r.endpoint), r.endpoint.__name__


def test_body_limit_row_for_payment_methods():
    from app import main
    rows = {(m, p) for m, p, *_ in main._BODY_ROUTE_LIMITS}
    assert ("POST", r"/api/accounting/billing/payment-methods") in rows


# --- settings, schedules, payment methods (pure helpers) ------------------------------------------------------

def test_prefix_rule():
    from app.routers import accounting_billing as b
    for good in ("BS-", "INV2027-", "A"):
        assert b.prefix_problem(good) is None
    for bad in ("", "bs-", "BS 1", "TOOLONGPREFIX", "BS/"):
        assert b.prefix_problem(bad)


def test_schedule_blocked_reason():
    from app.routers import accounting_billing as b
    company = _company_row()
    assert b.blocked_reason(SimpleNamespace(active=True), company) is None
    assert b.blocked_reason(SimpleNamespace(active=False), company) == "Paused"
    assert b.blocked_reason(SimpleNamespace(active=True), _company_row(email="")) == "No client email"
    assert b.blocked_reason(SimpleNamespace(active=True),
                            _company_row(archived_at=datetime.now(timezone.utc))) == "Client archived"


def test_overdue_is_derived():
    from app.routers import accounting_billing as b
    today = date(2027, 2, 1)
    assert b.is_overdue(_stmt(status="sent", due_date=date(2027, 1, 31)), today)
    assert b.is_overdue(_stmt(status="proof_received", due_date=date(2027, 1, 31)), today)
    assert not b.is_overdue(_stmt(status="sent", due_date=today), today)
    for s in ("draft", "paid", "void"):
        assert not b.is_overdue(_stmt(status=s, due_date=date(2026, 1, 1)), today)


def test_qr_reencoded_to_png_and_downscaled():
    from PIL import Image

    from app.services.accounting.billing import qr
    buf = io.BytesIO()
    Image.new("RGB", (3000, 1500), "white").save(buf, "JPEG")
    out = qr.reencode(buf.getvalue())
    with Image.open(io.BytesIO(out)) as img:
        assert img.format == "PNG" and max(img.size) <= 2000 and img.size == (2000, 1000)
    with pytest.raises(ValueError):
        qr.reencode(b"not an image")
    with pytest.raises(ValueError):
        qr.reencode(b"x" * (5 * 1024 * 1024 + 1))


def test_qr_path_is_ids_only(tmp_path, monkeypatch):
    from app.config import settings
    from app.services.accounting.billing import qr
    monkeypatch.setattr(settings, "accounting_dir", str(tmp_path))
    mid = uuid.uuid4()
    assert qr.relative_path(FIRM, mid) == f"billing/{FIRM}/methods/{mid}.png"
    assert qr.full_path("billing/../../x.png") is None
    assert qr.full_path(f"billing/{FIRM}/methods/{mid}.png") == tmp_path / "billing" / str(FIRM) / "methods" / f"{mid}.png"


# --- review fixes ---------------------------------------------------------------------------------------------

def test_pdf_keeps_full_wording_for_a_long_firm_name():
    name = ("Santos Reyes Dela Cruz Mendoza Villanueva Bautista Gonzales Aquino Ramos Castillo "
            "Accounting & Tax Advisory Services Co.")[:120]
    assert len(name) == 120
    data = billing_pdf.render_statement(_stmt(), {**_firm(), "name": name}, _company(), [])
    flat = " ".join(fitz.open(stream=data, filetype="pdf").get_page_text(0).split())
    sentence = f"{name} will issue its BIR official receipt / invoice separately."
    assert flat.count(" ".join(sentence.split())) == 2       # header and footer, nothing cut off
    assert flat.count(NOT_OFFICIAL) == 2


def test_wrap_never_truncates():
    words = "a" * 300 + " bb cc"
    lines = billing_pdf.wrap(words, 100, size=8)
    assert "".join(lines).replace(" ", "") == words.replace(" ", "")
    assert all(fitz.get_text_length(line, fontname="helv", fontsize=8) <= 100 for line in lines)


def test_qr_refuses_over_pixel_cap(monkeypatch):
    from PIL import Image

    from app.services.accounting.billing import qr
    monkeypatch.setattr(qr, "MAX_PIXELS", 100)
    buf = io.BytesIO()
    Image.new("RGB", (20, 20), "white").save(buf, "PNG")
    with pytest.raises(ValueError, match="too large"):
        qr.reencode(buf.getvalue())


def test_qr_decode_uses_big_image_slot(monkeypatch):
    from contextlib import contextmanager

    from PIL import Image

    from app.services.accounting.billing import qr
    seen = []

    @contextmanager
    def slot(pixels):
        seen.append(pixels)
        yield

    monkeypatch.setattr(qr, "image_decode_slot", slot)
    buf = io.BytesIO()
    Image.new("RGB", (30, 20), "white").save(buf, "PNG")
    qr.reencode(buf.getvalue())
    assert seen == [600]


def test_send_ready_survives_unexpected_errors(monkeypatch):
    from app.routers import accounting_billing as b
    ids = [uuid.uuid4() for _ in range(3)]
    sent_stmt = SimpleNamespace(status="sent")

    async def send_one(db, ent, sid, user):
        if sid == ids[0]:
            raise RuntimeError("boom")
        if sid == ids[1]:
            raise HTTPException(409, "no email")
        return sent_stmt

    class DB:
        commits = rollbacks = 0

        async def commit(self):
            DB.commits += 1

        async def rollback(self):
            DB.rollbacks += 1

    monkeypatch.setattr(b, "_mail_ready", AsyncMock())
    monkeypatch.setattr(b, "_send_one", send_one)
    monkeypatch.setattr(b.statements, "sendable_drafts", AsyncMock(return_value=[(i, "") for i in ids]))
    owner = SimpleNamespace(id=FIRM, role=UserRole.ENTERPRISE, enterprise_id=None)
    assert asyncio.run(b.send_ready(owner, DB())) == {"sent": 1, "failed": 2}
    assert DB.rollbacks == 2


def test_billing_settings_audit_entity():
    from app.routers import accounting_audit
    assert "billing_settings" in audit.ENTITIES
    assert accounting_audit.ENTITY_AREA["billing_settings"] == "billing"


def test_sendable_drafts_skip_clients_a_send_refuses():
    """Archived clients and mid-send drafts are filtered in SQL; a missing / invalid email here, so the ready
    count and "Send all ready" are the same set."""
    good, blank, bad = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    seen = {}

    class DB:
        async def execute(self, q):
            seen["sql"] = str(q)
            return SimpleNamespace(all=lambda: [(good, "", "ap@client.ph"), (blank, "", ""), (bad, "x", "not-an-email")])

    assert asyncio.run(statements.sendable_drafts(DB(), FIRM)) == [(good, "")]
    assert "aa_companies.archived_at IS NULL" in seen["sql"] and "sending_at IS NULL" in seen["sql"]


def test_billing_sends_need_the_mail_area(monkeypatch):
    from app.routers import accounting_billing as b
    manager = SimpleNamespace(id=uuid.uuid4(), role=UserRole.MANAGER, enterprise_id=FIRM, access=None)
    seen = []

    async def require_area(db, user, key):
        seen.append(key)
        raise HTTPException(503, features.off_message(key))

    monkeypatch.setattr(b.features, "require_area", require_area)
    for call in (lambda: b.send_ready(manager, None), lambda: b.send_statement(uuid.uuid4(), False, manager, None)):
        with pytest.raises(HTTPException) as e:
            asyncio.run(call())
        assert e.value.status_code == 503
    assert seen == ["mail", "mail"]


def test_mail_area_refusals_split_maintenance_and_personal_access(monkeypatch):
    manager = SimpleNamespace(id=uuid.uuid4(), role=UserRole.MANAGER, enterprise_id=FIRM,
                              access={"off": ["mail"]})
    on = {k[0]: True for k in features.FEATURES}
    monkeypatch.setattr(features, "firm_effective_for", AsyncMock(return_value=on))
    with pytest.raises(HTTPException) as e:
        asyncio.run(features.require_area(None, manager, "mail"))
    assert e.value.status_code == 403 and "Ask your firm owner" in e.value.detail
    monkeypatch.setattr(features, "firm_effective_for", AsyncMock(return_value={**on, "mail": False}))
    with pytest.raises(HTTPException) as e:
        asyncio.run(features.require_area(None, manager, "mail"))
    assert e.value.status_code == 503


def test_proof_download_name_keeps_the_extension():
    from app.routers.accounting_billing import proof_name
    assert proof_name(_stmt(proof_path="billing/x/proof.JPG")) == "BS-0001-proof.jpg"
    assert proof_name(_stmt(proof_path="billing/x/proof.pdf")) == "BS-0001-proof.pdf"
    assert proof_name(_stmt(proof_path=None)) is None
