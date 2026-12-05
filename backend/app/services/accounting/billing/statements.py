"""Billing statements: lines and totals (pure), numbering, creating a draft, and sending it to the client.

Totals are always recomputed here from the lines; nothing a browser computes is trusted. Numbers come from the
firm settings row under its row lock (lock order: firm settings row, then statement rows). Sending goes through
the shared mail outbox, so the per-person and per-firm recipient limits apply to statements too.
"""

import asyncio
import logging
import secrets
import uuid
from datetime import date, datetime, timezone
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from zoneinfo import ZoneInfo

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.models.accounting import (
    AABillingStatement, AACompany, AAFirmSettings, AAMailThread, AAPaymentMethod, AAPayToken,
)
from app.models.user import User
from app.services.accounting import audit
from app.services.accounting.billing import pdf
from app.services.accounting.compute.billing_schedule import expand
from app.services.accounting.mail import compose, outbox

logger = logging.getLogger(__name__)

MANILA = ZoneInfo("Asia/Manila")
CENT = Decimal("0.01")
VAT_RATE = Decimal("0.12")
MAX_LINES = 20
MAX_DESCRIPTION = 200
MIN_AMOUNT = Decimal("0.01")
MAX_AMOUNT = Decimal("99999999.99")
CURRENCY = pdf.CURRENCY
STATUSES = ("draft", "sent", "proof_received", "paid", "void")
_MONTHS = ("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")
AUDIT_FIELDS = ("number", "status", "issue_date", "due_date", "period_label", "total", "sent_at", "thread_id",
           "send_error", "paid_at", "paid_note", "voided_at")


def today() -> date:
    return datetime.now(MANILA).date()


def not_official_line(firm_name: str) -> str:
    return (f"This is not an official receipt or sales invoice. {firm_name} will issue its BIR official receipt / "
            "invoice separately.")


def money(value: Decimal) -> str:
    return f"{CURRENCY}{value:,.2f}"


def long_date(d: date) -> str:
    return f"{_MONTHS[d.month - 1]} {d.day}, {d.year}"


def _amount(raw) -> Decimal:
    if isinstance(raw, bool) or raw is None:
        raise ValueError("Each line needs an amount.")
    try:
        value = Decimal(str(raw).replace(",", "").strip())
    except (InvalidOperation, ValueError):
        raise ValueError("Each amount must be a number.") from None
    if not value.is_finite():
        raise ValueError("Each amount must be a number.")
    value = value.quantize(CENT, ROUND_HALF_UP)
    if not MIN_AMOUNT <= value <= MAX_AMOUNT:
        raise ValueError("Each amount must be between 0.01 and 99,999,999.99.")
    return value


def clean_lines(lines: list[dict]) -> list[dict]:
    """1 to 20 lines of {description (1..200 chars, stripped), amount (Decimal, 0.01..99,999,999.99)}."""
    if not isinstance(lines, list) or not lines:
        raise ValueError("Add at least one line.")
    if len(lines) > MAX_LINES:
        raise ValueError(f"A statement can have at most {MAX_LINES} lines.")
    out = []
    for line in lines:
        if not isinstance(line, dict):
            raise ValueError("Each line needs a description and an amount.")
        description = " ".join(str(line.get("description") or "").split())
        if not description:
            raise ValueError("Each line needs a description.")
        if len(description) > MAX_DESCRIPTION:
            raise ValueError(f"Keep each description under {MAX_DESCRIPTION + 1} characters.")
        out.append({"description": description, "amount": _amount(line.get("amount"))})
    return out


def lines_json(lines: list[dict]) -> list[dict]:
    """Cleaned lines as stored in JSONB (amounts as "8000.00" strings)."""
    return [{"description": line["description"], "amount": f"{Decimal(line['amount']):.2f}"} for line in lines]


