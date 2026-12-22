"""Receiving a client's email: keep it in its firm's thread and send its attachments to the document reader.

The firm comes from the handle in the envelope recipient, read from the global handle directory before any user
is bound. Everything after that runs bound to that firm's owner (RLS), and every query also names the firm.

Order matters for not losing mail: the message row and its ``.eml`` are committed first; only then are the
attachments filed. A message whose files are being filed has ``ingest_state="reading"``; if the process dies
there, the sender's retry (the Worker answers non-2xx, so Email Routing retries) finds the message and finishes
the job. If filing raises, the files are kept under the message's folder and held (``hold_reason="error"``).
"""

import asyncio
import logging
import shutil
import uuid
from datetime import datetime, timezone
from io import BytesIO
from pathlib import Path

from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.datastructures import UploadFile

from app.auth.security import inbound_firm_limiter
from app.config import settings
from app.database import async_session
from app.models.accounting import AACompany, AAMailMessage, AAMailThread
from app.models.user import User, UserRole
from app.services import features, memberships
from app.services.plans import allowance
from app.services.accounting import audit, pipeline, upload_ingest
from app.services.accounting.mail import compose
from app.services.accounting.mail.handles import RESERVED, firm_for_handle
from app.services.accounting.mail.parse import ParsedMail, ParsedPart, classify_part, parse, safe_filename
from app.services.accounting.mail.routing import (
    Route, ThreadHit, _our_message_id, route, sender_ok, split_local,
)
from app.services.accounting.storage import (
    ALLOWED_EXTS, UploadRejected, is_stored_path_safe, mail_thread_dir, upload_dir,
)

logger = logging.getLogger(__name__)

HOLD_REASONS = ("off", "sender", "budget", "plan_lapsed", "pages_used", "archived", "unmatched", "rate", "error")
READING = "reading"  # files are being filed; a retried delivery finishes the job
TOO_MANY = "Too many files in one email. Ask the client to send the rest separately."
_MAX_REFS = 50  # Message-IDs looked up per email (In-Reply-To + the newest References)
_MAX_ADDRS = 50
_EXT_FOR_TYPE = {"application/pdf": ".pdf", "image/jpeg": ".jpg", "image/jpg": ".jpg", "image/png": ".png"}


# --- Pure helpers -------------------------------------------------------------------------------------------

def plan_parts(parts: list[ParsedPart]) -> tuple[list[dict], list[tuple[int, ParsedPart]]]:
    """Attachment entries to show (silent skips left out) and the readable parts as ``(entry index, part)``."""
    entries: list[dict] = []
    readable: list[tuple[int, ParsedPart]] = []
    for part in parts:
        kind, reason = classify_part(part)
        if kind == "skip_silent":
            continue
        entry = {"name": safe_filename(part.filename), "size": len(part.data),
                 "type": (part.content_type or "")[:100]}
        if kind == "skip":
            entry.update(state="skipped", reason=reason)
        elif len(readable) >= settings.max_batch_size:
            entry.update(state="skipped", reason=TOO_MANY)
        else:
            readable.append((len(entries), part))
        entries.append(entry)
    return entries, readable


def upload_names(readable: list[tuple[int, ParsedPart]]) -> list[str]:
    """Names the reader files get: safe, with an extension it accepts, and distinct within the email."""
    names: list[str] = []
    for _, part in readable:
        name = safe_filename(part.filename)
        stem, dot, ext = name.rpartition(".")
        if not dot or f".{ext.lower()}" not in ALLOWED_EXTS:
            name += _EXT_FOR_TYPE.get((part.content_type or "").lower(), "")
        base, n = name, 2
        while name in names:
            stem, dot, ext = base.rpartition(".")
            name = f"{stem} ({n}).{ext}" if dot else f"{base} ({n})"
            n += 1
        names.append(name)
    return names


