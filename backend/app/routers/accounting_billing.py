"""Billing: statements (draft, send, mark paid, void), schedules, the firm's billing settings and payment methods.

Every route is for firm owners and managers (``guard``) who also have the ``billing`` area (``feature_gate``
via ``features.ROUTES``). Totals are recomputed on the server. Lock order: firm settings row, then statement rows.
"""

import asyncio
import logging
import re
import uuid
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from typing import Literal

from fastapi import APIRouter, Depends, File, Form, HTTPException, Query, Response, UploadFile, status
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field
from sqlalchemy import case, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.dependencies import get_current_user, get_db
from app.models.accounting import AABillingSchedule, AABillingStatement, AACompany, AAPaymentMethod
from app.models.user import User
from app.routers.accounting_scope import MANAGER_ROLES, company_or_404, scope_for
from app.services import email_service, features
from app.services.accounting import audit
from app.services.accounting.billing import qr, statements, tick
from app.services.accounting.compute import billing_schedule as sched
from app.services.accounting.mail import compose, outbox
from app.services.accounting.mail.handles import ensure_handle
from app.services.accounting.storage import is_stored_path_safe

router = APIRouter()
logger = logging.getLogger(__name__)

_PAGE_MAX = 50
_SEND_READY_MAX = 100
_METHODS_MAX = 10
_PREFIX = re.compile(r"[A-Z0-9-]{1,10}")
_OPEN = ("sent", "proof_received")
_SCHEDULE_FIELDS = ("lines", "add_vat", "frequency", "anchor_date", "end_kind", "end_date", "end_count", "due_days",
                    "auto_send", "active", "next_run_on", "occurrence_offset")
_SETTINGS_FIELDS = ("billing_name", "billing_address", "billing_tin", "statement_prefix", "default_due_days")
_METHOD_FIELDS = ("label", "details", "position", "qr_path")
NOT_ALLOWED = "Only firm owners and managers can use billing."


def guard(user: User) -> uuid.UUID:
    """The caller's firm; 403 unless they are an owner or manager (the ``billing`` area is checked by the gate)."""
    ent = scope_for(user)
    if user.role not in MANAGER_ROLES:
        raise HTTPException(status.HTTP_403_FORBIDDEN, NOT_ALLOWED)
    return ent


def prefix_problem(prefix: str) -> str | None:
    if not _PREFIX.fullmatch(prefix or ""):
        return "Use up to 10 capital letters, digits or dashes for the number prefix."
    return None


def is_overdue(stmt, today: date) -> bool:
    return stmt.status in _OPEN and stmt.due_date < today


def blocked_reason(schedule, company) -> str | None:
    """Why a schedule makes nothing right now, or None."""
    if company is None or company.archived_at is not None:
        return "Client archived"
    if compose.valid_address(company.email or "") is None:
        return "No client email"
    if not schedule.active:
        return "Paused"
    return None


def _money(value) -> str:
    return f"{Decimal(str(value)):.2f}"


def _bad(exc: Exception) -> HTTPException:
    return HTTPException(status.HTTP_400_BAD_REQUEST, str(exc))


async def _names(db: AsyncSession, ent: uuid.UUID, ids: set[uuid.UUID]) -> dict[uuid.UUID, AACompany]:
    if not ids:
        return {}
    rows = (await db.execute(select(AACompany).where(AACompany.enterprise_id == ent, AACompany.id.in_(ids))))
    return {c.id: c for c in rows.scalars().all()}


# --- Statements ----------------------------------------------------------------------------------------------

class LineIn(BaseModel):
    description: str = Field(max_length=400)
    amount: Decimal


class StatementIn(BaseModel):
    company_id: uuid.UUID
    lines: list[LineIn] = Field(max_length=50)
    add_vat: bool = False
    issue_date: date | None = None
    due_days: int | None = Field(default=None, ge=0, le=120)


class PaidIn(BaseModel):
    paid_on: date
    note: str = Field(default="", max_length=500)