def totals(lines: list[dict], add_vat: bool) -> tuple[Decimal, Decimal, Decimal]:
    subtotal = sum((Decimal(str(line["amount"])) for line in lines), Decimal("0")).quantize(CENT, ROUND_HALF_UP)
    vat = (subtotal * VAT_RATE).quantize(CENT, ROUND_HALF_UP) if add_vat else Decimal("0.00")
    return subtotal, vat, subtotal + vat


def format_number(prefix: str, n: int) -> str:
    return f"{prefix}{n:04d}"


async def settings_row(db: AsyncSession, ent: uuid.UUID, *, lock: bool = False) -> AAFirmSettings:
    """The firm's settings row (created with defaults when missing), optionally row-locked."""
    await db.execute(pg_insert(AAFirmSettings).values(id=uuid.uuid4(), enterprise_id=ent).on_conflict_do_nothing(
        index_elements=["enterprise_id"]))
    q = select(AAFirmSettings).where(AAFirmSettings.enterprise_id == ent)
    if lock:
        q = q.with_for_update().execution_options(populate_existing=True)
    return (await db.execute(q)).scalar_one()


async def next_number(db: AsyncSession, ent: uuid.UUID) -> str:
    """The firm's next statement number, allocated under the firm settings row lock."""
    row = await settings_row(db, ent, lock=True)
    n = row.next_statement_no
    row.next_statement_no = n + 1
    return format_number(row.statement_prefix, n)


async def create(db: AsyncSession, *, ent: uuid.UUID, company: AACompany, lines: list[dict], add_vat: bool,
                 issue_date: date, due_date: date, period_label: str, schedule_id: uuid.UUID | None = None,
                 created_by: User | None = None) -> AABillingStatement:
    """A new draft with its own number and Pay Now token (plus the token's directory row). The caller commits."""
    if company.enterprise_id != ent:
        raise ValueError("Company not found")
    if company.archived_at is not None:
        raise ValueError("That client is archived. Restore it first.")
    if due_date < issue_date:
        raise ValueError("The due date can't be before the statement date.")
    cleaned = clean_lines([{**line, "description": expand(str(line.get("description") or ""), period_label)}
                           for line in lines])
    subtotal, vat, total = totals(cleaned, add_vat)
    number = await next_number(db, ent)
    stmt = AABillingStatement(
        id=uuid.uuid4(), enterprise_id=ent, company_id=company.id, schedule_id=schedule_id, number=number,
        status="draft", issue_date=issue_date, due_date=due_date, period_label=period_label[:120],
        lines=lines_json(cleaned), subtotal=subtotal, vat=vat, total=total, pay_token=secrets.token_urlsafe(32),
        created_by=created_by.id if created_by else None)
    db.add(stmt)
    await db.flush()
    db.add(AAPayToken(token=stmt.pay_token, enterprise_id=ent, statement_id=stmt.id))
    audit.record(db, ent=ent, company_id=company.id, user=created_by, entity="billing_statement",
                 entity_id=stmt.id, action="create", before=None, after=audit.snapshot(stmt, AUDIT_FIELDS),
                 label=f"Billing statement {number}")
    return stmt


async def firm_details(db: AsyncSession, ent: uuid.UUID) -> dict:
    """The firm's name / address / TIN for statements (name defaults to the owner's organisation name)."""
    row = await settings_row(db, ent)
    owner = (await db.execute(select(User).where(User.id == ent))).scalar_one_or_none()
    name = (row.billing_name or "").strip() or outbox.firm_display(owner)
    return {"name": name, "address": row.billing_address or "", "tin": row.billing_tin or ""}


async def payment_methods(db: AsyncSession, ent: uuid.UUID) -> list[dict]:
    rows = (await db.execute(select(AAPaymentMethod).where(AAPaymentMethod.enterprise_id == ent).order_by(
        AAPaymentMethod.position, AAPaymentMethod.created_at))).scalars().all()
    return [{"label": m.label, "details": m.details, "qr_path": m.qr_path} for m in rows]


def company_details(company: AACompany) -> dict:
    tin = company.tin or ""
    if len(tin) == 9:
        tin = f"{tin[:3]}-{tin[3:6]}-{tin[6:]}-{(company.branch_code or '000')[:3]}"
    return {"name": company.registered_name, "address": company.address or "", "tin": tin}


