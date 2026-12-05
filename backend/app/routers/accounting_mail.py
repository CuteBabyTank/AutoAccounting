"""Client email: send to a company, list threads, read one, close / reopen it."""

import asyncio
import logging
import shutil
import uuid
from pathlib import Path
from datetime import datetime, timezone
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Query, status
from pydantic import BaseModel, Field
from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth.security import mail_firm_limiter, mail_send_limiter
from app.config import settings
from app.dependencies import get_current_user, get_db
from app.models.accounting import AACompany, AADocument, AAMailMessage, AAMailRead, AAMailThread
from app.models.user import User
from app.routers.accounting_scope import company_or_404, scope_for
from app.services import email_service, features
from app.services.accounting import assignment, audit, pipeline, upload_ingest
from app.services.accounting.mail import compose, ingest
from app.services.accounting.mail.handles import address, ensure_handle
from app.services.accounting.mail.parse import ParsedPart
from app.services.accounting.storage import UploadRejected, is_stored_path_safe, mail_thread_dir, upload_dir

router = APIRouter()
logger = logging.getLogger(__name__)

LIMIT_MESSAGE = "You've reached the email limit for now. Try again later."
EMAIL_OFF = "Email isn't set up yet."
_PAGE_MAX = 50


class MailRef(BaseModel):
    document_id: uuid.UUID
    page: int = Field(ge=1, le=10000)


class MailSendIn(BaseModel):
    to: str | None = Field(default=None, max_length=320)
    cc: list[str] = Field(default_factory=list, max_length=5)
    subject: str = Field(min_length=1, max_length=200)
    body: str = Field(min_length=1, max_length=20000)
    thread_id: uuid.UUID | None = None
    refs: list[MailRef] = Field(default_factory=list, max_length=10)


class FileThreadIn(BaseModel):
    company_id: uuid.UUID


class StatusIn(BaseModel):
    status: Literal["open", "closed"]


def _local(user: User | None) -> str:
    if user is None:
        return ""
    return user.nickname or (user.email or "").split("@")[0]


def _firm_display(owner: User | None) -> str:
    if owner is None:
        return "Your accountant"
    name = (owner.organization_name or "").strip() or (owner.email or "").split("@")[0]
    return " ".join(name.replace('"', "").split()) or "Your accountant"


def _preview(text: str) -> str:
    return " ".join((text or "").split())[:140]


def message_out(m: AAMailMessage, sent_by_name: str = "") -> dict:
    return {
        "id": m.id, "direction": m.direction, "status": m.status, "from_addr": m.from_addr,
        "to_addrs": m.to_addrs or [], "cc_addrs": m.cc_addrs or [], "body_text": m.body_text,
        "quoted_text": m.quoted_text, "sender_ok": m.sender_ok, "attachments": m.attachments or [],
        "ingest_state": m.ingest_state, "hold_reason": m.hold_reason, "upload_id": m.upload_id,
        "created_at": m.created_at, "sent_by_name": sent_by_name,
    }


def is_unread(thread: AAMailThread, last_read_at: datetime | None) -> bool:
    return thread.last_direction == "in" and (last_read_at is None or thread.last_message_at > last_read_at)


def thread_row(thread: AAMailThread, company_name: str | None, preview: str, unread: bool) -> dict:
    return {
        "id": thread.id, "company_id": thread.company_id, "company_name": company_name or "",
        "subject": thread.subject, "status": thread.status, "kind": thread.kind,
        "last_message_at": thread.last_message_at, "last_direction": thread.last_direction,
        "unread": unread, "preview": preview,
    }


async def _read_times(db: AsyncSession, user: User, ids: list[uuid.UUID]) -> dict[uuid.UUID, datetime]:
    if not ids:
        return {}
    rows = (await db.execute(select(AAMailRead.thread_id, AAMailRead.last_read_at).where(
        AAMailRead.user_id == user.id, AAMailRead.thread_id.in_(ids)))).all()
    return {r[0]: r[1] for r in rows}