def proof_name(s: AABillingStatement) -> str | None:
    """The download name of the client's proof of payment, with the stored file's own extension."""
    if not s.proof_path:
        return None
    suffix = Path(s.proof_path).suffix.lower()
    return f"{s.number}-proof{suffix if suffix in _PROOF_TYPES else ''}"


def statement_row(s: AABillingStatement, company_name: str, today: date) -> dict:
    return {
        "id": s.id, "number": s.number, "company_id": s.company_id, "company_name": company_name,
        "schedule_id": s.schedule_id, "status": s.status, "issue_date": s.issue_date, "due_date": s.due_date,
        "period_label": s.period_label, "subtotal": _money(s.subtotal), "vat": _money(s.vat),
        "total": _money(s.total), "sent_at": s.sent_at, "paid_at": s.paid_at, "send_error": s.send_error,
        "thread_id": s.thread_id, "has_proof": bool(s.proof_path), "overdue": is_overdue(s, today),
        "sending": statements.send_state(s), "proof_name": proof_name(s),
    }


def statement_detail(s: AABillingStatement, company_name: str, today: date) -> dict:
    return statement_row(s, company_name, today) | {
        "lines": s.lines or [], "paid_note": s.paid_note, "proof_at": s.proof_at, "voided_at": s.voided_at,
        "created_at": s.created_at, "pay_url": f"{settings.public_app_url}/pay/{s.pay_token}",
    }


async def _statement(db: AsyncSession, ent: uuid.UUID, statement_id: uuid.UUID, *,
                     lock: bool = False) -> AABillingStatement:
    q = select(AABillingStatement).where(AABillingStatement.id == statement_id,
                                         AABillingStatement.enterprise_id == ent)
    if lock:
        q = q.with_for_update().execution_options(populate_existing=True)
    stmt = (await db.execute(q)).scalar_one_or_none()
    if stmt is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Statement not found")
    return stmt


async def _detail(db: AsyncSession, ent: uuid.UUID, stmt: AABillingStatement) -> dict:
    company = (await _names(db, ent, {stmt.company_id})).get(stmt.company_id)
    return statement_detail(stmt, company.registered_name if company else "", statements.today())


@router.get("/billing/statements")
async def list_statements(status_filter: Literal["draft", "sent", "proof_received", "paid", "void", "overdue"]
                          | None = Query(default=None, alias="status"),
                          company_id: uuid.UUID | None = None, offset: int = Query(0, ge=0),
                          limit: int = Query(25, ge=1, le=_PAGE_MAX),
                          user: User = Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    ent = guard(user)
    await tick.lazy(db, ent)
    today = statements.today()
    base = [AABillingStatement.enterprise_id == ent]
    if company_id is not None:
        await company_or_404(db, ent, company_id)
        base.append(AABillingStatement.company_id == company_id)
    is_open = AABillingStatement.status.in_(_OPEN)
    late = is_open & (AABillingStatement.due_date < today)
    unpaid, overdue = (await db.execute(select(
        func.coalesce(func.sum(case((is_open, AABillingStatement.total), else_=0)), 0),
        func.coalesce(func.sum(case((late, AABillingStatement.total), else_=0)), 0),
    ).where(*base))).one()
    where = list(base)
    if status_filter == "overdue":
        where.append(late)
    elif status_filter is not None:
        where.append(AABillingStatement.status == status_filter)
    total = (await db.execute(select(func.count()).select_from(AABillingStatement).where(*where))).scalar_one()
    rows = (await db.execute(select(AABillingStatement).where(*where).order_by(
        AABillingStatement.issue_date.desc(), AABillingStatement.created_at.desc()
    ).offset(offset).limit(limit))).scalars().all()
    companies = await _names(db, ent, {s.company_id for s in rows})
    ready = min(len(await statements.sendable_drafts(db, ent)), _SEND_READY_MAX)
    return {"total": total, "unpaid_total": _money(unpaid), "overdue_total": _money(overdue), "ready_count": ready,
            "statements": [
        statement_row(s, companies[s.company_id].registered_name if s.company_id in companies else "", today)
        for s in rows]}


@router.post("/billing/statements")
async def create_statement(body: StatementIn, user: User = Depends(get_current_user),
                           db: AsyncSession = Depends(get_db)):
    ent = guard(user)
    company = await company_or_404(db, ent, body.company_id)
    if company.archived_at is not None:
        raise HTTPException(status.HTTP_409_CONFLICT, "That client is archived. Restore it first.")
    today = statements.today()
    issue = body.issue_date or today
    if not today - timedelta(days=366) <= issue <= today + timedelta(days=366):
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "Pick a statement date within a year of today.")
    due_days = body.due_days
    if due_days is None:
        due_days = (await statements.settings_row(db, ent)).default_due_days
    try:
        stmt = await statements.create(
            db, ent=ent, company=company, lines=[line.model_dump(mode="json") for line in body.lines],
            add_vat=body.add_vat, issue_date=issue, due_date=issue + timedelta(days=due_days),
            period_label=sched.period_label("monthly", issue), created_by=user)
    except ValueError as exc:
        raise _bad(exc) from None
    await db.commit()
    return statement_detail(stmt, company.registered_name, today)


