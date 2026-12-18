"""Public Pay Now routes: token rules, the not-official line, one proof per statement, proof cleaning."""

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
from PIL import Image

from app.routers import pay_public as pp
from app.services.accounting.billing import statements

TOKEN = "t" * 43
FIRM = uuid.uuid4()


def _stmt(**kw):
    base = dict(
        id=uuid.uuid4(), enterprise_id=FIRM, company_id=uuid.uuid4(), number="BS-0001", status="sent",
        issue_date=date(2027, 1, 5), due_date=date(2027, 1, 20), period_label="January 2027",
        lines=[{"description": "Accounting services", "amount": "8000.00"}], subtotal=Decimal("8000.00"),
        vat=Decimal("0.00"), total=Decimal("8000.00"), pay_token=TOKEN, thread_id=None, proof_path=None,
        proof_at=None)
    base.update(kw)
    return SimpleNamespace(**base)


class _Result:
    def __init__(self, rows):
        self._rows = rows

    def scalars(self):
        return self

    def all(self):
        return self._rows

    def scalar_one_or_none(self):
        return self._rows[0] if self._rows else None


def _db(*rows):
    db = SimpleNamespace(add=lambda *_: None, commit=AsyncMock(), rollback=AsyncMock())
    db.execute = AsyncMock(side_effect=[_Result(r) for r in rows] or [_Result([])])
    return db


def _png(size=(8, 8), exif=False):
    out = io.BytesIO()
    Image.new("RGB", size, "red").save(out, "PNG")
    return out.getvalue()


def _upload(data: bytes):
    return SimpleNamespace(read=AsyncMock(return_value=data))


def _code(exc) -> int:
    return exc.value.status_code


def test_unknown_token_404():
    db = _db([])
    with pytest.raises(HTTPException) as e:
        asyncio.run(pp.get_statement(TOKEN, db))
    assert _code(e) == 404 and e.value.detail == "This link isn't valid."
    assert e.value.headers["Cache-Control"] == "no-store"


def test_malformed_token_never_reaches_the_database():
    db = _db()
    assert asyncio.run(pp.find_statement(db, "../x")) is None
    db.execute.assert_not_called()


def test_payload_has_not_official_line(monkeypatch, tmp_path):
    stmt = _stmt()
    monkeypatch.setattr(pp, "find_statement", AsyncMock(return_value=stmt))
    monkeypatch.setattr(statements, "firm_details", AsyncMock(return_value={"name": "Reyes & Co", "address": "Makati", "tin": "1"}))
    monkeypatch.setattr(statements, "_company", AsyncMock(return_value=SimpleNamespace(
        registered_name="Mabuhay Builders", address="Pasig", tin="123456789", branch_code="000")))
    method = SimpleNamespace(id=uuid.uuid4(), label="GCash", details="0917", qr_path=None)
    out = asyncio.run(pp.get_statement(TOKEN, _db([method])))
    assert out["not_official"].startswith("This is not an official receipt or sales invoice. Reyes & Co will issue")
    assert out["status"] == "open" and out["total"] == "8000.00" and out["proof_submitted"] is False
    assert out["client"] == {"name": "Mabuhay Builders", "address": "Pasig"}
    assert out["methods"] == [{"label": "GCash", "details": "0917", "qr_url": None}]
    assert str(FIRM) not in repr(out) and str(stmt.company_id) not in repr(out)


def _proof(monkeypatch, tmp_path, stmt, data=None):
    monkeypatch.setattr(pp.settings, "accounting_dir", str(tmp_path), raising=False)
    monkeypatch.setattr(pp, "find_statement", AsyncMock(return_value=stmt))
    monkeypatch.setattr(pp, "pay_token_limiter", pp.RateLimiter(5, 3600))
    monkeypatch.setattr(statements, "_thread", AsyncMock(return_value=None))
    db = _db()
    return asyncio.run(pp.upload_proof(TOKEN, _upload(data or _png()), db)), db


def test_proof_is_stored_and_marks_statement(monkeypatch, tmp_path):
    stmt = _stmt()
    out, db = _proof(monkeypatch, tmp_path, stmt)
    assert out["status"] == "proof_received" and stmt.status == "proof_received"
    assert stmt.proof_path == f"billing/{FIRM}/{stmt.id}/proof.png"
    assert (tmp_path / stmt.proof_path).is_file()
    db.commit.assert_awaited_once()


def test_second_proof_409(monkeypatch, tmp_path):
    stmt = _stmt(status="proof_received", proof_path="billing/x/y/proof.png")
    with pytest.raises(HTTPException) as e:
        _proof(monkeypatch, tmp_path, stmt)
    assert _code(e) == 409 and e.value.detail == "We already have your proof of payment."


