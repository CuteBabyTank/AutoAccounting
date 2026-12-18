"""The public Pay Now API behind ``/pay/<token>``: no sign-in, the statement's 256-bit token is the credential.

Outside ``/api/accounting`` (no ``feature_gate``): each route checks the firm's ``billing`` switch itself and answers
the same 404 for an unknown token, a draft, a switched-off feature and a disabled firm owner, so a link reveals nothing
about why it doesn't work. The token is found in the global ``aa_pay_tokens`` directory, the firm owner is bound for
RLS, and the statement is then read with explicit ``enterprise_id`` + ``id`` filters and its own ``pay_token`` checked.
Nothing here returns an internal id; QR images are addressed by the token.
"""

import asyncio
import io
import logging
import re
import uuid
from datetime import datetime, timezone
from pathlib import Path

import fitz
from fastapi import APIRouter, Depends, File, HTTPException, Request, Response, UploadFile, status
from fastapi.responses import FileResponse
from PIL import Image, ImageOps
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth.security import RateLimiter
from app.config import settings
from app.dependencies import bind_session_user, get_db
from app.edge import client_ip
from app.models.accounting import (
    AABillingStatement, AAMailMessage, AAPaymentMethod, AAPayToken,
)
from app.models.user import User
from app.services.memberships import is_firm_owner
from app.services import features
from app.services.accounting import audit
from app.services.accounting.billing import qr, statements
from app.services.accounting.compress import image_decode_slot
from app.services.accounting.storage import is_stored_path_safe

logger = logging.getLogger(__name__)

router = APIRouter()

NO_STORE = {"Cache-Control": "no-store", "X-Robots-Tag": "noindex", "Referrer-Policy": "no-referrer"}
NOT_VALID = "This link isn't valid."
MAX_PROOF_BYTES = 10 * 1024 * 1024
MAX_PROOF_PIXELS = 12_000_000
MAX_PROOF_SIDE = 3000
PROOF_MESSAGE = "Payment proof uploaded on the Pay Now page."
_TOKEN_RE = re.compile(r"^[A-Za-z0-9_-]{16,64}$")
_PUBLIC_STATUS = {"sent": "open", "proof_received": "proof_received", "paid": "paid", "void": "void"}

pay_get_limiter = RateLimiter(max_attempts=60, window_seconds=600)
pay_ip_limiter = RateLimiter(max_attempts=10, window_seconds=600)       # POSTs per client IP
pay_token_limiter = RateLimiter(max_attempts=5, window_seconds=3600)    # proof attempts per statement link


def _error(code: int, detail: str, **extra) -> HTTPException:
    return HTTPException(code, detail, headers={**NO_STORE, **extra})


async def _guard(request: Request, response: Response) -> None:
    """Router dependency: the no-store / noindex headers on every answer and the per-IP request limits."""
    response.headers.update(NO_STORE)
    ip = client_ip(request.headers, request.client.host if request.client else None, settings.origin_secret)
    limiter = pay_ip_limiter if request.method == "POST" else pay_get_limiter
    if not limiter.check_and_record(ip):
        logger.warning("pay_rate_limited method=%s", request.method)
        raise _error(status.HTTP_429_TOO_MANY_REQUESTS, "Too many requests. Please try again in a few minutes.",
                     **{"Retry-After": "600"})


router.dependencies.append(Depends(_guard))


async def find_statement(db: AsyncSession, token: str, *, lock: bool = False) -> AABillingStatement | None:
    """The shown statement for a token, with the session bound as its firm; None for anything not publicly valid."""
    if not _TOKEN_RE.match(token or ""):
        return None
    entry = (await db.execute(select(AAPayToken).where(AAPayToken.token == token))).scalar_one_or_none()
    if entry is None:
        return None
    owner = await db.get(User, entry.enterprise_id)  # users is outside accounting RLS
    if (owner is None or not owner.is_active or owner.platform_disabled_at is not None
            or not await is_firm_owner(db, owner)):  # ownership = own-space membership, not the role mirror
        return None
    toggles, overrides = await features.load_state(db)
    if not features.resolve(toggles, overrides.get(owner.id, {}))["billing"]:
        return None
    await bind_session_user(db, str(owner.id))
    q = select(AABillingStatement).where(AABillingStatement.id == entry.statement_id,
                                         AABillingStatement.enterprise_id == owner.id)
    if lock:
        q = q.with_for_update().execution_options(populate_existing=True)
    stmt = (await db.execute(q)).scalar_one_or_none()
    if stmt is None or stmt.pay_token != token or stmt.status not in _PUBLIC_STATUS:
        return None
    return stmt