def hold_reason_for(*, firm_off: bool, has_company: bool, sender_is_ok: bool, archived: bool,
                    rate_ok: bool) -> str | None:
    """Why files can't be read automatically (the budget is checked last, separately); None = read them."""
    if firm_off:
        return "off"
    if not has_company:
        return "unmatched"
    if not sender_is_ok:
        return "sender"
    if archived:
        return "archived"
    if not rate_ok:
        return "rate"
    return None


def candidate_message_ids(parsed: ParsedMail) -> list[str]:
    """Our own Message-IDs this email refers to (lowercased), In-Reply-To first, then References newest first."""
    out: list[str] = []
    for ref in [parsed.in_reply_to, *reversed(parsed.references or [])]:
        mid = _our_message_id(ref or "")
        if mid and mid not in out:
            out.append(mid)
        if len(out) >= _MAX_REFS:
            break
    return out


def known_senders(rows) -> set[str]:
    """Addresses this thread already trusts: whoever we sent to or copied, and senders accepted before.

    ``rows`` are ``(direction, status, from_addr, to_addrs, cc_addrs, sender_ok)`` of the thread's messages."""
    out: set[str] = set()
    for direction, status, from_addr, to_addrs, cc_addrs, ok in rows:
        if direction == "out" and status == "sent":
            out.update(str(a).strip().lower() for a in [*(to_addrs or []), *(cc_addrs or [])] if a)
        elif direction == "in" and ok and from_addr:
            out.add(from_addr.strip().lower())
    return out


def owner_inactive(owner: User) -> bool:
    """The firm owner is deactivated, platform-disabled or suspended with the firm."""
    return (not getattr(owner, "is_active", True) or getattr(owner, "platform_disabled_at", None) is not None
            or bool(getattr(owner, "suspended_with_firm", False)))


def _relative(path: Path) -> str:
    return str(path.resolve().relative_to(Path(settings.accounting_root).resolve()))


def _safe(path: Path) -> Path:
    if not is_stored_path_safe(str(path)):
        raise RuntimeError("mail path outside the accounting root")
    return path


def _write(eml: Path | None, raw: bytes, files: list[tuple[Path, bytes]]) -> None:
    if eml is not None:
        eml.parent.mkdir(parents=True, exist_ok=True)
        eml.write_bytes(raw)
    for path, data in files:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)


def _remove(eml: Path | None, folder: Path | None) -> None:
    if eml is not None:
        eml.unlink(missing_ok=True)
    if folder is not None:
        shutil.rmtree(folder, ignore_errors=True)


def _dropped(firm_id: uuid.UUID | None) -> Route:
    logger.info("mail_inbound outcome=drop firm=%s", firm_id)
    return Route(firm_id, None, None, "drop")


# --- Firm-scoped lookups (every one names the firm as well as running under its RLS binding) --------------

async def _thread_by_code(db: AsyncSession, firm_id: uuid.UUID, code: str) -> ThreadHit | None:
    row = (await db.execute(select(AAMailThread.id, AAMailThread.enterprise_id, AAMailThread.company_id).where(
        AAMailThread.reply_code == code, AAMailThread.enterprise_id == firm_id))).first()
    return (row[0], row[1], row[2]) if row else None


async def _threads_by_message_id(db: AsyncSession, firm_id: uuid.UUID, mids: list[str]) -> dict[str, ThreadHit]:
    if not mids:
        return {}
    rows = (await db.execute(
        select(func.lower(AAMailMessage.message_id_hdr), AAMailThread.id, AAMailThread.enterprise_id,
               AAMailThread.company_id)
        .join(AAMailThread, AAMailThread.id == AAMailMessage.thread_id)
        .where(AAMailMessage.enterprise_id == firm_id, AAMailThread.enterprise_id == firm_id,
               func.lower(AAMailMessage.message_id_hdr).in_([m.lower() for m in mids]))
    )).all()
    return {r[0]: (r[1], r[2], r[3]) for r in rows}


async def _companies_by_email(db: AsyncSession, firm_id: uuid.UUID, sender: str) -> list[uuid.UUID]:
    if not sender:
        return []
    return list((await db.execute(select(AACompany.id).where(
        AACompany.enterprise_id == firm_id, AACompany.archived_at.is_(None),
        func.lower(func.trim(AACompany.email)) == sender))).scalars().all())


