"""Live spaces isolation smoke check over HTTP; creates fixtures and removes them in finally.

Run inside backend (server must be up): python -m scripts.spaces_isolation_check [base_url]
Development + local hosts only. Throwaway users: firm owners OA and OB, and P, an employee of A who also owns
their own space. Tokens are minted locally (`ws` claim), memberships and the invite row are written directly, so
no email is sent. Over HTTP it checks that a token only sees the space it names, a forged or stale `ws` gets
403 space_gone, and an invite can't be accepted by the wrong account. Set ISOLATION_DB_ROLE to a NOBYPASSRLS role
to also check the database policies (the dev DB role is a superuser, so otherwise RLS is not exercised).
"""

import asyncio
import os
import re
import sys
import uuid
from datetime import datetime, timedelta, timezone
from urllib.parse import urlparse

import httpx
from sqlalchemy import delete, func, select, text, update
from sqlalchemy.engine import make_url

from app.auth.jwt import create_access_token
from app.config import settings
from app.database import async_session
from app.dependencies import bind_session_user
from app.models.accounting import AACompany
from app.models.membership import Invite, MemberRole, Membership
from app.models.user import User, UserRole
from app.services import invites, memberships

ALLOWED_HOSTS = {"localhost", "127.0.0.1", "backend"}
DB_HOSTS = {"db", "localhost", "127.0.0.1", "host.docker.internal"}
UA = {"User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 Chrome/126 Safari/537.36"}


def refuse_unless_safe(base: str) -> None:
    if settings.environment != "development":
        sys.exit(f"Refusing to run: ENVIRONMENT is {settings.environment!r}, this check is for development only.")
    host = urlparse(base).hostname
    if host not in ALLOWED_HOSTS:
        sys.exit(f"Refusing to run: base URL host {host!r} is not one of {sorted(ALLOWED_HOSTS)}.")
    db_host = make_url(settings.database_url).host
    if db_host not in DB_HOSTS:
        sys.exit(f"Refusing to run: database host {db_host!r} is not one of {sorted(DB_HOSTS)}.")


def headers(user: uuid.UUID, ws: uuid.UUID | str) -> dict:
    return {"Authorization": f"Bearer {create_access_token(str(user), ws=str(ws))}", **UA}


async def make_user(email: str, org: str | None = None) -> uuid.UUID:
    async with async_session() as db:
        user = User(id=uuid.uuid4(), email=email, role=UserRole.UNVERIFIED, organization_name=org,
                    email_verified_at=datetime.now(timezone.utc))
        db.add(user)
        await db.flush()
        await memberships.create_own_space(db, user)
        await db.commit()
        return user.id


async def seed_company(owner: uuid.UUID, name: str) -> str:
    async with async_session() as db:
        await bind_session_user(db, str(owner), str(owner))
        row = AACompany(id=uuid.uuid4(), enterprise_id=owner, created_by=owner, registered_name=name,
                         tin=str(uuid.uuid4().int)[:9])
        db.add(row)
        await db.flush()
        out = str(row.id)
        await db.commit()
        return out


async def join(firm: uuid.UUID, user: uuid.UUID, role: MemberRole) -> None:
    async with async_session() as db:
        person = (await db.execute(select(User).where(User.id == user))).scalar_one()
        await memberships.add_member(db, firm, person, role)
        await memberships.sync_user_row(db, person)
        await db.commit()


async def company_count(role: str, user: uuid.UUID, firm: uuid.UUID | None, target: uuid.UUID) -> int:
    """Rows of `target`'s firm one bound session can see, as a NOBYPASSRLS role."""
    async with async_session() as db:
        await bind_session_user(db, str(user), None if firm is None else str(firm))
        await db.execute(text(f'SET LOCAL ROLE "{role}"'))
        n = (await db.execute(select(func.count(AACompany.id)).where(AACompany.enterprise_id == target))).scalar_one()
        await db.rollback()
        return n