@router.get("/billing/statements/{statement_id}")
async def get_statement(statement_id: uuid.UUID, user: User = Depends(get_current_user),
                        db: AsyncSession = Depends(get_db)):
    ent = guard(user)
    return await _detail(db, ent, await _statement(db, ent, statement_id))


@router.get("/billing/statements/{statement_id}/pdf")
async def statement_pdf(statement_id: uuid.UUID, preview: bool = False, user: User = Depends(get_current_user),
                        db: AsyncSession = Depends(get_db)):
    ent = guard(user)
    stmt = await _statement(db, ent, statement_id)
    try:
        data = await statements.render(db, stmt)
    except ValueError as exc:
        raise HTTPException(status.HTTP_404_NOT_FOUND, str(exc)) from None
    disposition = "inline" if preview else "attachment"
    return Response(content=data, media_type="application/pdf", headers={
        "Content-Disposition": f'{disposition}; filename="{stmt.number}.pdf"', "Cache-Control": "private, no-store"})


async def _send_one(db: AsyncSession, ent: uuid.UUID, statement_id: uuid.UUID, user: User, *,
                    again: bool = False) -> AABillingStatement:
    """Send one draft (statements.send commits before the provider call). Returns the re-locked statement."""
    stmt = await _statement(db, ent, statement_id, lock=True)
    try:
        await statements.send(db, stmt, user=user, again=again)
    except ValueError as exc:
        raise HTTPException(status.HTTP_409_CONFLICT, str(exc)) from None
    except outbox.OutboxError as exc:
        raise HTTPException(exc.status, exc.message) from None
    return stmt


async def _mail_ready(db: AsyncSession, ent: uuid.UUID, user: User) -> None:
    """Sending needs the mail area too (503 when switched off, 403 when the person has no access) and email set up
    (503). Makes the firm's address first, so its firm lock comes before any statement lock."""
    await features.require_area(db, user, "mail")
    if not email_service.ready():
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, outbox.EMAIL_OFF)
    try:
        await ensure_handle(db, ent)
    except ValueError:
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, "Email isn't set up for this firm yet.") from None