async def lookups(db: AsyncSession, firm_id: uuid.UUID, code: str | None, parsed: ParsedMail):
    """Everything ``route`` may ask, fetched up front: (thread by code, threads by Message-ID, sender's companies)."""
    code_hit = await _thread_by_code(db, firm_id, code) if code else None
    by_mid = await _threads_by_message_id(db, firm_id, candidate_message_ids(parsed))
    companies = await _companies_by_email(db, firm_id, (parsed.from_addr or "").strip().lower())
    return code_hit, by_mid, companies


async def existing_message(db: AsyncSession, firm_id: uuid.UUID, hdr: str) -> AAMailMessage | None:
    return (await db.execute(select(AAMailMessage).where(
        AAMailMessage.enterprise_id == firm_id, AAMailMessage.message_id_hdr == hdr))).scalar_one_or_none()


async def lock_message(db: AsyncSession, firm_id: uuid.UUID, message_id: uuid.UUID) -> AAMailMessage | None:
    return (await db.execute(select(AAMailMessage).where(
        AAMailMessage.id == message_id, AAMailMessage.enterprise_id == firm_id,
    ).with_for_update().execution_options(populate_existing=True))).scalar_one_or_none()


async def lock_thread(db: AsyncSession, firm_id: uuid.UUID, thread_id: uuid.UUID) -> AAMailThread | None:
    return (await db.execute(select(AAMailThread).where(
        AAMailThread.id == thread_id, AAMailThread.enterprise_id == firm_id,
    ).with_for_update().execution_options(populate_existing=True))).scalar_one_or_none()


async def load_thread(db: AsyncSession, firm_id: uuid.UUID, thread_id: uuid.UUID) -> AAMailThread | None:
    return (await db.execute(select(AAMailThread).where(
        AAMailThread.id == thread_id, AAMailThread.enterprise_id == firm_id))).scalar_one_or_none()


async def load_company(db: AsyncSession, firm_id: uuid.UUID, company_id: uuid.UUID | None) -> AACompany | None:
    if company_id is None:
        return None
    return (await db.execute(select(AACompany).where(
        AACompany.id == company_id, AACompany.enterprise_id == firm_id))).scalar_one_or_none()


async def thread_senders(db: AsyncSession, firm_id: uuid.UUID, thread_id: uuid.UUID) -> set[str]:
    rows = (await db.execute(select(
        AAMailMessage.direction, AAMailMessage.status, AAMailMessage.from_addr, AAMailMessage.to_addrs,
        AAMailMessage.cc_addrs, AAMailMessage.sender_ok,
    ).where(AAMailMessage.enterprise_id == firm_id, AAMailMessage.thread_id == thread_id))).all()
    return known_senders(rows)


async def firm_mail_off(db: AsyncSession, owner: User) -> bool:
    """Mail or uploads are switched off for the firm (platform switch or firm override, as ``feature_gate`` reads
    it) or its owner is inactive. The message is still kept; only automatic reading stops."""
    if owner_inactive(owner):
        return True
    if owner.role == UserRole.ADMIN:  # feature_gate lets the platform admin through
        return False
    firm_on = await features.firm_switches(db, owner.id)
    return not (firm_on.get("mail", True) and firm_on.get("upload", True))


# --- Receiving --------------------------------------------------------------------------------------------

