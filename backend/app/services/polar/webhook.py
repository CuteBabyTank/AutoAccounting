"""Standard Webhooks signature check for Polar (hand-written: HMAC-SHA256, constant-time compare).

Signed content is ``{webhook-id}.{webhook-timestamp}.{body}``. The key is the base64 part after ``whsec_``; any other
secret (Polar's own ``polar_whs_...`` form) is used as its UTF-8 bytes, which is what Polar's SDK does.
``webhook-signature`` holds one or more space-separated ``v1,<base64>`` entries; one match is enough.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
import json
from collections.abc import Mapping
from datetime import datetime, timezone

TOLERANCE_SECONDS = 300


def _key(secret: str) -> bytes:
    if secret.startswith("whsec_"):
        try:
            return base64.b64decode(secret[len("whsec_"):], validate=True)
        except (binascii.Error, ValueError):
            pass
    return secret.encode("utf-8")


def sign(body: bytes, msg_id: str, timestamp: str, secret: str) -> str:
    """The ``v1,<base64>`` signature for one message (the sample script and tests use it)."""
    content = msg_id.encode() + b"." + timestamp.encode() + b"." + body
    return "v1," + base64.b64encode(hmac.new(_key(secret), content, hashlib.sha256).digest()).decode()


def _header(headers: Mapping[str, str], name: str) -> str:
    value = headers.get(name)
    if value is None:
        value = next((v for k, v in headers.items() if k.lower() == name), None)
    if not value:
        raise ValueError(f"missing {name}")
    return value


def verify(body: bytes, headers: Mapping[str, str], secret: str, now: datetime) -> dict:
    """The event (``{"type", "timestamp", "data"}``) when the signature is good; raises ``ValueError`` otherwise."""
    if not secret:
        raise ValueError("no secret")
    msg_id = _header(headers, "webhook-id")
    stamp = _header(headers, "webhook-timestamp")
    signatures = _header(headers, "webhook-signature")
    try:
        sent_at = int(stamp)
    except ValueError:
        raise ValueError("bad timestamp") from None
    now_s = (now if now.tzinfo else now.replace(tzinfo=timezone.utc)).timestamp()
    if abs(now_s - sent_at) > TOLERANCE_SECONDS:
        raise ValueError("timestamp out of range")
    expected = sign(body, msg_id, stamp, secret).split(",", 1)[1].encode()
    ok = False
    for entry in signatures.split(" "):
        version, _, value = entry.partition(",")
        if version == "v1" and value and hmac.compare_digest(value.encode(), expected):
            ok = True
    if not ok:
        raise ValueError("bad signature")
    try:
        event = json.loads(body)
    except ValueError:
        raise ValueError("body is not JSON") from None
    if not isinstance(event, dict) or not isinstance(event.get("type"), str):
        raise ValueError("not an event")
    return event