async def _previews(db: AsyncSession, ent: uuid.UUID, ids: list[uuid.UUID]) -> dict[uuid.UUID, str]:
    if not ids:
        return {}
    latest = (select(AAMailMessage.thread_id, func.max(AAMailMessage.created_at).label("at"))
              .where(AAMailMessage.enterprise_id == ent, AAMailMessage.thread_id.in_(ids))
              .group_by(AAMailMessage.thread_id).subquery())
    rows = (await db.execute(select(AAMailMessage.thread_id, AAMailMessage.body_text).join(
        latest, (AAMailMessage.thread_id == latest.c.thread_id) & (AAMailMessage.created_at == latest.c.at)
    ).where(AAMailMessage.enterprise_id == ent))).all()
    return {r[0]: _preview(r[1]) for r in rows}


async def _company_names(db: AsyncSession, ent: uuid.UUID, ids: set[uuid.UUID]) -> dict[uuid.UUID, str]:
    if not ids:
        return {}
    rows = (await db.execute(select(AACompany.id, AACompany.registered_name).where(
        AACompany.enterprise_id == ent, AACompany.id.in_(ids)))).all()
    return {r[0]: r[1] for r in rows}


async def _thread_or_404(db: AsyncSession, ent: uuid.UUID, thread_id: uuid.UUID) -> AAMailThread:
    thread = (await db.execute(select(AAMailThread).where(
        AAMailThread.id == thread_id, AAMailThread.enterprise_id == ent))).scalar_one_or_none()
    if thread is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Conversation not found")
    return thread


async def _thread_out(db: AsyncSession, user: User, ent: uuid.UUID, thread: AAMailThread, *,
                      unread: bool) -> dict:
    msgs = (await db.execute(select(AAMailMessage).where(
        AAMailMessage.enterprise_id == ent, AAMailMessage.thread_id == thread.id
    ).order_by(AAMailMessage.created_at))).scalars().all()
    sender_ids = {m.sent_by for m in msgs if m.sent_by}
    names: dict[uuid.UUID, str] = {}
    if sender_ids:
        users = (await db.execute(select(User).where(User.id.in_(sender_ids)))).scalars().all()
        names = {u.id: _local(u) for u in users}
    cname = (await _company_names(db, ent, {thread.company_id} if thread.company_id else set())).get(
        thread.company_id, "")
    preview = _preview(msgs[-1].body_text) if msgs else ""
    row = thread_row(thread, cname, preview, unread)
    row["messages"] = [message_out(m, names.get(m.sent_by, "")) for m in msgs]
    return row


async def _ref_labels(db: AsyncSession, ent: uuid.UUID, company_id: uuid.UUID, refs: list[MailRef]) -> list[dict]:
    """Label each referenced document (type, party, date). A foreign or missing document is a 404."""
    ids = {r.document_id for r in refs}
    if not ids:
        return []
    docs = {d.id: d for d in (await db.execute(select(AADocument).where(
        AADocument.enterprise_id == ent, AADocument.company_id == company_id, AADocument.id.in_(ids)
    ))).scalars().all()}
    out = []
    for r in refs:
        d = docs.get(r.document_id)
        if d is None:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "Document not found")
        party = d.seller_name if d.client_role == "buyer" else d.buyer_name
        label = " ".join(p for p in ((d.doc_type or d.category or "document").replace("_", " ").title(),
                                     party or d.seller_name or d.buyer_name or "",
                                     d.doc_date.isoformat() if d.doc_date else "") if p)
        out.append({"document_id": str(d.id), "page": r.page, "label": label.replace("\r", " ").replace("\n", " ")})
    return out