async def receive(raw: bytes, parsed: ParsedMail, envelope_to: str) -> Route:
    """File one inbound email. Returns where it went; raises only on real failures (the sender then retries)."""
    parts = split_local(envelope_to, settings.mail_domain)
    if parts is None or parts[0] in RESERVED:
        return _dropped(None)
    handle, code = parts
    async with async_session() as db:
        firm_id = await firm_for_handle(db, handle)
        if firm_id is None:
            return _dropped(None)
        try:
            owner = await pipeline._bind_job_firm(db, firm_id)
        except ValueError:
            return _dropped(firm_id)
        code_hit, by_mid, companies = await lookups(db, firm_id, code, parsed)
        decided = route(
            envelope_to=envelope_to, parsed=parsed,
            firm_by_handle=lambda h: firm_id if h == handle else None,
            thread_by_code=lambda c: code_hit if c == code else None,
            thread_by_message_id=lambda m: by_mid.get(m.lower()),
            companies_by_email=lambda f, e: companies if f == firm_id else [],
        )
        if decided.outcome == "drop":
            return _dropped(firm_id)
        hdr = (parsed.message_id or "")[:998]
        found = await existing_message(db, firm_id, hdr)
        if found is not None:
            logger.info("mail_inbound outcome=duplicate firm=%s message=%s", firm_id, found.id)
            if found.ingest_state == READING:
                # Finish from the stored copy only: a re-post with the same Message-ID could carry other files.
                stored_copy = await _stored_parse(found.eml_path)
                if stored_copy is None:
                    await _hold(db, firm_id, found.id, "error", ParsedMail())
                else:
                    await _file_attachments(db, firm_id, owner, found.id, stored_copy)
            return Route(firm_id, found.thread_id, decided.company_id, decided.outcome)
        stored = await _store(db, firm_id, owner, decided, parsed, raw, hdr)
        if stored is None:  # the same email is being filed by a concurrent delivery
            return decided
        thread_id, message_id, reading = stored
        logger.info("mail_inbound outcome=%s firm=%s message=%s", decided.outcome, firm_id, message_id)
        if reading:
            await _file_attachments(db, firm_id, owner, message_id, parsed)
        return Route(firm_id, thread_id, decided.company_id, decided.outcome)


async def _stored_parse(eml_path: str | None) -> ParsedMail | None:
    """Re-read and parse a message's own ``.eml`` (inside the accounting root only); None when it can't be read."""
    if not eml_path or not is_stored_path_safe(eml_path):
        return None
    try:
        raw = await asyncio.to_thread(Path(eml_path).read_bytes)
    except OSError:
        return None
    return await asyncio.to_thread(parse, raw)


