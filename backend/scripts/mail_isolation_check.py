"""Live client-email and Pay Now isolation check over HTTP; creates fixtures and removes them in finally.

Run inside backend (server must be up): python -m scripts.mail_isolation_check [base_url]
Development only, local database only. Two throwaway firms (A, B): a thread, a company and a billing statement each.
Posts raw emails to the inbound route with the dev INBOUND_SECRET (no model calls, no SES) and checks that firm A's
reply code or Message-ID sent to firm B's address never lands in A's thread, and that A's Pay Now token cannot read
B's QR image. The dev DB role is a superuser, so this tests application-level routing only (RLS needs a NOBYPASSRLS
role).
"""

import asyncio
import shutil
import sys
import uuid
from datetime import date
from decimal import Decimal
from email.message import EmailMessage
from pathlib import Path
from urllib.parse import urlparse

import httpx
from sqlalchemy import delete, func, select
from sqlalchemy.engine import make_url

from app.config import settings
from app.database import async_session
from app.dependencies import bind_session_user
from app.models.accounting import (
    AABillingStatement, AACompany, AAFirmSettings, AAMailHandle, AAMailMessage, AAMailThread, AAPaymentMethod,
    AAPayToken,
)
from app.models.membership import MemberRole
from app.models.user import User, UserRole
from app.services import memberships

ALLOWED_HOSTS = {"localhost", "127.0.0.1", "backend"}  # backend = the compose service name
DB_HOSTS = {"localhost", "127.0.0.1", "db", "host.docker.internal"}
MAIL_UA = {"User-Agent": "aa-edge-mail/1"}
BROWSER_UA = {"User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 Chrome/126 Safari/537.36"}
# 1x1 PNG
PNG = bytes.fromhex(
    "89504e470d0a1a0a0000000d49484452000000010000000108060000001f15c4890000000d49444154789c6360000002000001e221bc3300"
    "00000049454e44ae426082")


def refuse_unless_safe(base: str) -> None:
    """Creates and deletes users, firms and files: development with a local database only."""
    if settings.environment != "development":
        sys.exit(f"Refusing to run: ENVIRONMENT is {settings.environment!r}, this check is for development only.")
    host = urlparse(base).hostname
    if host not in ALLOWED_HOSTS:
        sys.exit(f"Refusing to run: base URL host {host!r} is not one of {sorted(ALLOWED_HOSTS)}.")
    db_host = make_url(settings.database_url).host
    if db_host not in DB_HOSTS:
        sys.exit(f"Refusing to run: database host {db_host!r} is not one of {sorted(DB_HOSTS)}.")
    if not settings.inbound_secret:
        sys.exit("INBOUND_SECRET is not set (dev .env), so the inbound route answers 503.")


def eml(*, sender: str, to: str, subject: str, message_id: str, in_reply_to: str | None = None) -> bytes:
    msg = EmailMessage()
    msg["From"], msg["To"], msg["Subject"], msg["Message-ID"] = sender, to, subject, message_id
    if in_reply_to:
        msg["In-Reply-To"] = in_reply_to
        msg["References"] = in_reply_to
    msg.set_content("Here is my reply.")
    return msg.as_bytes()