@router.post("/companies/{company_id}/mail")
async def send_mail(company_id: uuid.UUID, body: MailSendIn, user: User = Depends(get_current_user),
                    db: AsyncSession = Depends(get_db)):
    ent = scope_for(user)
    if not email_service.ready():
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, EMAIL_OFF)
    company = await company_or_404(db, ent, company_id)
    to = compose.valid_address(body.to or "") if (body.to or "").strip() else compose.valid_address(company.email)
    if to is None:
        raise HTTPException(status.HTTP_400_BAD_REQUEST,
                            "Add an email address for this client." if not (body.to or "").strip()
                            and not company.email else "That email address doesn't look right.")
    cc = []
    for raw_cc in body.cc:
        addr = compose.valid_address(raw_cc)
        if addr is None:
            raise HTTPException(status.HTTP_400_BAD_REQUEST, "One of the Cc addresses doesn't look right.")
        if addr != to and addr not in cc:
            cc.append(addr)
    if "\r" in body.subject or "\n" in body.subject:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "The subject must be one line.")
    labels = await _ref_labels(db, ent, company_id, body.refs)
    thread = None
    if body.thread_id is not None:
        thread = await _thread_or_404(db, ent, body.thread_id)
        if thread.company_id != company_id:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "Conversation not found")
    handle = await ensure_handle(db, ent)
    owner = (await db.execute(select(User).where(User.id == ent))).scalar_one_or_none()
    now = datetime.now(timezone.utc)
    thread_id = thread.id if thread is not None else uuid.uuid4()
    code = thread.reply_code if thread is not None else compose.new_reply_code()
    references: list[str] = []
    if thread is not None:
        prior = (await db.execute(select(AAMailMessage.message_id_hdr).where(
            AAMailMessage.enterprise_id == ent, AAMailMessage.thread_id == thread.id,
            AAMailMessage.status == "sent", AAMailMessage.message_id_hdr.is_not(None)
        ).order_by(AAMailMessage.created_at))).scalars().all()
        references = [h for h in prior if h][-20:]
    message_id = uuid.uuid4().hex
    text = body.body + (f"\n\nAbout:\n{compose.ref_lines(labels)}" if labels else "")
    try:
        raw = compose.build_message(
            firm_name=_firm_display(owner), handle=handle, code=code, to=to, cc=cc,
            subject=body.subject, body=text, message_id=message_id,
            in_reply_to=references[-1] if references else None, references=references)
    except ValueError:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "That message can't be sent as written.") from None
    # Limits count recipients, not messages; both must have room before either is used.
    n = 1 + len(cc)
    if (mail_send_limiter.remaining(str(user.id)) < n or mail_firm_limiter.remaining(str(ent)) < n
            or not mail_send_limiter.check_and_record_n(str(user.id), n)):
        raise HTTPException(status.HTTP_429_TOO_MANY_REQUESTS, LIMIT_MESSAGE)
    if not mail_firm_limiter.check_and_record_n(str(ent), n):
        raise HTTPException(status.HTTP_429_TOO_MANY_REQUESTS, LIMIT_MESSAGE)
    if thread is None:
        thread = AAMailThread(
            id=thread_id, enterprise_id=ent, company_id=company_id, kind="message", subject=body.subject,
            reply_code=code, status="open", created_by=user.id, last_message_at=now, last_direction="out")
        db.add(thread)
        await db.flush()
    hdr = f"<{message_id}@{settings.mail_domain}>"
    msg = AAMailMessage(
        enterprise_id=ent, thread_id=thread.id, direction="out", status="sent",
        from_addr=address(handle), to_addrs=[to], cc_addrs=cc, subject=body.subject, body_text=text,
        message_id_hdr=hdr, in_reply_to=references[-1] if references else None, sent_by=user.id, refs=labels)
    try:
        await email_service.send_raw(raw, to=[to, *cc])
    except (email_service.EmailSendError, RuntimeError) as exc:
        msg.status = "failed"
        msg.error_code = str(exc).rsplit("code=", 1)[-1][:40] if "code=" in str(exc) else "send_failed"
        logger.warning("mail_send_failed thread=%s code=%s", thread.id, msg.error_code)
    db.add(msg)
    if msg.status == "sent":
        thread.last_message_at, thread.last_direction = now, "out"
        if thread.status == "closed":
            thread.status = "open"
    await db.flush()
    audit.record(db, ent=ent, company_id=company_id, user=user, entity="mail_message", entity_id=msg.id,
                 action="send", before=None, after={"thread": str(thread.id), "to_count": 1 + len(cc)},
                 label="Email to client")
    await db.commit()
    return await _thread_out(db, user, ent, thread, unread=False)