@router.post("/billing/statements/send-ready")
async def send_ready(user: User = Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    """Send every draft a send would accept (``statements.sendable_drafts``: not mid-send, client live with an
    email), one at a time; one failure doesn't stop the rest."""
    ent = guard(user)
    await _mail_ready(db, ent, user)
    await db.commit()
    ids = [sid for sid, _ in await statements.sendable_drafts(db, ent)][:_SEND_READY_MAX]
    sent = failed = 0
    for sid in ids:
        try:
            stmt = await _send_one(db, ent, sid, user)
            await db.commit()
        except Exception as exc:   # one bad statement never stops the rest
            await db.rollback()
            if not isinstance(exc, HTTPException):
                logger.warning("billing_send_ready_error statement=%s error=%s", sid, type(exc).__name__)
            failed += 1
            continue
        if stmt.status == "sent":
            sent += 1
        else:
            failed += 1
    logger.info("billing_send_ready firm=%s sent=%d failed=%d", ent, sent, failed)
    return {"sent": sent, "failed": failed}


@router.post("/billing/statements/{statement_id}/send")
async def send_statement(statement_id: uuid.UUID, again: bool = False, user: User = Depends(get_current_user),
                         db: AsyncSession = Depends(get_db)):
    """Send a draft. ``again`` is a person's explicit "Send again" for a statement whose earlier send may have
    gone out (still "sending" after outbox.SENDING_STALE); nothing automatic ever passes it."""
    ent = guard(user)
    await _mail_ready(db, ent, user)
    stmt = await _send_one(db, ent, statement_id, user, again=again)
    await db.commit()
    return await _detail(db, ent, stmt)


@router.post("/billing/statements/{statement_id}/paid")
async def mark_paid(statement_id: uuid.UUID, body: PaidIn, user: User = Depends(get_current_user),
                    db: AsyncSession = Depends(get_db)):
    ent = guard(user)
    stmt = await _statement(db, ent, statement_id, lock=True)
    if stmt.status not in _OPEN:
        raise HTTPException(status.HTTP_409_CONFLICT, "Only a sent statement can be marked paid.")
    if body.paid_on > statements.today() or body.paid_on < date(2000, 1, 1):
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "The payment date can't be in the future.")
    before = audit.snapshot(stmt, statements.AUDIT_FIELDS)
    stmt.status, stmt.paid_at, stmt.paid_note = "paid", body.paid_on, body.note.strip()
    audit.record(db, ent=ent, company_id=stmt.company_id, user=user, entity="billing_statement", entity_id=stmt.id,
                 action="paid", before=before, after=audit.snapshot(stmt, statements.AUDIT_FIELDS),
                 label=f"Billing statement {stmt.number}")
    await db.commit()
    return await _detail(db, ent, stmt)


@router.post("/billing/statements/{statement_id}/void")
async def void_statement(statement_id: uuid.UUID, user: User = Depends(get_current_user),
                         db: AsyncSession = Depends(get_db)):
    ent = guard(user)
    stmt = await _statement(db, ent, statement_id, lock=True)
    if stmt.status not in ("draft", "sent"):
        raise HTTPException(status.HTTP_409_CONFLICT, "Only a draft or sent statement can be voided.")
    before = audit.snapshot(stmt, statements.AUDIT_FIELDS)
    stmt.status, stmt.voided_at = "void", datetime.now(timezone.utc)
    audit.record(db, ent=ent, company_id=stmt.company_id, user=user, entity="billing_statement", entity_id=stmt.id,
                 action="void", before=before, after=audit.snapshot(stmt, statements.AUDIT_FIELDS),
                 label=f"Billing statement {stmt.number}")
    await db.commit()
    return await _detail(db, ent, stmt)


_PROOF_TYPES = {".pdf": "application/pdf", ".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg"}


@router.get("/billing/statements/{statement_id}/proof")
async def statement_proof(statement_id: uuid.UUID, user: User = Depends(get_current_user),
                          db: AsyncSession = Depends(get_db)):
    ent = guard(user)
    stmt = await _statement(db, ent, statement_id)
    full = Path(settings.accounting_root) / stmt.proof_path if stmt.proof_path else None
    if full is None or not is_stored_path_safe(str(full)) or not full.is_file():
        raise HTTPException(status.HTTP_404_NOT_FOUND, "No proof of payment yet")
    media = _PROOF_TYPES.get(full.suffix.lower(), "application/octet-stream")
    return FileResponse(full, media_type=media, filename=f"{stmt.number}-proof{full.suffix.lower()}",
                        headers={"Cache-Control": "private, no-store"})


# --- Schedules -----------------------------------------------------------------------------------------------

class ScheduleIn(BaseModel):
    company_id: uuid.UUID
    lines: list[LineIn] = Field(max_length=50)
    add_vat: bool = False
    frequency: Literal["weekly", "biweekly", "monthly", "quarterly", "yearly"] = "monthly"
    anchor_date: date
    end_kind: Literal["never", "date", "count"] = "never"
    end_date: date | None = None
    end_count: int | None = None
    due_days: int | None = Field(default=None, ge=0, le=120)
    auto_send: bool = True


