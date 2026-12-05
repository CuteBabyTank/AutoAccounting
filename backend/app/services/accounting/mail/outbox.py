"""Sending one email to a client company: the shared path behind the Messages composer and billing statements.

The caller has already checked the company belongs to the firm and validated the recipients (``recipients``).
This builds the MIME message, applies the recipient limiters (per person and per firm, all or nothing), creates the
thread when there is none, stores the outgoing message (``sent`` or ``failed``) and audits it. It never commits.
A provider failure is not raised: the message is stored ``failed`` with the provider's code, so the caller decides.
"""

import logging
import uuid
from datetime import datetime, timezone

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


async def send_to_company(db: AsyncSession, *, ent: uuid.UUID, company: AACompany, user: User | None, to: str,
                          cc: list[str], subject: str, body: str, thread: AAMailThread | None = None,
                          kind: str = "message", refs: list[dict] | None = None,
                          attachments: list[tuple[str, str, bytes]] | None = None,
                          audit_label: str = "Email to client") -> tuple[AAMailThread, AAMailMessage]:
    """Send ``body`` to ``to`` (+ ``cc``) on ``thread`` (or a new one of ``kind``). Returns (thread, message)."""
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
        enterprise_id=ent, thread_id=thread.id, direction="out", status="sent",
        from_addr=address(handle), to_addrs=[to], cc_addrs=cc, subject=subject, body_text=body,
        message_id_hdr=hdr, in_reply_to=references[-1] if references else None,
        sent_by=user.id if user else None, refs=refs or [], attachments=files)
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
    audit.record(db, ent=ent, company_id=company.id, user=user, entity="mail_message", entity_id=msg.id,
                 action="send", before=None, after={"thread": str(thread.id), "to_count": 1 + len(cc)},
                 label=audit_label)
    return thread, msg
