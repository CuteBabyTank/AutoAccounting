"""A firm's mail handle: its address is ``<handle>@<mail_domain>`` (``<handle>+<code>@`` for one client)."""

import re
import unicodedata
import uuid
from collections.abc import Iterator

from sqlalchemy import select, text
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.models.accounting import AAFirmSettings
from app.models.user import User
from app.services.accounting import audit
from app.services.accounting.assignment import lock_firm

RESERVED = frozenset(
    "admin support help info noreply no-reply postmaster abuse hostmaster webmaster billing hello mail security "
    "root api www team sales contact privacy legal dmarc bounce".split())
MAX_ALIASES = 5
BAD_FORMAT = "Use 3 to 40 letters, numbers or dashes."
_SHAPE = re.compile(r"^[a-z0-9](?:[a-z0-9-]{1,38})[a-z0-9]$")


def slugify(name: str) -> str:
    ascii_name = unicodedata.normalize("NFKD", name or "").encode("ascii", "ignore").decode()
    slug = re.sub(r"[^a-z0-9]+", "-", ascii_name.lower()).strip("-")[:40].strip("-")
    return slug if len(slug) >= 3 else ""


def handle_problem(handle: str) -> str | None:
    if not _SHAPE.match(handle or "") or "--" in handle:
        return BAD_FORMAT
    if handle in RESERVED:
        return "That address is reserved."
    return None


def candidate_handles(base: str) -> Iterator[str]:
    yield base
    for n in range(2, 100):
        yield f"{base[:40 - len(str(n)) - 1].rstrip('-')}-{n}"


def address(handle: str, code: str | None = None) -> str:
    local = f"{handle}+{code}" if code else handle
    return f"{local}@{settings.mail_domain}"


async def _taken_by_other(db: AsyncSession, ent: uuid.UUID, handle: str) -> bool:
    """Handles are unique across firms, but RLS hides other firms' rows: ask the SECURITY DEFINER lookup."""
    owner = (await db.execute(text("SELECT aa_firm_by_mail_handle(:h)"), {"h": handle})).scalar_one_or_none()
    return owner is not None and owner != ent


async def _settings_row(db: AsyncSession, ent: uuid.UUID) -> AAFirmSettings:
    await db.execute(pg_insert(AAFirmSettings).values(id=uuid.uuid4(), enterprise_id=ent).on_conflict_do_nothing(
        index_elements=["enterprise_id"]))
    return (await db.execute(select(AAFirmSettings).where(AAFirmSettings.enterprise_id == ent))).scalar_one()


async def ensure_handle(db: AsyncSession, ent: uuid.UUID) -> str:
    """The firm's handle, made from its name (else its owner's email) on first use. The caller commits."""
    row = await _settings_row(db, ent)
    if row.mail_handle:
        return row.mail_handle
    await lock_firm(db, ent)
    await db.refresh(row)
    if row.mail_handle:
        return row.mail_handle
    owner = (await db.execute(select(User).where(User.id == ent))).scalar_one_or_none()
    base = (slugify(owner.organization_name or "") if owner else "") \
        or (slugify((owner.email or "").split("@")[0]) if owner else "") or "firm"
    for candidate in candidate_handles(base):
        if handle_problem(candidate) or await _taken_by_other(db, ent, candidate):
            continue
        try:
            async with db.begin_nested():
                row.mail_handle = candidate
                await db.flush()
        except IntegrityError:
            row.mail_handle = None
            continue
        return candidate
    raise ValueError("Could not make an address for this firm.")


async def change_handle(db: AsyncSession, ent: uuid.UUID, new: str, user: User | None = None) -> str:
    """Set a new handle; the old one stays as an alias (newest 5). The caller commits."""
    new = (new or "").strip().lower()
    problem = handle_problem(new)
    if problem:
        raise ValueError(problem)
    await lock_firm(db, ent)
    row = await _settings_row(db, ent)
    if row.mail_handle == new:
        return new
    if await _taken_by_other(db, ent, new):
        raise ValueError("That address is taken.")
    aliases = [a for a in (row.mail_handle_aliases or []) if a != new]
    if row.mail_handle:
        aliases.append(row.mail_handle)
    before = {"mail_handle": row.mail_handle}
    try:
        async with db.begin_nested():
            row.mail_handle = new
            row.mail_handle_aliases = aliases[-MAX_ALIASES:]
            await db.flush()
    except IntegrityError:
        await db.refresh(row)
        raise ValueError("That address is taken.") from None
    if user is not None:
        audit.record(db, ent=ent, company_id=None, user=user, entity="firm_settings", entity_id=ent,
                     action="mail_handle", label="Firm mail address", before=before, after={"mail_handle": new})
    return new
