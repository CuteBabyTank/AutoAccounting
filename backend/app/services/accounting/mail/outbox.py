"""Sending one email to a client company: the shared path behind the Messages composer and billing statements.

The caller has already checked the company belongs to the firm and validated the recipients (``recipients``).
Sending is three steps so that nothing goes out unrecorded:

1. ``queue_to_company`` builds the MIME message, applies the recipient limiters (per person and per firm, all or
   nothing), creates the thread when there is none, stores the outgoing message as ``sending`` and audits it.
2. The caller COMMITS, then ``deliver`` hands the message to the provider (no database work, no locks held).
3. ``settle`` marks the message ``sent`` or ``failed`` (with the provider's code) and the caller commits again.

A crash between 2 and 3 leaves the message ``sending``: after ``SENDING_STALE`` it reads "may have been sent", and
nothing re-sends it on its own.
"""

import logging
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth.security import mail_firm_limiter, mail_send_limiter
from app.config import settings
from app.models.accounting import AACompany, AAMailMessage, AAMailThread
from app.models.user import User
from app.services import email_service
from app.services.accounting import audit
from app.services.accounting.mail import compose
from app.services.accounting.mail.handles import address, ensure_handle

logger = logging.getLogger(__name__)

LIMIT_MESSAGE = "You've reached the email limit for now. Try again later."
EMAIL_OFF = "Email isn't set up yet."
# A message (or statement) still "sending" after this may or may not have reached the provider.
SENDING_STALE = timedelta(minutes=10)


def is_stale(started: datetime | None, now: datetime | None = None) -> bool:
    """True when a send that started at ``started`` has been in flight too long to still be running."""
    if started is None:
        return False
    return (now or datetime.now(timezone.utc)) - started >= SENDING_STALE


@dataclass
class Outgoing:
    """A queued message: stored as ``sending`` (and committed by the caller) before ``deliver`` sends it."""
    thread: AAMailThread
    msg: AAMailMessage
    raw: bytes
    recipients: list[str]


class OutboxError(Exception):
    """A send refused before anything went out; ``status`` is the HTTP status a route should answer."""

    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status
        self.message = message


def firm_display(owner: User | None) -> str:
    if owner is None:
        return "Your accountant"
    name = (owner.organization_name or "").strip() or (owner.email or "").split("@")[0]
    return " ".join(name.replace('"', "").split()) or "Your accountant"


def recipients(to_raw: str | None, cc_raw: list[str], company_email: str) -> tuple[str, list[str]]:
    """The To address (typed, else the company's) and the de-duplicated Cc list; OutboxError(400) when invalid."""
    typed = (to_raw or "").strip()
    to = compose.valid_address(typed) if typed else compose.valid_address(company_email)
    if to is None:
        raise OutboxError(400, "Add an email address for this client." if not typed and not company_email
                          else "That email address doesn't look right.")
    cc: list[str] = []
    for raw_cc in cc_raw:
        addr = compose.valid_address(raw_cc)
        if addr is None:
            raise OutboxError(400, "One of the Cc addresses doesn't look right.")
        if addr != to and addr not in cc:
            cc.append(addr)
    return to, cc


def _take_allowance(user: User | None, ent: uuid.UUID, n: int) -> None:
    """Limits count recipients, not messages; both must have room before either is used. No person = system send."""
    if user is not None:
        if (mail_send_limiter.remaining(str(user.id)) < n or mail_firm_limiter.remaining(str(ent)) < n
                or not mail_send_limiter.check_and_record_n(str(user.id), n)):
            raise OutboxError(429, LIMIT_MESSAGE)
    elif mail_firm_limiter.remaining(str(ent)) < n:
        raise OutboxError(429, LIMIT_MESSAGE)
    if not mail_firm_limiter.check_and_record_n(str(ent), n):
        raise OutboxError(429, LIMIT_MESSAGE)


async def queue_to_company(db: AsyncSession, *, ent: uuid.UUID, company: AACompany, user: User | None, to: str,
                           cc: list[str], subject: str, body: str, thread: AAMailThread | None = None,
                           kind: str = "message", refs: list[dict] | None = None,
                           attachments: list[tuple[str, str, bytes]] | None = None,
                           audit_label: str = "Email to client") -> Outgoing:
    """Store ``body`` to ``to`` (+ ``cc``) as a ``sending`` message on ``thread`` (or a new one of ``kind``).

    Nothing is sent yet: the caller commits, then calls ``deliver`` and ``settle``. Never commits.
    """
    if not email_service.ready():
        raise OutboxError(503, EMAIL_OFF)
    if "\r" in subject or "\n" in subject:
        raise OutboxError(400, "The subject must be one line.")
    if thread is not None and thread.company_id != company.id:
        raise OutboxError(404, "Conversation not found")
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
    try:
        raw = compose.build_message(
            firm_name=firm_display(owner), handle=handle, code=code, to=to, cc=cc,
            subject=subject, body=body, message_id=message_id,
            in_reply_to=references[-1] if references else None, references=references,
            attachments=attachments or [])
    except ValueError:
        raise OutboxError(400, "That message can't be sent as written.") from None
    _take_allowance(user, ent, 1 + len(cc))
    if thread is None:
        thread = AAMailThread(
            id=thread_id, enterprise_id=ent, company_id=company.id, kind=kind, subject=subject,
            reply_code=code, status="open", created_by=user.id if user else None, last_message_at=now,
            last_direction="out")
        db.add(thread)
        await db.flush()
    hdr = f"<{message_id}@{settings.mail_domain}>"
    files = [{"name": name, "size": len(data), "type": mime, "state": "sent"} for name, mime, data in attachments or []]
    msg = AAMailMessage(
        enterprise_id=ent, thread_id=thread.id, direction="out", status="sending",
        from_addr=address(handle), to_addrs=[to], cc_addrs=cc, subject=subject, body_text=body,
        message_id_hdr=hdr, in_reply_to=references[-1] if references else None,
        sent_by=user.id if user else None, refs=refs or [], attachments=files)
    db.add(msg)
    await db.flush()
    audit.record(db, ent=ent, company_id=company.id, user=user, entity="mail_message", entity_id=msg.id,
                 action="send", before=None, after={"thread": str(thread.id), "to_count": 1 + len(cc)},
                 label=audit_label)
    return Outgoing(thread=thread, msg=msg, raw=raw, recipients=[to, *cc])


async def deliver(out: Outgoing) -> str | None:
    """Hand a committed ``sending`` message to the provider. None when it was accepted, else the error code.

    Only the provider call happens here (no database work), so no lock is held during the network I/O.
    """
    try:
        await email_service.send_raw(out.raw, to=out.recipients)
    except Exception as exc:   # any failure of the provider call means it didn't go out
        text = str(exc) if isinstance(exc, (email_service.EmailSendError, RuntimeError)) else ""
        code = text.rsplit("code=", 1)[-1][:40] if "code=" in text else "send_failed"
        logger.warning("mail_send_failed thread=%s code=%s error=%s", out.thread.id, code, type(exc).__name__)
        return code
    return None


def settle(out: Outgoing, error: str | None) -> None:
    """Record the provider's answer on the message (and the thread when it went out). The caller commits."""
    msg, thread = out.msg, out.thread
    if error is None:
        msg.status, msg.error_code = "sent", ""
        thread.last_message_at, thread.last_direction = datetime.now(timezone.utc), "out"
        if thread.status == "closed":
            thread.status = "open"
    else:
        msg.status, msg.error_code = "failed", error[:40]
