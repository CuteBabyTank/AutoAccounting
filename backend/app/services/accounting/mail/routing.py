"""Which firm, company and thread an inbound client email belongs to (pure: lookups are injected).

A reply never reaches a firm other than the one whose address it was sent to: the handle in the envelope
recipient fixes the firm, and every thread found by code or by Message-ID must belong to that firm.
"""

import re
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from email.utils import parseaddr
from uuid import UUID

from app.config import settings
from app.services.accounting.mail.handles import RESERVED
from app.services.accounting.mail.parse import ParsedMail

ThreadHit = tuple[UUID, UUID, UUID | None]  # (thread_id, firm_id, company_id)
_OURS = re.compile(r"^<([^<>@\s]+)@([^<>@\s]+)>$")


@dataclass
class Route:
    firm_id: UUID | None
    thread_id: UUID | None
    company_id: UUID | None
    outcome: str  # "thread" | "new_thread" | "unmatched" | "drop"


def split_local(address: str, domain: str) -> tuple[str, str | None] | None:
    """``h+code@domain`` -> ``("h", "code")``; ``h@domain`` -> ``("h", None)``; another domain -> None."""
    addr = parseaddr(address or "")[1].strip().lower()
    local, sep, host = addr.rpartition("@")
    if not sep or not local or host != (domain or "").strip().lower():
        return None
    handle, plus, code = local.partition("+")
    if not handle:
        return None
    return handle, (code if plus and code else None)


def _our_message_id(value: str) -> str | None:
    m = _OURS.match((value or "").strip())
    if not m or m.group(2).lower() != settings.mail_domain.lower():
        return None
    try:
        uuid.UUID(m.group(1))
    except ValueError:
        return None
    return f"<{m.group(1).lower()}@{m.group(2).lower()}>"


def route(*, envelope_to: str, parsed: ParsedMail,
          firm_by_handle: Callable[[str], UUID | None],
          thread_by_code: Callable[[str], ThreadHit | None],
          thread_by_message_id: Callable[[str], ThreadHit | None],
          companies_by_email: Callable[[UUID, str], list[UUID]]) -> Route:
    drop = Route(None, None, None, "drop")
    parts = split_local(envelope_to, settings.mail_domain)
    if parts is None:
        return drop
    handle, code = parts
    if handle in RESERVED:
        return drop
    firm_id = firm_by_handle(handle)
    if firm_id is None:
        return drop

    # 1. handle+code: the thread's firm must be the handle's firm, else the code is ignored.
    if code:
        hit = thread_by_code(code)
        if hit is not None and hit[1] == firm_id:
            return Route(firm_id, hit[0], hit[2], "thread")

    # 2. In-Reply-To, then References newest first: one of our Message-IDs inside this firm.
    refs = [parsed.in_reply_to, *reversed(parsed.references or [])]
    seen: set[str] = set()
    for ref in refs:
        mid = _our_message_id(ref or "")
        if mid is None or mid in seen:
            continue
        seen.add(mid)
        hit = thread_by_message_id(mid)
        if hit is not None and hit[1] == firm_id:
            return Route(firm_id, hit[0], hit[2], "thread")

    # 3. Bare handle: the sender is exactly one live company's email.
    sender = (parsed.from_addr or "").strip().lower()
    if sender:
        companies = list(dict.fromkeys(companies_by_email(firm_id, sender)))
        if len(companies) == 1:
            return Route(firm_id, None, companies[0], "new_thread")
    return Route(firm_id, None, None, "unmatched")


def sender_ok(*, from_addr: str, dmarc: str, company_email: str, known_senders: set[str]) -> bool:
    if dmarc != "pass":  # fail closed: "fail", "none" and "" (no trusted verdict) are all unverified
        return False
    sender = (from_addr or "").strip().lower()
    if not sender:
        return False
    if company_email and sender == company_email.strip().lower():
        return True
    return sender in {s.strip().lower() for s in known_senders}
