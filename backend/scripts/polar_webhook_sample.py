"""Sign a sample Polar webhook event with the local POLAR_WEBHOOK_SECRET and post it to the local backend.

Run inside backend (development only): python -m scripts.polar_webhook_sample <event.json>
The file is the event envelope, e.g. {"type": "order.paid", "timestamp": "...", "data": {...}}. A subscription event
makes the backend fetch that subscription from Polar (POLAR_ACCESS_TOKEN, sandbox).
"""

import argparse
import sys
import time
import uuid
from pathlib import Path

import httpx

from app.config import settings
from app.services.polar.webhook import sign

URL = f"http://localhost:{8000 if Path('/.dockerenv').exists() else 8001}/api/polar/webhook"


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("event", type=Path)
    parser.add_argument("--id", default=None, help="webhook-id (default: a new one; repeat one to test duplicates)")
    parser.add_argument("--url", default=URL)
    args = parser.parse_args()
    if settings.environment != "development":
        print("refusing: development only", file=sys.stderr)
        return 2
    if not settings.polar_webhook_secret:
        print("POLAR_WEBHOOK_SECRET is not set", file=sys.stderr)
        return 2
    body = args.event.read_bytes()
    msg_id = args.id or f"msg_{uuid.uuid4().hex}"
    stamp = str(int(time.time()))
    response = httpx.post(args.url, content=body, timeout=60, headers={
        "Content-Type": "application/json",
        "User-Agent": "polar-webhook-sample/1",
        "webhook-id": msg_id,
        "webhook-timestamp": stamp,
        "webhook-signature": sign(body, msg_id, stamp, settings.polar_webhook_secret),
    })
    print(response.status_code, response.text)
    return 0 if response.is_success else 1


if __name__ == "__main__":
    raise SystemExit(main())