class SchedulePatch(BaseModel):
    lines: list[LineIn] | None = Field(default=None, max_length=50)
    add_vat: bool | None = None
    frequency: Literal["weekly", "biweekly", "monthly", "quarterly", "yearly"] | None = None
    anchor_date: date | None = None
    end_kind: Literal["never", "date", "count"] | None = None
    end_date: date | None = None
    end_count: int | None = None
    due_days: int | None = Field(default=None, ge=0, le=120)
    auto_send: bool | None = None
    active: bool | None = None


def _rule(s: AABillingSchedule) -> sched.Rule:
    return sched.Rule(s.frequency, s.anchor_date, s.end_kind, s.end_date, s.end_count, s.occurrence_offset or 0)


def _refresh_next_run(s: AABillingSchedule, today: date) -> None:
    upcoming = sched.next_dates(_rule(s), s.created_count, today, 1)
    s.next_run_on = upcoming[0] if upcoming else None


def _check_rule(s: AABillingSchedule) -> None:
    problem = sched.rule_problem(_rule(s))
    if problem:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, problem)
    if s.end_kind != "date":
        s.end_date = None
    if s.end_kind != "count":
        s.end_count = None


def _schedule_lines(lines: list[LineIn]) -> list[dict]:
    try:
        return statements.lines_json(statements.clean_lines([line.model_dump(mode="json") for line in lines]))
    except ValueError as exc:
        raise _bad(exc) from None


def schedule_row(s: AABillingSchedule, company: AACompany | None, today: date,
                 last_issue: date | None = None) -> dict:
    subtotal, vat, total = statements.totals(s.lines or [], s.add_vat)
    return {
        "id": s.id, "company_id": s.company_id, "company_name": company.registered_name if company else "",
        "lines": s.lines or [], "add_vat": s.add_vat, "subtotal": _money(subtotal), "vat": _money(vat),
        "total": _money(total), "frequency": s.frequency, "anchor_date": s.anchor_date, "end_kind": s.end_kind,
        "end_date": s.end_date, "end_count": s.end_count, "due_days": s.due_days, "auto_send": s.auto_send,
        "active": s.active, "created_count": s.created_count, "occurrence_offset": s.occurrence_offset or 0,
        "next_run_on": s.next_run_on, "last_issue_date": last_issue,
        "last_error": s.last_error, "next_dates": sched.next_dates(_rule(s), s.created_count, today, 3),
        "blocked": blocked_reason(s, company),
    }


async def _last_issued(db: AsyncSession, ent: uuid.UUID, schedule_ids: set[uuid.UUID]) -> dict[uuid.UUID, date]:
    """The real last statement date per schedule (any status: void keeps its date), one grouped query."""
    if not schedule_ids:
        return {}
    rows = (await db.execute(
        select(AABillingStatement.schedule_id, func.max(AABillingStatement.issue_date))
        .where(AABillingStatement.enterprise_id == ent, AABillingStatement.schedule_id.in_(schedule_ids))
        .group_by(AABillingStatement.schedule_id))).all()
    return {sid: d for sid, d in rows}


async def _schedule(db: AsyncSession, ent: uuid.UUID, schedule_id: uuid.UUID, *,
                    lock: bool = False) -> AABillingSchedule:
    q = select(AABillingSchedule).where(AABillingSchedule.id == schedule_id, AABillingSchedule.enterprise_id == ent)
    if lock:
        q = q.with_for_update().execution_options(populate_existing=True)
    s = (await db.execute(q)).scalar_one_or_none()
    if s is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Schedule not found")
    return s


def _check_anchor(anchor: date, today: date) -> None:
    if not today - timedelta(days=31) <= anchor <= today + timedelta(days=731):
        raise HTTPException(status.HTTP_400_BAD_REQUEST,
                            "The first statement must be no more than a month ago and within two years.")


