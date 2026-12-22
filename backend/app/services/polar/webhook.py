"""Standard Webhooks signature check for Polar (hand-written: HMAC-SHA256, constant-time compare).

Signed content is ``{webhook-id}.{webhook-timestamp}.{body}``. Polar's SDK keys the HMAC with the secret's UTF-8 bytes
(its ``polar_whs_...`` form, and any other); plain Standard Webhooks keys with the base64 part after ``whsec_``. A
``whsec_`` secret is checked both ways, so whichever Polar used matches.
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


def _keys(secret: str) -> list[bytes]:
    """The HMAC keys a secret may stand for: its UTF-8 bytes (Polar's SDK), and for ``whsec_<base64>`` the decoded
    bytes (Standard Webhooks), first."""
    keys = []
    if secret.startswith("whsec_"):
        try:
            keys.append(base64.b64decode(secret[len("whsec_"):], validate=True))
        except (binascii.Error, ValueError):
            pass
    keys.append(secret.encode("utf-8"))
    return keys


def _signature(key: bytes, body: bytes, msg_id: str, timestamp: str) -> str:
    content = msg_id.encode() + b"." + timestamp.encode() + b"." + body
    return base64.b64encode(hmac.new(key, content, hashlib.sha256).digest()).decode()


def sign(body: bytes, msg_id: str, timestamp: str, secret: str) -> str:
    """The ``v1,<base64>`` signature for one message (the sample script and tests use it)."""
    return "v1," + _signature(_keys(secret)[0], body, msg_id, timestamp)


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
    expected = [_signature(key, body, msg_id, stamp).encode() for key in _keys(secret)]
    ok = False
    for entry in signatures.split(" "):
        version, _, value = entry.partition(",")
        for want in expected:
            if version == "v1" and value and hmac.compare_digest(value.encode(), want):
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