@pytest.mark.parametrize("state", ["void", "paid"])
def test_void_statement_refuses_proof(monkeypatch, tmp_path, state):
    stmt = _stmt(status=state)
    with pytest.raises(HTTPException) as e:
        _proof(monkeypatch, tmp_path, stmt)
    assert _code(e) == 409 and stmt.proof_path is None
    assert not list(tmp_path.rglob("proof.*"))


def test_file_removed_when_commit_fails(monkeypatch, tmp_path):
    stmt = _stmt()
    monkeypatch.setattr(pp.settings, "accounting_dir", str(tmp_path), raising=False)
    monkeypatch.setattr(pp, "find_statement", AsyncMock(return_value=stmt))
    monkeypatch.setattr(pp, "pay_token_limiter", pp.RateLimiter(5, 3600))
    monkeypatch.setattr(statements, "_thread", AsyncMock(return_value=None))
    db = _db()
    db.commit = AsyncMock(side_effect=RuntimeError("db down"))
    with pytest.raises(HTTPException) as e:
        asyncio.run(pp.upload_proof(TOKEN, _upload(_png()), db))
    assert _code(e) == 500 and not list(tmp_path.rglob("proof.*"))


def test_proof_attempts_capped_per_token(monkeypatch, tmp_path):
    monkeypatch.setattr(pp, "find_statement", AsyncMock(return_value=_stmt()))
    monkeypatch.setattr(pp, "pay_token_limiter", pp.RateLimiter(5, 3600))
    for _ in range(5):
        with pytest.raises(HTTPException) as e:
            asyncio.run(pp.upload_proof(TOKEN, _upload(b""), _db()))
        assert _code(e) == 400
    with pytest.raises(HTTPException) as e:
        asyncio.run(pp.upload_proof(TOKEN, _upload(b""), _db()))
    assert _code(e) == 429


def test_oversize_and_junk_refused(monkeypatch, tmp_path):
    monkeypatch.setattr(pp, "find_statement", AsyncMock(return_value=_stmt()))
    monkeypatch.setattr(pp, "pay_token_limiter", pp.RateLimiter(50, 3600))
    with pytest.raises(HTTPException) as e:
        asyncio.run(pp.upload_proof(TOKEN, _upload(b"x" * (pp.MAX_PROOF_BYTES + 1)), _db()))
    assert _code(e) == 413
    with pytest.raises(HTTPException) as e:
        asyncio.run(pp.upload_proof(TOKEN, _upload(b"GIF89a not allowed"), _db()))
    assert _code(e) == 400


def test_clean_proof_images_and_pdfs():
    kept, ext = pp.clean_proof(_png())
    assert ext == "png" and kept[:4] == b"\x89PNG"
    jpg = io.BytesIO()
    img = Image.new("RGB", (6, 6), "blue")
    exif = Image.Exif()
    exif[0x010F] = "SecretCam"
    img.save(jpg, "JPEG", exif=exif)
    kept, ext = pp.clean_proof(jpg.getvalue())
    assert ext == "jpg" and b"SecretCam" not in kept
    doc = fitz.open()
    doc.new_page()
    pdf = doc.tobytes()
    assert pp.clean_proof(pdf) == (pdf, "pdf")
    locked = fitz.open()
    locked.new_page()
    enc = locked.tobytes(encryption=fitz.PDF_ENCRYPT_AES_256, user_pw="a", owner_pw="b")
    with pytest.raises(ValueError):
        pp.clean_proof(enc)


def test_clean_proof_page_cap(monkeypatch):
    monkeypatch.setattr(pp.settings, "max_pdf_pages", 1, raising=False)
    doc = fitz.open()
    doc.new_page()
    doc.new_page()
    with pytest.raises(ValueError):
        pp.clean_proof(doc.tobytes())


def test_guard_headers_and_limits(monkeypatch):
    monkeypatch.setattr(pp, "pay_ip_limiter", pp.RateLimiter(2, 600))
    monkeypatch.setattr(pp, "pay_get_limiter", pp.RateLimiter(60, 600))
    req = SimpleNamespace(method="POST", headers={}, client=SimpleNamespace(host="1.2.3.4"))
    resp = SimpleNamespace(headers={})
    asyncio.run(pp._guard(req, resp))
    asyncio.run(pp._guard(req, resp))
    assert resp.headers["X-Robots-Tag"] == "noindex" and resp.headers["Referrer-Policy"] == "no-referrer"
    with pytest.raises(HTTPException) as e:
        asyncio.run(pp._guard(req, resp))
    assert _code(e) == 429 and e.value.headers["Retry-After"]