async def _store(db: AsyncSession, firm_id: uuid.UUID, owner: User, decided: Route, parsed: ParsedMail,
                 raw: bytes, hdr: str) -> tuple[uuid.UUID, uuid.UUID, bool] | None:
    """Commit the thread, the message and its ``.eml`` (held files too). Returns (thread, message, files to read)."""
    now = datetime.now(timezone.utc)
    thread = await lock_thread(db, firm_id, decided.thread_id) if decided.outcome == "thread" else None
    existing_thread = thread is not None
    if thread is None:
        thread = AAMailThread(
            id=uuid.uuid4(), enterprise_id=firm_id,
            company_id=decided.company_id if decided.outcome != "unmatched" else None,
            kind="message", subject=(parsed.subject or "")[:300], reply_code=compose.new_reply_code(),
            status="open", created_by=None, last_message_at=now, last_direction="in")
        db.add(thread)
        await db.flush()
    company = await load_company(db, firm_id, thread.company_id)
    trusted = await thread_senders(db, firm_id, thread.id) if existing_thread else set()
    ok = sender_ok(from_addr=parsed.from_addr, dmarc=parsed.dmarc,
                   company_email=(company.email or "") if company else "", known_senders=trusted)
    rate_ok = inbound_firm_limiter.check_and_record(str(firm_id))
    entries, readable = plan_parts(parsed.parts)
    reason = None
    if readable:
        reason = hold_reason_for(firm_off=await firm_mail_off(db, owner), has_company=company is not None,
                                 sender_is_ok=ok,
                                 archived=company is not None and company.archived_at is not None, rate_ok=rate_ok)
        if reason is None and owner.role != UserRole.ADMIN:
            refused = await allowance.refusal(db, owner, owner.id)  # email pages count against the owner's seat
            reason = refused.reason if refused is not None else None

    message_id = uuid.uuid4()
    folder = mail_thread_dir(firm_id, thread.id)
    eml = _safe(folder / f"{message_id}.eml")
    msg_dir = _safe(folder / str(message_id))
    held_files: list[tuple[Path, bytes]] = []
    for index, part in readable:
        if reason is None:
            entries[index]["state"] = READING
        else:
            path = _safe(msg_dir / f"{index}_{entries[index]['name']}")
            entries[index].update(state="held", path=_relative(path))
            held_files.append((path, part.data))
    state = "none" if not readable else (READING if reason is None else "held")

    msg = AAMailMessage(
        id=message_id, enterprise_id=firm_id, thread_id=thread.id, direction="in", status="received",
        from_addr=(parsed.from_addr or "")[:320], to_addrs=[a[:320] for a in parsed.to[:_MAX_ADDRS]],
        cc_addrs=[a[:320] for a in parsed.cc[:_MAX_ADDRS]], subject=(parsed.subject or "")[:300],
        body_text=parsed.body_text or "", quoted_text=parsed.quoted_text or "", message_id_hdr=hdr,
        in_reply_to=(parsed.in_reply_to or "")[:998] or None, sender_ok=ok, attachments=entries,
        ingest_state=state, hold_reason=reason or "", eml_path=str(eml))
    db.add(msg)
    thread.last_message_at, thread.last_direction = now, "in"
    if thread.status == "closed":
        thread.status = "open"
    audit.record(db, ent=firm_id, company_id=thread.company_id, user=None, entity="mail_message",
                 entity_id=message_id, action="receive", before=None, label="Email from client",
                 after={"thread": str(thread.id), "sender_ok": ok, "attachments": len(entries),
                        "ingest_state": state, "hold_reason": reason or ""})
    try:
        await asyncio.to_thread(_write, eml, raw, held_files)
        await db.commit()
    except IntegrityError:
        await db.rollback()
        # Only a duplicate if the other delivery's message is really there; else let the sender retry.
        if await existing_message(db, firm_id, hdr) is None:
            await asyncio.to_thread(_remove, eml, msg_dir)
            raise
        await asyncio.to_thread(_remove, eml, msg_dir)
        return None
    except BaseException:
        await db.rollback()
        await asyncio.to_thread(_remove, eml, msg_dir)
        raise
    return thread.id, message_id, state == READING


async def _file_attachments(db: AsyncSession, firm_id: uuid.UUID, owner: User, message_id: uuid.UUID,
                            parsed: ParsedMail) -> None:
    """Send a ``reading`` message's files to the reader as one upload; on failure keep them held."""
    msg = await lock_message(db, firm_id, message_id)
    if msg is None or msg.ingest_state != READING:
        await db.rollback()  # another delivery finished it
        return
    entries, readable = plan_parts(parsed.parts)
    if [e["name"] for e in entries] != [e.get("name") for e in (msg.attachments or [])]:
        await _hold(db, firm_id, message_id, "error", parsed)
        return
    if await firm_mail_off(db, owner):  # switched off / suspended since the message was stored
        await _hold(db, firm_id, message_id, "off", parsed)
        return
    thread = await load_thread(db, firm_id, msg.thread_id)
    company = await load_company(db, firm_id, thread.company_id if thread else None)
    if company is None:
        await _hold(db, firm_id, message_id, "unmatched", parsed)
        return
    uploaded_by = thread.created_by if thread and await is_firm_member(db, firm_id, thread.created_by) \
        else firm_id
    upload_id, fresh = None, 0
    try:
        upload_id, fresh, rejected = await ingest_skipping_bad(
            db, firm_id=firm_id, company=company, uploaded_by=uploaded_by, owner=owner, actor=None,
            names=upload_names(readable), datas=[p.data for _, p in readable])
        out = [dict(e) for e in msg.attachments]
        for n, (index, _) in enumerate(readable):
            if n in rejected:
                out[index].update(state="skipped", reason=rejected[n])
            else:
                out[index]["state"] = "read"
        msg.attachments = out
        msg.upload_id = upload_id
        msg.ingest_state = "read" if upload_id is not None else "none"
        msg.hold_reason = ""
        await db.commit()
    except upload_ingest.CompanyArchived:
        await _hold(db, firm_id, message_id, "archived", parsed)
        return
    except upload_ingest.BudgetExceeded as exc:
        await _hold(db, firm_id, message_id, exc.reason, parsed)
        return
    except Exception:
        logger.exception("mail_inbound_ingest_failed firm=%s message=%s", firm_id, message_id)
        if upload_id is not None:  # filed but not committed: its copies have no rows
            await asyncio.to_thread(shutil.rmtree, upload_dir(upload_id), True)
        await _hold(db, firm_id, message_id, "error", parsed)
        return
    if upload_id is not None and fresh:
        pipeline.start_extraction(upload_id, str(uploaded_by), firm_id)