async def main(base: str):
    refuse_unless_safe(base)
    marker = uuid.uuid4().hex[:10]
    made: list[uuid.UUID] = []
    passed = 0

    def ok(name: str, cond: bool, detail=""):
        nonlocal passed
        assert cond, f"FAIL {name}: {detail}"
        passed += 1
        print(f"OK {name}", flush=True)

    try:
        a = await make_user(f"spaces-iso-a-{marker}@example.invalid", f"Iso A {marker}")
        made.append(a)
        b = await make_user(f"spaces-iso-b-{marker}@example.invalid", f"Iso B {marker}")
        made.append(b)
        p = await make_user(f"spaces-iso-p-{marker}@example.invalid", f"Iso P {marker}")
        made.append(p)
        await join(a, p, MemberRole.EMPLOYEE)
        ca = await seed_company(a, f"Iso A Co {marker}")
        await seed_company(b, f"Iso B Co {marker}")
        cp = await seed_company(p, f"Iso P Co {marker}")
        url = f"{base}/api/accounting/companies"

        async with httpx.AsyncClient(timeout=30) as c:
            async def ids(h: dict) -> tuple[int, set[str]]:
                r = await c.get(url, headers=h)
                return r.status_code, ({x["id"] for x in r.json()} if r.status_code == 200 else set())

            s, got = await ids(headers(p, a))
            ok("P in A's space sees A's company only", s == 200 and got == {ca}, (s, got))
            s, got = await ids(headers(p, p))
            ok("P in own space sees own company only", s == 200 and got == {cp}, (s, got))
            s, got = await ids(headers(a, a))
            ok("A's owner sees A's company only", s == 200 and got == {ca}, (s, got))
            r = await c.get(f"{url}/{cp}/assets", headers=headers(p, a))
            ok("P's A-token can't open P-space company", r.status_code == 404, r.status_code)
            r = await c.get(f"{url}/{ca}/assets", headers=headers(p, p))
            ok("P's own-space token can't open A's company", r.status_code == 404, r.status_code)

            r = await c.get(url, headers=headers(p, b))
            ok("forged ws (B) gets 403 space_gone",
               r.status_code == 403 and r.json()["detail"]["code"] == "space_gone", (r.status_code, r.text[:120]))
            r = await c.get(url, headers=headers(p, "not-a-uuid"))
            ok("garbage ws gets 403 space_gone",
               r.status_code == 403 and r.json()["detail"]["code"] == "space_gone", (r.status_code, r.text[:120]))
            r = await c.get(url, headers=headers(p, uuid.uuid4()))
            ok("random ws gets 403 space_gone",
               r.status_code == 403 and r.json()["detail"]["code"] == "space_gone", (r.status_code, r.text[:120]))

            # An invite for P into B, opened by A's owner: refused as the wrong account (no email involved).
            raw, digest = invites.new_token()
            async with async_session() as db:
                db.add(Invite(id=uuid.uuid4(), firm_id=b, email=f"spaces-iso-p-{marker}@example.invalid",
                              role=MemberRole.EMPLOYEE, token_hash=digest, invited_by=b,
                              expires_at=datetime.now(timezone.utc) + timedelta(days=7)))
                await db.commit()
            r = await c.post(f"{base}/api/invites/{raw}/accept", headers=headers(a, a))
            ok("invite for P accepted by OA is refused",
               r.status_code == 409 and r.json()["detail"]["code"] == "wrong_account", (r.status_code, r.text[:120]))
            async with async_session() as db:
                n = (await db.execute(select(func.count(Membership.id)).where(
                    Membership.firm_id == b, Membership.user_id.in_([a, p]), Membership.removed_at.is_(None)))).scalar_one()
            ok("refused invite added nobody to B", n == 0, n)

            # The optional database check: bound as a NOBYPASSRLS role, B's rows stay invisible.
            role = os.environ.get("ISOLATION_DB_ROLE", "").strip()
            if role:
                if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", role):
                    sys.exit("ISOLATION_DB_ROLE must be a plain role name.")
                ok("rls: (P, A) sees A's rows", await company_count(role, p, a, a) == 1)
                ok("rls: (P, A) sees no B rows", await company_count(role, p, a, b) == 0)
                ok("rls: (P, A) sees no P-space rows", await company_count(role, p, a, p) == 0)
                ok("rls: (P, B) (not a member) sees nothing", await company_count(role, p, b, b) == 0)
                ok("rls: (P, no firm) falls back to own space", await company_count(role, p, None, p) == 1)
                ok("rls: (P, no firm) sees no A rows", await company_count(role, p, None, a) == 0)
            else:
                print("SKIP rls (ISOLATION_DB_ROLE not set)", flush=True)

            # Removing P from A makes P's still-valid A-token useless on the next call.
            before = await ids(headers(p, a))
            ok("P's A-token works before removal", before[0] == 200, before)
            async with async_session() as db:
                await db.execute(update(Membership).where(
                    Membership.firm_id == a, Membership.user_id == p, Membership.removed_at.is_(None)
                ).values(removed_at=datetime.now(timezone.utc)))
                await db.commit()
            r = await c.get(url, headers=headers(p, a))
            ok("P's A-token gets 403 after removal",
               r.status_code == 403 and r.json()["detail"]["code"] == "space_gone", (r.status_code, r.text[:120]))
            s, got = await ids(headers(p, p))
            ok("P's own space still works after removal", s == 200 and got == {cp}, (s, got))
            if role:
                ok("rls: removed P sees no A rows", await company_count(role, p, a, a) == 0)
        print(f"ALL {passed} CHECKS PASSED")
    finally:
        # Users cascade to memberships, invites, companies and settings. One session each so a failure skips nothing.
        for uid in made[::-1]:
            try:
                async with async_session() as db:
                    await db.execute(delete(User).where(User.id == uid))
                    await db.commit()
            except Exception as exc:  # noqa: BLE001
                print(f"CLEANUP FAILED for user {uid}: {exc!r}", file=sys.stderr, flush=True)


if __name__ == "__main__":
    asyncio.run(main(sys.argv[1] if len(sys.argv) > 1 else "http://localhost:8000"))
