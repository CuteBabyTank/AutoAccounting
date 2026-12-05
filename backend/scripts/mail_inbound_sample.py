"""Post a sample client email to the local inbound route, as the Cloudflare Worker would.

Run inside backend (development only): python -m scripts.mail_inbound_sample <file.eml> --to handle+code@autoaccounting.ph
Uses INBOUND_SECRET from the environment / .env. Posts to localhost:8001 from the host, :8000 inside the container.
"""

import argparse
import sys
from pathlib import Path

import httpx

from app.config import settings

# Inside the backend container the API listens on 8000; compose publishes it on the host as 8001.
URL = f"http://localhost:{8000 if Path('/.dockerenv').exists() else 8001}/api/inbound/email"


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("eml", type=Path)
    parser.add_argument("--to", required=True, help="envelope recipient, e.g. mabuhay+abcdefghij@autoaccounting.ph")
    parser.add_argument("--from", dest="sender", default="client@example.com", help="envelope sender")
    parser.add_argument("--url", default=URL)
    args = parser.parse_args()
    if settings.environment != "development":
        print("refusing: development only", file=sys.stderr)
        return 2
    if not settings.inbound_secret:
        print("INBOUND_SECRET is not set", file=sys.stderr)
        return 2
    response = httpx.post(args.url, content=args.eml.read_bytes(), timeout=120, headers={
        "Authorization": f"Inbound {settings.inbound_secret}",
        "X-AA-Envelope-To": args.to,
        "X-AA-Envelope-From": args.sender,
        "Content-Type": "message/rfc822",
        "User-Agent": "aa-edge-mail/1",
    })
    print(response.status_code, response.text)
    return 0 if response.is_success else 1


if __name__ == "__main__":
    raise SystemExit(main())