async def make_firm(label: str, marker: str, made: list[uuid.UUID]) -> dict:
    """An enterprise user + mail handle + client company + thread (with one outgoing message) + sent statement."""
    handle = f"iso-{label}-{marker}"
    client_email = f"client-{label}-{marker}@example.invalid"
    async with async_session() as db:
        owner = User(id=uuid.uuid4(), email=f"mail-iso-{label}-{marker}@example.invalid", role=UserRole.ENTERPRISE,
                     organization_name=f"Iso {label.upper()} {marker}")
        made.append(owner.id)  # before the commit, so the cleanup in main's finally always covers it
        db.add(owner)
        await db.flush()
        await memberships.add_member(db, owner.id, owner, MemberRole.ENTERPRISE)  # the firm's space: access needs it
        await db.commit()
        firm = owner.id
    async with async_session() as db:
        await bind_session_user(db, str(firm))
        db.add(AAMailHandle(handle=handle, enterprise_id=firm))
        db.add(AAFirmSettings(enterprise_id=firm, mail_handle=handle, billing_name=f"Iso {label.upper()} {marker}"))
        company = AACompany(enterprise_id=firm, registered_name=f"Client {label.upper()} {marker}", email=client_email)
        db.add(company)
        await db.flush()
        code = uuid.uuid4().hex[:10]
        thread = AAMailThread(enterprise_id=firm, company_id=company.id, subject=f"Missing documents {label}",
                              reply_code=code, last_direction="out")
        db.add(thread)
        await db.flush()
        mid = f"<{uuid.uuid4()}@{settings.mail_domain}>"
        db.add(AAMailMessage(enterprise_id=firm, thread_id=thread.id, direction="out", status="sent",
                             from_addr=f"{handle}@{settings.mail_domain}", to_addrs=[client_email],
                             subject=thread.subject, body_text="Please send the missing 2307.", message_id_hdr=mid))
        method = AAPaymentMethod(enterprise_id=firm, label="GCash", details="0917 000 0000", qr_path=None)
        db.add(method)
        await db.flush()
        stmt_id = uuid.uuid4()
        token = f"iso{label}{uuid.uuid4().hex}{uuid.uuid4().hex}"[:64]
        db.add(AABillingStatement(
            id=stmt_id, enterprise_id=firm, company_id=company.id, number=f"BS-ISO-{label.upper()}-{marker}",
            status="sent", issue_date=date.today(), due_date=date.today(), period_label="Iso",
            lines=[{"description": "Accounting", "amount": "100.00"}], subtotal=Decimal("100.00"), vat=Decimal("0"),
            total=Decimal("100.00"), pay_token=token))
        db.add(AAPayToken(token=token, enterprise_id=firm, statement_id=stmt_id))
        await db.commit()
        out = {"firm": firm, "handle": handle, "client_email": client_email, "code": code, "thread": thread.id,
               "mid": mid, "token": token, "method": method.id, "company": company.id}
    return out


async def thread_state(firm: uuid.UUID, thread_id: uuid.UUID) -> tuple[int, str]:
    async with async_session() as db:
        await bind_session_user(db, str(firm))
        n = (await db.execute(select(func.count(AAMailMessage.id)).where(
            AAMailMessage.thread_id == thread_id, AAMailMessage.enterprise_id == firm))).scalar_one()
        last = (await db.execute(select(AAMailThread.last_direction).where(
            AAMailThread.id == thread_id, AAMailThread.enterprise_id == firm))).scalar_one()
        return n, last


async def unmatched_subjects(firm: uuid.UUID) -> list[str]:
    async with async_session() as db:
        await bind_session_user(db, str(firm))
        rows = await db.execute(select(AAMailThread.subject).where(
            AAMailThread.enterprise_id == firm, AAMailThread.company_id.is_(None)))
        return [r[0] for r in rows]


async def add_qr(firm: uuid.UUID, method_id: uuid.UUID) -> None:
    from app.services.accounting.billing import qr
    rel = qr.write(firm, method_id, PNG)
    async with async_session() as db:
        await bind_session_user(db, str(firm))
        method = await db.get(AAPaymentMethod, method_id)
        method.qr_path = rel
        await db.commit()