@router.get("/billing/schedules")
async def list_schedules(company_id: uuid.UUID | None = None, user: User = Depends(get_current_user),
                         db: AsyncSession = Depends(get_db)):
    ent = guard(user)
    await tick.lazy(db, ent)
    where = [AABillingSchedule.enterprise_id == ent]
    if company_id is not None:
        await company_or_404(db, ent, company_id)
        where.append(AABillingSchedule.company_id == company_id)
    rows = (await db.execute(select(AABillingSchedule).where(*where).order_by(
        AABillingSchedule.created_at))).scalars().all()
    companies = await _names(db, ent, {s.company_id for s in rows})
    today = statements.today()
    last = await _last_issued(db, ent, {s.id for s in rows})
    return {"schedules": [schedule_row(s, companies.get(s.company_id), today, last.get(s.id)) for s in rows]}


@router.post("/billing/schedules")
async def create_schedule(body: ScheduleIn, user: User = Depends(get_current_user),
                          db: AsyncSession = Depends(get_db)):
    ent = guard(user)
    company = await company_or_404(db, ent, body.company_id)
    if company.archived_at is not None:
        raise HTTPException(status.HTTP_409_CONFLICT, "That client is archived. Restore it first.")
    today = statements.today()
    _check_anchor(body.anchor_date, today)
    due_days = body.due_days
    if due_days is None:
        due_days = (await statements.settings_row(db, ent)).default_due_days
    s = AABillingSchedule(
        id=uuid.uuid4(), enterprise_id=ent, company_id=company.id, lines=_schedule_lines(body.lines),
        add_vat=body.add_vat, frequency=body.frequency, anchor_date=body.anchor_date, end_kind=body.end_kind,
        end_date=body.end_date, end_count=body.end_count, due_days=due_days, auto_send=body.auto_send,
        active=True, created_count=0, occurrence_offset=0, last_error="", created_by=user.id)
    _check_rule(s)
    _refresh_next_run(s, today)
    db.add(s)
    await db.flush()
    audit.record(db, ent=ent, company_id=company.id, user=user, entity="billing_schedule", entity_id=s.id,
                 action="create", before=None, after=audit.snapshot(s, _SCHEDULE_FIELDS), label="Billing schedule")
    await db.commit()
    return schedule_row(s, company, today, None)


@router.patch("/billing/schedules/{schedule_id}")
async def update_schedule(schedule_id: uuid.UUID, body: SchedulePatch, user: User = Depends(get_current_user),
                          db: AsyncSession = Depends(get_db)):
    ent = guard(user)
    s = await _schedule(db, ent, schedule_id, lock=True)
    before = audit.snapshot(s, _SCHEDULE_FIELDS)
    old_rule, was_active = _rule(s), s.active
    sent = body.model_fields_set
    today = statements.today()
    if "lines" in sent and body.lines is not None:
        s.lines = _schedule_lines(body.lines)
    for field in ("add_vat", "frequency", "end_kind", "due_days", "auto_send", "active"):
        if field in sent and getattr(body, field) is not None:
            setattr(s, field, getattr(body, field))
    for field in ("end_date", "end_count"):
        if field in sent:
            setattr(s, field, getattr(body, field))
    if "anchor_date" in sent and body.anchor_date is not None and body.anchor_date != s.anchor_date:
        _check_anchor(body.anchor_date, today)
        s.anchor_date = body.anchor_date
    _check_rule(s)
    last_issued = (await _last_issued(db, ent, {s.id})).get(s.id)
    s.occurrence_offset = sched.edited_offset(old_rule, _rule(s), s.created_count, was_active, s.active, today,
                                              last_issued)
    _refresh_next_run(s, today)
    if s.active:
        s.last_error = ""
    company = (await _names(db, ent, {s.company_id})).get(s.company_id)
    audit.record(db, ent=ent, company_id=s.company_id, user=user, entity="billing_schedule", entity_id=s.id,
                 action="update", before=before, after=audit.snapshot(s, _SCHEDULE_FIELDS), label="Billing schedule")
    await db.commit()
    return schedule_row(s, company, today, last_issued)


