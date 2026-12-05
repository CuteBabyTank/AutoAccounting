"""Parsing an inbound client reply (raw MIME) into text and attachments. Pure: no DB, no network."""

import hashlib
import re
from dataclasses import dataclass, field
from email import policy
from email.message import Message
from email.parser import BytesParser
from email.utils import getaddresses, parseaddr
from html.parser import HTMLParser

from app.config import settings
from app.services.accounting.storage import ALLOWED_EXTS

BODY_CAP = 100_000
MIN_IMAGE_BYTES = 20_480
INLINE_LOGO_BYTES = 61_440  # inline/cid images below this are signature logos, not client scans
HEIC_REASON = "iPhone photo format. Ask the client to send it as a photo/JPEG."
OFFICE_REASON = "Word and Excel files can't be read yet. Ask for a PDF."
OTHER_REASON = "This file type can't be read."

_READ_TYPES = {"application/pdf", "image/jpeg", "image/jpg", "image/png"}
_HEIC_EXTS = {".heic", ".heif"}
_HEIC_TYPES = {"image/heic", "image/heif", "image/heic-sequence", "image/heif-sequence"}
_OFFICE_EXTS = {".doc", ".docx", ".xls", ".xlsx", ".xlsm", ".xlsb"}
_OFFICE_MARKERS = ("msword", "ms-excel", "officedocument", "ms-office")


@dataclass
class ParsedPart:
    filename: str
    content_type: str
    data: bytes
    inline: bool = False
    cid: str | None = None


@dataclass
class ParsedMail:
    from_addr: str = ""
    from_name: str = ""
    to: list[str] = field(default_factory=list)
    cc: list[str] = field(default_factory=list)
    subject: str = ""
    message_id: str = ""
    in_reply_to: str = ""
    references: list[str] = field(default_factory=list)
    body_text: str = ""
    quoted_text: str = ""
    parts: list[ParsedPart] = field(default_factory=list)
    dmarc: str = ""  # "pass" | "fail" | "none" | ""


def safe_filename(name: str) -> str:
    base = re.split(r"[\\/]", name or "")[-1]
    base = re.sub(r"[\x00-\x1f\x7f/\\:]", "", base).strip().lstrip(".").strip()
    if len(base) > 120:
        stem, dot, ext = base.rpartition(".")
        if dot and 0 < len(ext) <= 10:
            base = stem[: 120 - len(ext) - 1] + "." + ext
        else:
            base = base[:120]
    return base or "attachment"


def _ext(name: str) -> str:
    return ("." + name.rsplit(".", 1)[-1].lower()) if "." in name else ""


def classify_part(p: ParsedPart) -> tuple[str, str]:
    ext, ctype = _ext(p.filename), (p.content_type or "").lower()
    is_image = ctype.startswith("image/") or ext in (".png", ".jpg", ".jpeg") or ext in _HEIC_EXTS
    if is_image and (len(p.data) < MIN_IMAGE_BYTES or ((p.inline or p.cid) and len(p.data) < INLINE_LOGO_BYTES)):
        return "skip_silent", ""
    if ext in _HEIC_EXTS or ctype in _HEIC_TYPES:
        return "skip", HEIC_REASON
    if ext in ALLOWED_EXTS or ctype in _READ_TYPES:
        return "read", ""
    if ext in _OFFICE_EXTS or any(k in ctype for k in _OFFICE_MARKERS):
        return "skip", OFFICE_REASON
    return "skip", OTHER_REASON


_ON_WROTE = re.compile(r"^On .+ wrote:\s*$")
_ORIGINAL = re.compile(r"^-----Original Message-----")


def split_quoted(text: str) -> tuple[str, str]:
    lines = text.splitlines()
    cut = None
    for i, line in enumerate(lines):
        nxt = lines[i + 1] if i + 1 < len(lines) else ""
        if (
            _ON_WROTE.match(line)
            or (line.startswith("On ") and not line.rstrip().endswith("wrote:") and nxt.rstrip().endswith("wrote:")
                and _ON_WROTE.match(line + " " + nxt))
            or _ORIGINAL.match(line)
            or line.startswith(">")
            or (line.startswith("From: ") and any(x.startswith(("Sent: ", "Date: ")) for x in lines[i + 1 : i + 5]))
        ):
            cut = i
            break
    if cut is None:
        return text.rstrip(), ""
    return "\n".join(lines[:cut]).rstrip(), "\n".join(lines[cut:]).rstrip()


