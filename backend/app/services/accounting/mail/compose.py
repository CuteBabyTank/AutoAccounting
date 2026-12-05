"""Building the outgoing client email: a plain-text MIME message with the firm's From and a per-thread Reply-To."""

import secrets
from email.message import EmailMessage
from email.policy import SMTP
from email.utils import parseaddr

from app.config import settings

_CODE_ALPHABET = "abcdefghijklmnopqrstuvwxyz234567"


def new_reply_code() -> str:
    return "".join(secrets.choice(_CODE_ALPHABET) for _ in range(10))


def valid_address(s: str) -> str | None:
    addr = parseaddr(s or "")[1].strip()
    if not addr or len(addr) > 254 or addr.count("@") != 1 or any(c.isspace() for c in addr):
        return None
    local, domain = addr.split("@")
    if not local or "." not in domain or domain.startswith(".") or domain.endswith("."):
        return None
    return addr.lower()


def ref_lines(refs: list[dict]) -> str:
    return "\n".join(f"• {r['label']}, page {r['page']}" for r in refs)


def _clean(value: str) -> str:
    if "\r" in value or "\n" in value:
        raise ValueError("Header values cannot contain line breaks")
    return value


def build_message(*, firm_name: str, handle: str, code: str, to: str, cc: list[str], subject: str, body: str,
                  message_id: str, in_reply_to: str | None, references: list[str],
                  attachments: list[tuple[str, str, bytes]] = []) -> bytes:  # noqa: B006 (never mutated)
    domain = settings.mail_domain
    name = _clean(firm_name).replace('"', "").replace("\\", "")
    msg = EmailMessage(policy=SMTP)
    msg["From"] = f'"{name} via AutoAccounting" <{_clean(handle)}@{domain}>'
    msg["Reply-To"] = f"{_clean(handle)}+{_clean(code)}@{domain}"
    msg["To"] = _clean(to)
    if cc:
        msg["Cc"] = ", ".join(_clean(c) for c in cc)
    msg["Subject"] = _clean(subject)
    msg["Message-ID"] = f"<{_clean(message_id)}@{domain}>"
    if in_reply_to:
        msg["In-Reply-To"] = _clean(in_reply_to)
    if references:
        msg["References"] = " ".join(_clean(r) for r in references)
    msg.set_content(f"{body}\n\n--\nReply to this email to answer {name}. "
                    "You can attach photos or PDFs to your reply.\n")
    for filename, mimetype, data in attachments:
        maintype, _, subtype = (mimetype or "application/octet-stream").partition("/")
        msg.add_attachment(data, maintype=maintype, subtype=subtype or "octet-stream", filename=_clean(filename))
    return msg.as_bytes()