@router.delete("/billing/schedules/{schedule_id}")
async def delete_schedule(schedule_id: uuid.UUID, user: User = Depends(get_current_user),
                          db: AsyncSession = Depends(get_db)):
    ent = guard(user)
    s = await _schedule(db, ent, schedule_id, lock=True)
    if s.created_count > 0:
        raise HTTPException(status.HTTP_409_CONFLICT, "Pause it instead")
    audit.record(db, ent=ent, company_id=s.company_id, user=user, entity="billing_schedule", entity_id=s.id,
                 action="delete", before=audit.snapshot(s, _SCHEDULE_FIELDS), after=None, label="Billing schedule")
    await db.delete(s)
    await db.commit()
    return {"ok": True}


# --- Settings ------------------------------------------------------------------------------------------------

class BillingSettingsIn(BaseModel):
    billing_name: str | None = Field(default=None, max_length=200)
    billing_address: str | None = Field(default=None, max_length=500)
    billing_tin: str | None = Field(default=None, max_length=30)
    statement_prefix: str | None = Field(default=None, max_length=10)
    default_due_days: int | None = Field(default=None, ge=0, le=120)


async def _settings_out(db: AsyncSession, ent: uuid.UUID, row) -> dict:
    owner = (await db.execute(select(User).where(User.id == ent))).scalar_one_or_none()
    return {
        "billing_name": row.billing_name, "billing_address": row.billing_address, "billing_tin": row.billing_tin,
        "statement_prefix": row.statement_prefix, "next_statement_no": row.next_statement_no,
        "next_number": statements.format_number(row.statement_prefix, row.next_statement_no),
        "default_due_days": row.default_due_days, "default_name": outbox.firm_display(owner),
    }


@router.get("/billing/settings")
async def get_settings(user: User = Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    ent = guard(user)
    row = await statements.settings_row(db, ent)
    out = await _settings_out(db, ent, row)
    await db.commit()   # keeps the row the read may have created
    return out


@router.put("/billing/settings")
async def put_settings(body: BillingSettingsIn, user: User = Depends(get_current_user),
                       db: AsyncSession = Depends(get_db)):
    ent = guard(user)
    if body.statement_prefix is not None and (problem := prefix_problem(body.statement_prefix)):
        raise HTTPException(status.HTTP_400_BAD_REQUEST, problem)
    row = await statements.settings_row(db, ent, lock=True)
    before = audit.snapshot(row, _SETTINGS_FIELDS)
    for field in ("billing_name", "billing_address", "billing_tin"):
        value = getattr(body, field)
        if value is not None:
            setattr(row, field, value.strip() if field == "billing_address" else " ".join(value.split()))
    if body.statement_prefix is not None:
        row.statement_prefix = body.statement_prefix
    if body.default_due_days is not None:
        row.default_due_days = body.default_due_days
    audit.record(db, ent=ent, company_id=None, user=user, entity="billing_settings", entity_id=ent,
                 action="update", before=before, after=audit.snapshot(row, _SETTINGS_FIELDS), label="Billing settings")
    await db.commit()
    return await _settings_out(db, ent, row)


# --- Payment methods -----------------------------------------------------------------------------------------

def method_row(m: AAPaymentMethod) -> dict:
    return {"id": m.id, "label": m.label, "details": m.details, "position": m.position, "has_qr": bool(m.qr_path),
            "created_at": m.created_at}


async def _method(db: AsyncSession, ent: uuid.UUID, method_id: uuid.UUID, *, lock: bool = False) -> AAPaymentMethod:
    q = select(AAPaymentMethod).where(AAPaymentMethod.id == method_id, AAPaymentMethod.enterprise_id == ent)
    if lock:
        q = q.with_for_update().execution_options(populate_existing=True)
    m = (await db.execute(q)).scalar_one_or_none()
    if m is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Payment method not found")
    return m


async def _qr_png(upload: UploadFile) -> bytes:
    data = await upload.read(qr.MAX_UPLOAD_BYTES + 1)
    try:
        return await asyncio.to_thread(qr.reencode, data)
    except ValueError as exc:
        raise _bad(exc) from None


def _label(value: str) -> str:
    label = " ".join(value.split())
    if not label:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "Give this payment method a name.")
    return label