async def _company(db: AsyncSession, stmt: AABillingStatement) -> AACompany | None:
    return (await db.execute(select(AACompany).where(
        AACompany.id == stmt.company_id, AACompany.enterprise_id == stmt.enterprise_id))).scalar_one_or_none()


async def _thread(db: AsyncSession, stmt: AABillingStatement) -> AAMailThread | None:
    if stmt.thread_id is None:
        return None
    return (await db.execute(select(AAMailThread).where(
        AAMailThread.id == stmt.thread_id, AAMailThread.enterprise_id == stmt.enterprise_id,
        AAMailThread.company_id == stmt.company_id))).scalar_one_or_none()


async def render(db: AsyncSession, stmt: AABillingStatement, company: AACompany | None = None) -> bytes:
    company = company or await _company(db, stmt)
    if company is None:
        raise ValueError("Company not found")
    firm = await firm_details(db, stmt.enterprise_id)
    methods = await payment_methods(db, stmt.enterprise_id)
    return await asyncio.to_thread(pdf.render_statement, stmt, firm, company_details(company), methods)


def email_body(stmt: AABillingStatement, firm_name: str, company_name: str) -> str:
    return (f"Hello {company_name},\n\n"
            f"Please find attached billing statement {stmt.number} for {stmt.period_label}.\n\n"
            f"Amount due: {money(stmt.total)}\n"
            f"Due date: {long_date(stmt.due_date)}\n\n"
            f"Pay Now: {settings.public_app_url}/pay/{stmt.pay_token}\n"
            "You can see how to pay and upload your proof of payment there.\n\n"
            f"Thank you,\n{firm_name}\n\n"
            f"{not_official_line(firm_name)}")


async def send(db: AsyncSession, stmt: AABillingStatement, *, user: User | None) -> None:
    """Email a draft to its client with the PDF attached. A provider failure keeps it a draft with ``send_error``.

    Raises ValueError (not a draft, no client email, client archived) or outbox.OutboxError (email off, limits).
    The caller holds the statement row lock and commits.
    """
    if stmt.status != "draft":
        raise ValueError("Only a draft can be sent.")
    company = await _company(db, stmt)
    if company is None:
        raise ValueError("Company not found")
    if company.archived_at is not None:
        raise ValueError("That client is archived. Restore it first.")
    to = compose.valid_address(company.email or "")
    if to is None:
        raise ValueError("Add a valid email address for this client first.")
    firm = await firm_details(db, stmt.enterprise_id)
    methods = await payment_methods(db, stmt.enterprise_id)
    data = await asyncio.to_thread(pdf.render_statement, stmt, firm, company_details(company), methods)
    before = audit.snapshot(stmt, AUDIT_FIELDS)
    thread, msg = await outbox.send_to_company(
        db, ent=stmt.enterprise_id, company=company, user=user, to=to, cc=[],
        subject=f"Billing statement {stmt.number} · {stmt.period_label}",
        body=email_body(stmt, firm["name"], company.registered_name), thread=await _thread(db, stmt),
        kind="statement", attachments=[(f"{stmt.number}.pdf", "application/pdf", data)],
        audit_label=f"Billing statement {stmt.number} emailed")
    stmt.thread_id = thread.id
    if msg.status == "sent":
        stmt.status, stmt.sent_at, stmt.send_error = "sent", datetime.now(timezone.utc), ""
    else:
        stmt.send_error = f"The email didn't go out ({msg.error_code or 'send failed'}). Try again later."
        logger.warning("billing_send_failed statement=%s", stmt.id)
    audit.record(db, ent=stmt.enterprise_id, company_id=stmt.company_id, user=user, entity="billing_statement",
                 entity_id=stmt.id, action="send", before=before, after=audit.snapshot(stmt, AUDIT_FIELDS),
                 label=f"Billing statement {stmt.number}")