class _Text(HTMLParser):
    _BREAK = {"br", "p", "div", "li", "tr", "h1", "h2", "h3", "h4", "h5", "h6"}

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.out: list[str] = []
        self._skip = 0

    def handle_starttag(self, tag, attrs):
        if tag in ("script", "style", "head"):
            self._skip += 1
        elif tag == "br":
            self.out.append("\n")

    def handle_endtag(self, tag):
        if tag in ("script", "style", "head"):
            self._skip = max(0, self._skip - 1)
        elif tag in self._BREAK:
            self.out.append("\n")

    def handle_data(self, data):
        if not self._skip:
            self.out.append(re.sub(r"\s+", " ", data))


def html_to_text(html: str) -> str:
    p = _Text()
    p.feed(html)
    p.close()
    text = "".join(p.out)
    text = re.sub(r"[ \t]*\n[ \t]*", "\n", text)
    return re.sub(r"\n{3,}", "\n\n", text).strip()


def _content(part: Message) -> str:
    try:
        return part.get_content()
    except Exception:
        payload = part.get_payload(decode=True) or b""
        return payload.decode("utf-8", "replace")


def _body(msg) -> str:
    plain = msg.get_body(("plain",))
    if plain is not None:
        return _content(plain)
    html = msg.get_body(("html",))
    return html_to_text(_content(html)) if html is not None else ""


def _addrs(msg, header: str) -> list[str]:
    return [a.strip().lower() for _, a in getaddresses([str(v) for v in msg.get_all(header, [])]) if a.strip()]


def _strip_comments_and_quotes(text: str) -> str:
    """Drop RFC 8601 comments (nested, backslash escapes) and quoted strings, so echoed text can't fake a result."""
    out: list[str] = []
    depth, quoted, i = 0, False, 0
    while i < len(text):
        c = text[i]
        if c == "\\" and (depth or quoted):
            i += 2
            continue
        if quoted:
            quoted = c != '"'
        elif depth:
            depth += (c == "(") - (c == ")")
        elif c == "(":
            depth = 1
            out.append(" ")
        elif c == '"':
            quoted = True
        else:
            out.append(c)
        i += 1
    return "".join(out)


def _dmarc(msg, trusted_authserv: str, from_addr: str = "") -> str:
    """DMARC result from the topmost Authentication-Results only, and only if our own receiver wrote it."""
    headers = msg.get_all("Authentication-Results", [])
    if not headers or not trusted_authserv:
        return ""
    fields = _strip_comments_and_quotes(str(headers[0])).split(";")
    ident = fields[0].split()
    if not ident or ident[0].lower() != trusted_authserv.strip().lower():
        return ""
    found = []
    for resinfo in fields[1:]:
        m = re.match(r"\s*([A-Za-z0-9_-]+)\s*=\s*([A-Za-z]+)", resinfo)
        if m and m.group(1).lower() == "dmarc":
            found.append((m.group(2).lower(), resinfo))
    if len(found) != 1:
        return ""
    result, resinfo = found[0]
    hf = re.search(r"\bheader\.from\s*=\s*([^\s;]+)", resinfo, re.I)
    if hf and hf.group(1).lower() != from_addr.rpartition("@")[2].lower():
        return ""
    return result if result in ("pass", "fail", "none") else "none"


def _parts(msg) -> list[ParsedPart]:
    out: list[ParsedPart] = []
    for part in msg.walk():
        if part.is_multipart():
            continue
        disp = (part.get_content_disposition() or "").lower()
        filename = part.get_filename() or ""
        cid = (part.get("Content-ID") or "").strip().strip("<>").strip() or None
        if part.get_content_maintype() == "text" and not filename and disp != "attachment":
            continue  # body text
        data = part.get_payload(decode=True) or b""
        out.append(ParsedPart(
            filename=safe_filename(filename or cid or f"part-{len(out) + 1}"),
            content_type=part.get_content_type(),
            data=data,
            inline=bool(cid) or (disp == "inline" and not filename),
            cid=cid,
        ))
    return out


def parse(raw: bytes, trusted_authserv: str | None = None) -> ParsedMail:
    digest = "sha256:" + hashlib.sha256(raw).hexdigest()
    try:
        msg = BytesParser(policy=policy.default).parsebytes(raw)
        name, addr = parseaddr(str(msg.get("From", "")))
        body, quoted = split_quoted(_body(msg)[:BODY_CAP])
        return ParsedMail(
            from_addr=addr.strip().lower(),
            from_name=name.strip(),
            to=_addrs(msg, "To"),
            cc=_addrs(msg, "Cc"),
            subject=" ".join(str(msg.get("Subject", "")).split()),
            message_id=str(msg.get("Message-ID", "")).strip() or digest,
            in_reply_to=str(msg.get("In-Reply-To", "")).strip(),
            references=str(msg.get("References", "")).split(),
            body_text=body,
            quoted_text=quoted,
            parts=_parts(msg),
            dmarc=_dmarc(msg, settings.mail_authserv_id if trusted_authserv is None else trusted_authserv, addr),
        )
    except Exception:
        return ParsedMail(message_id=digest)