@router.get("/billing/payment-methods")
async def list_methods(user: User = Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    ent = guard(user)
    rows = (await db.execute(select(AAPaymentMethod).where(AAPaymentMethod.enterprise_id == ent).order_by(
        AAPaymentMethod.position, AAPaymentMethod.created_at))).scalars().all()
    return {"methods": [method_row(m) for m in rows]}


@router.post("/billing/payment-methods")
async def create_method(label: str = Form(..., max_length=80), details: str = Form("", max_length=500),
                        qr_image: UploadFile | None = File(default=None),
                        user: User = Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    ent = guard(user)
    clean_label = _label(label)
    png = await _qr_png(qr_image) if qr_image is not None and qr_image.filename else None
    await statements.settings_row(db, ent, lock=True)   # serialises the count check per firm
    count, top = (await db.execute(select(func.count(), func.coalesce(func.max(AAPaymentMethod.position), -1)).where(
        AAPaymentMethod.enterprise_id == ent))).one()
    if count >= _METHODS_MAX:
        raise HTTPException(status.HTTP_409_CONFLICT, f"You can keep up to {_METHODS_MAX} payment methods.")
    m = AAPaymentMethod(id=uuid.uuid4(), enterprise_id=ent, label=clean_label, details=details.strip(),
                        position=top + 1)
    if png is not None:
        m.qr_path = await asyncio.to_thread(qr.write, ent, m.id, png)
    db.add(m)
    await db.flush()
    audit.record(db, ent=ent, company_id=None, user=user, entity="payment_method", entity_id=m.id, action="create",
                 before=None, after=audit.snapshot(m, _METHOD_FIELDS), label=clean_label)
    await db.commit()
    return method_row(m)


@router.patch("/billing/payment-methods/{method_id}")
async def update_method(method_id: uuid.UUID, label: str | None = Form(default=None, max_length=80),
                        details: str | None = Form(default=None, max_length=500),
                        position: int | None = Form(default=None, ge=0, le=1000),
                        remove_qr: bool = Form(default=False), qr_image: UploadFile | None = File(default=None),
                        user: User = Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    ent = guard(user)
    png = await _qr_png(qr_image) if qr_image is not None and qr_image.filename else None
    m = await _method(db, ent, method_id, lock=True)
    before = audit.snapshot(m, _METHOD_FIELDS)
    if label is not None:
        m.label = _label(label)
    if details is not None:
        m.details = details.strip()
    if position is not None:
        m.position = position
    old_qr = m.qr_path
    if png is not None:
        m.qr_path = await asyncio.to_thread(qr.write, ent, m.id, png)
    elif remove_qr:
        m.qr_path = None
    audit.record(db, ent=ent, company_id=None, user=user, entity="payment_method", entity_id=m.id, action="update",
                 before=before, after=audit.snapshot(m, _METHOD_FIELDS) | (
                     {"qr_changed": True} if png is not None else {}), label=m.label)
    await db.commit()
    if old_qr and m.qr_path is None:
        await asyncio.to_thread(qr.remove, old_qr)
    return method_row(m)


@router.delete("/billing/payment-methods/{method_id}")
async def delete_method(method_id: uuid.UUID, user: User = Depends(get_current_user),
                        db: AsyncSession = Depends(get_db)):
    ent = guard(user)
    m = await _method(db, ent, method_id, lock=True)
    old_qr = m.qr_path
    audit.record(db, ent=ent, company_id=None, user=user, entity="payment_method", entity_id=m.id, action="delete",
                 before=audit.snapshot(m, _METHOD_FIELDS), after=None, label=m.label)
    await db.delete(m)
    await db.commit()
    if old_qr:
        await asyncio.to_thread(qr.remove, old_qr)
    return {"ok": True}


@router.get("/billing/payment-methods/{method_id}/qr")
async def method_qr(method_id: uuid.UUID, user: User = Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    ent = guard(user)
    m = await _method(db, ent, method_id)
    full = qr.full_path(m.qr_path)
    if full is None or not full.is_file():
        raise HTTPException(status.HTTP_404_NOT_FOUND, "No QR image")
    return FileResponse(full, media_type="image/png", headers={"Cache-Control": "private, no-store"})