def _money(value) -> str:
    return f"{value:.2f}"


@router.get("/{token}")
async def get_statement(token: str, db: AsyncSession = Depends(get_db)):
    stmt = await find_statement(db, token)
    if stmt is None:
        raise _error(status.HTTP_404_NOT_FOUND, NOT_VALID)
    firm = await statements.firm_details(db, stmt.enterprise_id)
    company = await statements._company(db, stmt)
    client = statements.company_details(company) if company else {"name": "", "address": "", "tin": ""}
    methods = (await db.execute(select(AAPaymentMethod).where(AAPaymentMethod.enterprise_id == stmt.enterprise_id)
                                .order_by(AAPaymentMethod.position, AAPaymentMethod.created_at))).scalars().all()
    return {
        "number": stmt.number, "status": _PUBLIC_STATUS[stmt.status],
        "firm": {"name": firm["name"], "address": firm["address"], "tin": firm["tin"]},
        "client": {"name": client["name"], "address": client["address"]},
        "issue_date": stmt.issue_date, "due_date": stmt.due_date, "period_label": stmt.period_label,
        "lines": [{"description": ln.get("description", ""), "amount": str(ln.get("amount", "0.00"))}
                  for ln in (stmt.lines or [])],
        "subtotal": _money(stmt.subtotal), "vat": _money(stmt.vat), "total": _money(stmt.total),
        "methods": [{"label": m.label, "details": m.details,
                     "qr_url": f"/api/pay/{token}/qr/{m.id}" if qr.full_path(m.qr_path) else None}
                    for m in methods],
        "proof_submitted": bool(stmt.proof_path),
        "not_official": statements.not_official_line(firm["name"]),
    }


@router.get("/{token}/qr/{method_id}")
async def get_qr(token: str, method_id: uuid.UUID, db: AsyncSession = Depends(get_db)):
    stmt = await find_statement(db, token)
    if stmt is None:
        raise _error(status.HTTP_404_NOT_FOUND, NOT_VALID)
    method = (await db.execute(select(AAPaymentMethod).where(
        AAPaymentMethod.id == method_id, AAPaymentMethod.enterprise_id == stmt.enterprise_id))).scalar_one_or_none()
    full = qr.full_path(method.qr_path) if method else None
    if full is None or not full.is_file():
        raise _error(status.HTTP_404_NOT_FOUND, "No QR image")
    return FileResponse(full, media_type="image/png", headers=NO_STORE)


# --- proof of payment ---------------------------------------------------------------------------------------

def clean_proof(data: bytes) -> tuple[bytes, str]:
    """``(bytes to keep, extension)`` for an uploaded proof, judged by content (never the name or declared type).

    Images are decoded and re-saved (EXIF and other metadata dropped; JPEG q85, PNG stays PNG); a PDF is kept as
    uploaded after refusing encrypted files and more than ``max_pdf_pages`` pages. ValueError carries a message
    that is safe to show.
    """
    if data[:5] == b"%PDF-":
        try:
            with fitz.open(stream=data, filetype="pdf") as doc:
                if doc.needs_pass or doc.is_encrypted:
                    raise ValueError("That PDF is password protected. Upload it without the password.")
                pages = len(doc)
        except ValueError:
            raise
        except Exception as exc:
            raise ValueError("That file couldn't be opened as a PDF.") from exc
        if pages < 1:
            raise ValueError("That file couldn't be opened as a PDF.")
        if pages > settings.max_pdf_pages:
            raise ValueError(f"That PDF has too many pages (at most {settings.max_pdf_pages}).")
        return data, "pdf"
    try:
        with Image.open(io.BytesIO(data)) as img:
            if img.format not in ("PNG", "JPEG", "MPO"):
                raise ValueError("Upload a screenshot (PNG or JPG) or a PDF.")
            if img.width * img.height > MAX_PROOF_PIXELS:
                raise ValueError("That image is too large.")
            fmt = "PNG" if img.format == "PNG" else "JPEG"  # MPO (phone cameras): the first frame, as JPEG
            with image_decode_slot(img.width * img.height):
                img = ImageOps.exif_transpose(img)
                if max(img.size) > MAX_PROOF_SIDE:
                    img.thumbnail((MAX_PROOF_SIDE, MAX_PROOF_SIDE), Image.Resampling.LANCZOS)
                out = io.BytesIO()
                if fmt == "PNG":
                    img = img.convert("RGBA" if img.mode in ("RGBA", "LA", "P") else "RGB")
                    img.save(out, "PNG", optimize=True)
                    return out.getvalue(), "png"
                img.convert("RGB").save(out, "JPEG", quality=85, optimize=True)
                return out.getvalue(), "jpg"
    except ValueError:
        raise
    except Exception as exc:  # truncated / corrupt files, Pillow's DecompressionBombError
        raise ValueError("That file couldn't be read as an image or PDF.") from exc