async def main(base: str):
    refuse_unless_safe(base)
    marker = uuid.uuid4().hex[:8]
    made: list[uuid.UUID] = []
    passed = 0
    domain = settings.mail_domain
    auth = {"Authorization": f"Inbound {settings.inbound_secret}", "Content-Type": "message/rfc822", **MAIL_UA}

    def check(label: str, got, want):
        nonlocal passed
        assert got == want, f"FAIL {label}: got {got}, want {want}"
        passed += 1
        print(f"PASS {label} -> {got}", flush=True)

    try:
        a = await make_firm("a", marker, made)
        b = await make_firm("b", marker, made)
        await add_qr(b["firm"], b["method"])
        stranger = f"stranger-{marker}@example.invalid"

        async with httpx.AsyncClient(timeout=60) as c:
            async def post(to: str, raw: bytes, headers=None) -> httpx.Response:
                return await c.post(f"{base}/api/inbound/email", content=raw,
                                    headers={**(headers or auth), "X-AA-Envelope-To": to,
                                             "X-AA-Envelope-From": stranger})

            # Positive control: a reply with A's own handle + code lands in A's thread.
            raw = eml(sender=a["client_email"], to=f"{a['handle']}+{a['code']}@{domain}", subject="Re: ok",
                      message_id=f"<ok-{marker}@example.invalid>")
            r = await post(f"{a['handle']}+{a['code']}@{domain}", raw)
            check("A's own code routes to A's thread", (r.status_code, r.json().get("outcome")), (200, "thread"))
            check("A's thread has the reply", await thread_state(a["firm"], a["thread"]), (2, "in"))

            # A's code sent to B's handle: unmatched in B, A untouched.
            subject_code = f"Code of A {marker}"
            raw = eml(sender=stranger, to=f"{b['handle']}+{a['code']}@{domain}", subject=subject_code,
                      message_id=f"<x1-{marker}@example.invalid>")
            r = await post(f"{b['handle']}+{a['code']}@{domain}", raw)
            check("A's code at B's handle is unmatched", (r.status_code, r.json().get("outcome")), (200, "unmatched"))
            check("it is in B's Unmatched box", subject_code in await unmatched_subjects(b["firm"]), True)
            check("A's thread is untouched", await thread_state(a["firm"], a["thread"]), (2, "in"))
            check("A has no unmatched thread", await unmatched_subjects(a["firm"]), [])

            # A's Message-ID as In-Reply-To, sent to B's bare handle.
            subject_mid = f"Reply to A's message {marker}"
            raw = eml(sender=stranger, to=f"{b['handle']}@{domain}", subject=subject_mid,
                      message_id=f"<x2-{marker}@example.invalid>", in_reply_to=a["mid"])
            r = await post(f"{b['handle']}@{domain}", raw)
            check("A's Message-ID at B's handle is unmatched", r.json().get("outcome"), "unmatched")
            check("that is in B's Unmatched box", subject_mid in await unmatched_subjects(b["firm"]), True)
            check("A's thread still untouched", await thread_state(a["firm"], a["thread"]), (2, "in"))

            # A's client writing to B's handle: B has no company with that address.
            subject_cl = f"A's client writes B {marker}"
            raw = eml(sender=a["client_email"], to=f"{b['handle']}@{domain}", subject=subject_cl,
                      message_id=f"<x3-{marker}@example.invalid>")
            r = await post(f"{b['handle']}@{domain}", raw)
            check("A's client at B's handle is unmatched", r.json().get("outcome"), "unmatched")

            # The route itself.
            r = await post(f"{a['handle']}@{domain}", raw, headers={**auth, "Authorization": "Inbound wrong"})
            check("wrong secret", r.status_code, 401)
            r = await c.post(f"{base}/api/internal/billing-tick", headers=MAIL_UA)
            check("billing tick without a secret", r.status_code, 401)

            # Pay Now: each token shows its own firm; B's QR is only reachable through B's token.
            r = await c.get(f"{base}/api/pay/{a['token']}", headers=BROWSER_UA)
            check("A's token shows A's statement", (r.status_code, r.json()["number"]),
                  (200, f"BS-ISO-A-{marker}"))
            r = await c.get(f"{base}/api/pay/{b['token']}", headers=BROWSER_UA)
            check("B's token shows B's statement", (r.status_code, r.json()["number"]),
                  (200, f"BS-ISO-B-{marker}"))
            r = await c.get(f"{base}/api/pay/{b['token']}/qr/{b['method']}", headers=BROWSER_UA)
            check("B's token reads B's QR", (r.status_code, r.headers.get("content-type")), (200, "image/png"))
            r = await c.get(f"{base}/api/pay/{a['token']}/qr/{b['method']}", headers=BROWSER_UA)
            check("A's token cannot read B's QR", r.status_code, 404)
            r = await c.get(f"{base}/api/pay/{a['token'][:-1]}x/qr/{b['method']}", headers=BROWSER_UA)
            check("a guessed token cannot read B's QR", r.status_code, 404)
        print(f"ALL {passed} CHECKS PASSED")
    finally:
        # Everything hangs off the users (ON DELETE CASCADE), including the handle and token directories.
        for uid in made[::-1]:
            try:
                async with async_session() as db:
                    await db.execute(delete(User).where(User.id == uid))
                    await db.commit()
            except Exception as exc:  # noqa: BLE001
                print(f"CLEANUP FAILED for user {uid}: {exc!r}", file=sys.stderr, flush=True)
            root = Path(settings.accounting_root)
            for sub in ("mail", "billing"):
                shutil.rmtree(root / sub / str(uid), ignore_errors=True)


if __name__ == "__main__":
    asyncio.run(main(sys.argv[1] if len(sys.argv) > 1 else "http://localhost:8000"))