async def is_firm_member(db: AsyncSession, firm_id: uuid.UUID, user_id: uuid.UUID | None) -> bool:
    """The firm owner, or someone with a live membership of this firm (a thread's creator may have left)."""
    if user_id is None:
        return False
    if user_id == firm_id:
        return True
    return await memberships.membership_or_none(db, firm_id, user_id) is not None


RELEASED_SOURCE = "email_held"  # held email files a person chose to add: their own upload, on their own seat


async def ingest_skipping_bad(db: AsyncSession, *, firm_id: uuid.UUID, company: AACompany, uploaded_by: uuid.UUID,
                              owner: User, actor: User | None, names: list[str], datas: list[bytes],
                              source: str = "email") -> tuple[uuid.UUID | None, int, dict[int, str]]:
    """File ``datas`` as one upload. A file the reader refuses (encrypted, broken, too many pages) is skipped and
    the rest are still filed; returns ``(upload_id, fresh, {index: reason for the skipped})``. Never commits.
    ``source`` "email" (client mail) counts against the owner's seat; ``RELEASED_SOURCE`` against ``uploaded_by``'s."""
    pending = list(range(len(datas)))
    rejected: dict[int, str] = {}
    upload_id, fresh = None, 0
    while pending:
        files = [UploadFile(file=BytesIO(datas[i]), filename=names[i]) for i in pending]
        try:
            upload_id, fresh = await upload_ingest.ingest_files(
                db, ent=firm_id, company=company, uploaded_by=uploaded_by, files=files,
                shrunk=[False] * len(files), source=source,
                enterprise=None if owner.role == UserRole.ADMIN else owner, actor=actor)
            break
        except UploadRejected as exc:
            bad = next((i for i in pending if str(exc).startswith(f"'{names[i][:255]}'")), None)
            if bad is None:
                raise
            rejected[bad] = str(exc)[:300]
            pending.remove(bad)
    return upload_id, fresh, rejected


async def _hold(db: AsyncSession, firm_id: uuid.UUID, message_id: uuid.UUID, reason: str,
                parsed: ParsedMail) -> None:
    """Keep a ``reading`` message's files under its folder and mark them held. Raises if that fails too."""
    await db.rollback()
    msg = await lock_message(db, firm_id, message_id)
    if msg is None or msg.ingest_state != READING:
        await db.rollback()
        return
    _, readable = plan_parts(parsed.parts)
    msg_dir = _safe(mail_thread_dir(firm_id, msg.thread_id) / str(message_id))
    out = [dict(e) for e in (msg.attachments or [])]
    files: list[tuple[Path, bytes]] = []
    for index, part in readable:
        if index >= len(out):
            continue
        path = _safe(msg_dir / f"{index}_{safe_filename(part.filename)}")
        out[index].update(state="held", path=_relative(path))
        files.append((path, part.data))
    for entry in out:  # files that couldn't be re-read stay only in the .eml
        if entry.get("state") == READING:
            entry["state"] = "held"
    await asyncio.to_thread(_write, None, b"", files)
    msg.attachments = out
    msg.ingest_state, msg.hold_reason = "held", reason
    await db.commit()
    logger.info("mail_inbound_held firm=%s message=%s reason=%s", firm_id, message_id, reason)