def proof_relative_path(firm_id: uuid.UUID, statement_id: uuid.UUID, ext: str) -> str:
    return f"billing/{uuid.UUID(str(firm_id))}/{uuid.UUID(str(statement_id))}/proof.{ext}"


def _write_proof(rel: str, data: bytes) -> Path:
    full = Path(settings.accounting_root) / rel
    if not is_stored_path_safe(str(full)):
        raise ValueError("Unsafe proof path")
    full.parent.mkdir(parents=True, exist_ok=True)
    tmp = full.with_suffix(".tmp")
    tmp.write_bytes(data)
    tmp.replace(full)
    return full


@router.post("/{token}/proof")
async def upload_proof(token: str, file: UploadFile = File(...), db: AsyncSession = Depends(get_db)):
    if settings.environment == "production" and not settings.accounting_dir:
        raise _error(status.HTTP_503_SERVICE_UNAVAILABLE, "Uploads aren't available right now.")
    if await find_statement(db, token) is None:
        raise _error(status.HTTP_404_NOT_FOUND, NOT_VALID)
    if not pay_token_limiter.check_and_record(token):
        raise _error(status.HTTP_429_TOO_MANY_REQUESTS, "Too many attempts. Please try again later.",
                     **{"Retry-After": "3600"})
    data = await file.read(MAX_PROOF_BYTES + 1)
    if not data:
        raise _error(status.HTTP_400_BAD_REQUEST, "That file is empty.")
    if len(data) > MAX_PROOF_BYTES:
        raise _error(status.HTTP_413_CONTENT_TOO_LARGE, "That file is over 10 MB.")
    try:
        kept, ext = await asyncio.to_thread(clean_proof, data)
    except ValueError as exc:
        raise _error(status.HTTP_400_BAD_REQUEST, str(exc)) from None

    stmt = await find_statement(db, token, lock=True)  # row lock: one proof at a time per statement
    if stmt is None:
        raise _error(status.HTTP_404_NOT_FOUND, NOT_VALID)
    if stmt.status == "void":
        raise _error(status.HTTP_409_CONFLICT, "This statement was cancelled.")
    if stmt.status == "paid":
        raise _error(status.HTTP_409_CONFLICT, "This statement is already paid.")
    if stmt.proof_path is not None or stmt.status == "proof_received":
        raise _error(status.HTTP_409_CONFLICT, "We already have your proof of payment.")

    stmt_id = stmt.id  # read before any rollback expires the row
    rel = proof_relative_path(stmt.enterprise_id, stmt_id, ext)
    now = datetime.now(timezone.utc)
    full: Path | None = None
    try:
        full = await asyncio.to_thread(_write_proof, rel, kept)
        stmt.proof_path, stmt.proof_at, stmt.status = rel, now, "proof_received"
        thread = await statements._thread(db, stmt)
        if thread is not None:
            db.add(AAMailMessage(
                id=uuid.uuid4(), enterprise_id=stmt.enterprise_id, thread_id=thread.id, direction="in",
                status="received", subject=f"Payment proof for {stmt.number}"[:300], body_text=PROOF_MESSAGE,
                sender_ok=True, ingest_state="none"))
            thread.last_message_at, thread.last_direction = now, "in"
            if thread.status == "closed":
                thread.status = "open"
        audit.record(db, ent=stmt.enterprise_id, company_id=stmt.company_id, user=None, entity="billing_statement",
                     entity_id=stmt.id, action="proof", before={"status": "sent"},
                     after={"status": "proof_received", "proof_at": now.isoformat()},
                     label=f"Billing statement {stmt.number}: proof of payment uploaded")
        await db.commit()
    except Exception:
        await db.rollback()
        if full is not None:
            await asyncio.to_thread(full.unlink, True)
        logger.exception("pay_proof_failed statement=%s", stmt_id)
        raise _error(status.HTTP_500_INTERNAL_SERVER_ERROR, "We couldn't save your proof. Please try again.") from None
    return {"ok": True, "status": "proof_received"}