def test_draft_and_disabled_firm_are_not_public(monkeypatch):
    from app.services import features
    # The users row mirrors the owner's default space (here: staff at another firm); ownership is the own space.
    owner = SimpleNamespace(id=FIRM, role="employee", is_active=True, platform_disabled_at=None)
    entry = SimpleNamespace(token=TOKEN, enterprise_id=FIRM, statement_id=uuid.uuid4())

    def run(stmt, on=True, active=True, owns=True):
        owner.is_active = active
        db = _db([entry], [stmt] if stmt else [])
        db.get = AsyncMock(return_value=owner)
        monkeypatch.setattr(pp, "is_firm_owner", AsyncMock(return_value=owns))
        monkeypatch.setattr(features, "load_state", AsyncMock(return_value=({"billing": on}, {})))
        monkeypatch.setattr(pp, "bind_session_user", AsyncMock())
        return asyncio.run(pp.find_statement(db, TOKEN))

    assert run(_stmt()) is not None
    assert run(_stmt(status="draft")) is None
    assert run(_stmt(pay_token="other" * 8)) is None
    assert run(_stmt(), on=False) is None
    assert run(_stmt(), active=False) is None
    assert run(_stmt(), owns=False) is None


def test_mpo_phone_photo_accepted_as_jpeg(monkeypatch):
    img = Image.new("RGB", (6, 6), "green")
    mpo = io.BytesIO()
    img.save(mpo, "MPO")
    assert Image.open(io.BytesIO(mpo.getvalue())).format in ("MPO", "JPEG")
    real_open = Image.open

    def fake_open(fp, *a, **k):
        im = real_open(fp, *a, **k)
        im.format = "MPO"
        return im
    monkeypatch.setattr(pp.Image, "open", fake_open)
    kept, ext = pp.clean_proof(mpo.getvalue())
    assert ext == "jpg" and kept[:2] == b"\xff\xd8"


def test_proof_adds_message_and_reopens_thread(monkeypatch, tmp_path):
    from datetime import timedelta
    old = datetime.now(timezone.utc) - timedelta(days=3)
    thread = SimpleNamespace(id=uuid.uuid4(), status="closed", last_message_at=old, last_direction="out")
    stmt = _stmt(thread_id=thread.id)
    monkeypatch.setattr(pp.settings, "accounting_dir", str(tmp_path), raising=False)
    monkeypatch.setattr(pp, "find_statement", AsyncMock(return_value=stmt))
    monkeypatch.setattr(pp, "pay_token_limiter", pp.RateLimiter(5, 3600))
    monkeypatch.setattr(statements, "_thread", AsyncMock(return_value=thread))
    added = []
    db = _db()
    db.add = added.append
    asyncio.run(pp.upload_proof(TOKEN, _upload(_png()), db))
    msgs = [o for o in added if isinstance(o, pp.AAMailMessage)]
    assert len(msgs) == 1 and msgs[0].body_text == pp.PROOF_MESSAGE
    assert msgs[0].direction == "in" and msgs[0].sender_ok and msgs[0].thread_id == thread.id
    assert thread.status == "open" and thread.last_direction == "in" and thread.last_message_at > old


def test_failure_log_does_not_touch_expired_row(monkeypatch, tmp_path):
    class Row(SimpleNamespace):
        expired = False

        def __getattribute__(self, name):
            if name == "id" and type(self).expired:
                raise RuntimeError("expired row read after rollback")
            return super().__getattribute__(name)

    stmt = Row(**vars(_stmt()))
    monkeypatch.setattr(pp.settings, "accounting_dir", str(tmp_path), raising=False)
    monkeypatch.setattr(pp, "find_statement", AsyncMock(return_value=stmt))
    monkeypatch.setattr(pp, "pay_token_limiter", pp.RateLimiter(5, 3600))
    monkeypatch.setattr(statements, "_thread", AsyncMock(return_value=None))
    db = _db()
    db.commit = AsyncMock(side_effect=RuntimeError("down"))
    db.rollback = AsyncMock(side_effect=lambda: setattr(Row, "expired", True))
    try:
        with pytest.raises(HTTPException) as e:
            asyncio.run(pp.upload_proof(TOKEN, _upload(_png()), db))
    finally:
        Row.expired = False
    assert _code(e) == 500 and e.value.detail.startswith("We couldn't save")


def test_qr_refuses_other_firms_method(monkeypatch):
    monkeypatch.setattr(pp, "find_statement", AsyncMock(return_value=_stmt()))
    db = _db([])  # the method query is filtered by the statement's firm: nothing comes back for a foreign id
    with pytest.raises(HTTPException) as e:
        asyncio.run(pp.get_qr(TOKEN, uuid.uuid4(), db))
    assert _code(e) == 404
    sql = str(db.execute.await_args.args[0])
    assert "enterprise_id" in sql