@router.get("/mail/threads")
async def list_threads(company_id: uuid.UUID | None = None,
                       box: Literal["all", "unread", "unmatched", "closed"] = "all",
                       offset: int = Query(0, ge=0), limit: int = Query(25, ge=1, le=_PAGE_MAX),
                       user: User = Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    ent = scope_for(user)
    where = [AAMailThread.enterprise_id == ent]
    if company_id is not None:
        await company_or_404(db, ent, company_id)
        where.append(AAMailThread.company_id == company_id)
    where.append(AAMailThread.status == ("closed" if box == "closed" else "open"))
    if box == "unmatched":
        where.append(AAMailThread.company_id.is_(None))
    if box == "unread":
        read = (select(AAMailRead.last_read_at).where(
            AAMailRead.thread_id == AAMailThread.id, AAMailRead.user_id == user.id).scalar_subquery())
        where += [AAMailThread.last_direction == "in",
                  (read.is_(None)) | (AAMailThread.last_message_at > read)]
    total = (await db.execute(select(func.count()).select_from(AAMailThread).where(*where))).scalar_one()
    threads = (await db.execute(select(AAMailThread).where(*where).order_by(
        AAMailThread.last_message_at.desc()).offset(offset).limit(limit))).scalars().all()
    ids = [t.id for t in threads]
    reads = await _read_times(db, user, ids)
    previews = await _previews(db, ent, ids)
    names = await _company_names(db, ent, {t.company_id for t in threads if t.company_id})
    return {"total": total, "threads": [
        thread_row(t, names.get(t.company_id), previews.get(t.id, ""), is_unread(t, reads.get(t.id)))
        for t in threads]}


@router.get("/mail/threads/{thread_id}")
async def get_thread(thread_id: uuid.UUID, user: User = Depends(get_current_user),
                     db: AsyncSession = Depends(get_db)):
    ent = scope_for(user)
    thread = await _thread_or_404(db, ent, thread_id)
    out = await _thread_out(db, user, ent, thread, unread=False)
    now = datetime.now(timezone.utc)
    await db.execute(pg_insert(AAMailRead).values(
        user_id=user.id, thread_id=thread.id, enterprise_id=ent, last_read_at=now
    ).on_conflict_do_update(index_elements=["user_id", "thread_id"], set_={"last_read_at": now}))
    await db.commit()
    return out


@router.post("/mail/threads/{thread_id}/status")
async def set_status(thread_id: uuid.UUID, body: StatusIn, user: User = Depends(get_current_user),
                     db: AsyncSession = Depends(get_db)):
    ent = scope_for(user)
    thread = await _thread_or_404(db, ent, thread_id)
    before = audit.snapshot(thread, ["status"])
    thread.status = body.status
    audit.record(db, ent=ent, company_id=thread.company_id, user=user, entity="mail_thread",
                 entity_id=thread.id, action="status", before=before, after=audit.snapshot(thread, ["status"]),
                 label="Conversation status")
    await db.commit()
    return {"id": thread.id, "status": thread.status}


def _held_with_path(entries: list[dict] | None, folder: Path) -> list[int]:
    """Indexes of attachments that are held and have a saved file inside this message's own folder."""
    base = folder.resolve()
    out = []
    for i, e in enumerate(entries or []):
        if e.get("state") != "held" or not e.get("path"):
            continue
        full = (Path(settings.accounting_root) / str(e["path"])).resolve()
        if full.is_relative_to(base) and is_stored_path_safe(str(full)):
            out.append(i)
    return out


def _read_held(paths: list[Path]) -> list[bytes]:
    return [p.read_bytes() for p in paths]


@router.post("/mail/threads/{thread_id}/company")
async def file_thread(thread_id: uuid.UUID, body: FileThreadIn, user: User = Depends(get_current_user),
                      db: AsyncSession = Depends(get_db)):
    """File an unmatched conversation under one of the firm's live companies (once)."""
    ent = scope_for(user)
    await _thread_or_404(db, ent, thread_id)
    thread = await ingest.lock_thread(db, ent, thread_id)  # mail row first, then the firm, then the company
    if thread is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Conversation not found")
    if thread.company_id is not None:
        raise HTTPException(status.HTTP_409_CONFLICT, "This conversation is already filed under a company.")
    await assignment.lock_firm(db, ent)
    company = (await db.execute(select(AACompany).where(
        AACompany.id == body.company_id, AACompany.enterprise_id == ent,
    ).with_for_update().execution_options(populate_existing=True))).scalar_one_or_none()
    if company is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Company not found")
    if company.archived_at is not None:
        raise HTTPException(status.HTTP_409_CONFLICT, "That company is archived. Restore it first.")
    thread.company_id = company.id
    msgs = (await db.execute(select(AAMailMessage.id, AAMailMessage.attachments).where(
        AAMailMessage.enterprise_id == ent, AAMailMessage.thread_id == thread.id,
        AAMailMessage.ingest_state == "held"))).all()
    held = sum(len(_held_with_path(a, mail_thread_dir(ent, thread.id) / str(mid))) for mid, a in msgs)
    audit.record(db, ent=ent, company_id=company.id, user=user, entity="mail_thread", entity_id=thread.id,
                 action="file", before={"company_id": None}, after={"company_id": str(company.id)},
                 label="Conversation filed under a company")
    await db.commit()
    return {"held_files": held}


@router.post("/mail/messages/{message_id}/add-files")
async def add_files(message_id: uuid.UUID, user: User = Depends(get_current_user),
                    db: AsyncSession = Depends(get_db)):
    """Send a message's held attachments to the document reader, as the caller's upload."""
    ent = scope_for(user)
    await features.require_area(db, user, "upload")
    owner = (await db.execute(select(User).where(User.id == ent))).scalar_one_or_none()
    if owner is None or await ingest.firm_mail_off(db, owner):
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, "Email and uploads are switched off for now.")
    msg = await ingest.lock_message(db, ent, message_id)  # mail row first (the order the receiver uses)
    if msg is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Message not found")
    if msg.direction != "in" or msg.ingest_state != "held":
        raise HTTPException(status.HTTP_409_CONFLICT, "This message has no held files.")
    thread = await ingest.load_thread(db, ent, msg.thread_id)
    if thread is None or thread.company_id is None:
        raise HTTPException(status.HTTP_409_CONFLICT, "File this conversation under a company first.")
    company = await ingest.load_company(db, ent, thread.company_id)
    if company is None or company.archived_at is not None:
        raise HTTPException(status.HTTP_409_CONFLICT, "That company is archived. Restore it first.")
    entries = [dict(e) for e in (msg.attachments or [])]
    idx = _held_with_path(entries, mail_thread_dir(ent, msg.thread_id) / str(msg.id))
    lost = [entries[i].get("name", "") for i, e in enumerate(entries) if e.get("state") == "held" and i not in idx]
    if not idx:
        raise HTTPException(status.HTTP_409_CONFLICT, "The saved files for this message are no longer available.")
    upload_ingest.upload_gate(user, len(idx))
    root = Path(settings.accounting_root)
    try:
        datas = await asyncio.to_thread(_read_held, [root / str(entries[i]["path"]) for i in idx])
    except OSError:
        raise HTTPException(status.HTTP_409_CONFLICT,
                            "The saved files for this message are no longer available.") from None
    names = ingest.upload_names([(i, ParsedPart(entries[i]["name"], entries[i].get("type", ""), b"")) for i in idx])
    upload_id, fresh = None, 0
    try:
        upload_id, fresh, rejected = await ingest.ingest_skipping_bad(
            db, firm_id=ent, company=company, uploaded_by=user.id, owner=owner, actor=user,
            names=names, datas=datas)
        for n, i in enumerate(idx):
            if n in rejected:
                entries[i].update(state="skipped", reason=rejected[n])
            else:
                entries[i]["state"] = "added"
        before = audit.snapshot(msg, ["ingest_state", "hold_reason"])
        msg.attachments = entries
        msg.upload_id = upload_id
        msg.ingest_state = "added" if upload_id is not None else "none"
        msg.hold_reason = ""
        audit.record(db, ent=ent, company_id=company.id, user=user, entity="mail_message", entity_id=msg.id,
                     action="add_files", before=before, after=audit.snapshot(msg, ["ingest_state", "hold_reason"]),
                     label="Held email files added")
        await db.commit()
    except upload_ingest.CompanyArchived:
        await db.rollback()
        raise HTTPException(status.HTTP_409_CONFLICT, "That company is archived. Restore it first.") from None
    except upload_ingest.BudgetExceeded as exc:
        await db.rollback()
        raise HTTPException(status.HTTP_409_CONFLICT, str(exc)) from None
    except UploadRejected as exc:
        await db.rollback()
        raise HTTPException(status.HTTP_409_CONFLICT, str(exc)) from None
    except HTTPException:
        raise
    except Exception:
        await db.rollback()
        if upload_id is not None:
            await asyncio.to_thread(shutil.rmtree, upload_dir(upload_id), True)
        raise
    if upload_id is not None and fresh:
        pipeline.start_extraction(upload_id, str(user.id), ent)
    return {"ingest_state": msg.ingest_state, "upload_id": upload_id, "added": len(idx) - len(rejected),
            "skipped": [entries[i]["name"] for n, i in enumerate(idx) if n in rejected], "lost": lost}
