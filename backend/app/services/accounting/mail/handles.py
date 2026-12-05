"""A firm's mail handle: its address is ``<handle>@<mail_domain>`` (``<handle>+<code>@`` for one client)."""

import re
import unicodedata
import uuid
from collections.abc import Iterator

from sqlalchemy import select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.models.accounting import AAFirmSettings, AAMailHandle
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


def trim_aliases(aliases: list[str]) -> list[str]:
    """The newest MAX_ALIASES retired handles, for display. Never implies deleting a directory row."""
    return list(aliases)[-MAX_ALIASES:]


def address(handle: str, code: str | None = None) -> str:
    local = f"{handle}+{code}" if code else handle
    return f"{local}@{settings.mail_domain}"


async def firm_for_handle(db: AsyncSession, handle: str) -> uuid.UUID | None:
    """The firm a handle (current or alias) belongs to. Plain SELECT: the directory has no RLS."""
    key = (handle or "").strip().lower()
    return (await db.execute(select(AAMailHandle.enterprise_id).where(AAMailHandle.handle == key))
            ).scalar_one_or_none()


def claim_action(owner: uuid.UUID | None, ent: uuid.UUID) -> str:
    """What to do with a wanted handle: insert it, reactivate the firm's own retired one, or refuse."""
    if owner is None:
        return "insert"
    return "reactivate" if owner == ent else "taken"


async def _claim(db: AsyncSession, ent: uuid.UUID, handle: str, *, is_alias: bool = False) -> bool:
    """Insert into the directory in a savepoint; False when someone already holds it."""
    try:
        async with db.begin_nested():
            db.add(AAMailHandle(handle=handle, enterprise_id=ent, is_alias=is_alias))
            await db.flush()
    except IntegrityError:
        return False
    return True


async def _set_alias_flag(db: AsyncSession, ent: uuid.UUID, handle: str, is_alias: bool) -> None:
    """Flip a directory row the firm owns; a missing row is inserted. Never succeeds for another firm's handle."""
    result = await db.execute(update(AAMailHandle).where(
        AAMailHandle.handle == handle, AAMailHandle.enterprise_id == ent).values(is_alias=is_alias))
    if result.rowcount == 0 and not await _claim(db, ent, handle, is_alias=is_alias):
        raise ValueError("That address is taken.")


async def _settings_row(db: AsyncSession, ent: uuid.UUID) -> AAFirmSettings:
    await db.execute(pg_insert(AAFirmSettings).values(id=uuid.uuid4(), enterprise_id=ent).on_conflict_do_nothing(
        index_elements=["enterprise_id"]))
    return (await db.execute(select(AAFirmSettings).where(AAFirmSettings.enterprise_id == ent))).scalar_one()


async def ensure_handle(db: AsyncSession, ent: uuid.UUID) -> str:
    """The firm's handle, made from its name (else its owner's email) on first use. The caller commits."""
    row = await _settings_row(db, ent)
    if row.mail_handle:
        await _set_alias_flag(db, ent, row.mail_handle, False)  # directory must hold it, for this firm
        return row.mail_handle
    await lock_firm(db, ent)
    await db.refresh(row)
    if row.mail_handle:
        await _set_alias_flag(db, ent, row.mail_handle, False)
        return row.mail_handle
    owner = (await db.execute(select(User).where(User.id == ent))).scalar_one_or_none()
    base = (slugify(owner.organization_name or "") if owner else "") \
        or (slugify((owner.email or "").split("@")[0]) if owner else "") or "firm"
    for candidate in candidate_handles(base):
        if handle_problem(candidate) or not await _claim(db, ent, candidate):
            continue
        row.mail_handle = candidate
        await db.flush()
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
    aliases = list(row.mail_handle_aliases or [])
    before = {"mail_handle": row.mail_handle}
    action = claim_action(await firm_for_handle(db, new), ent)
    if action == "reactivate":
        if new in aliases:
            aliases.remove(new)
        await _set_alias_flag(db, ent, new, False)
    elif action == "taken" or not await _claim(db, ent, new):
        raise ValueError("That address is taken.")
    if row.mail_handle:
        aliases.append(row.mail_handle)
        await _set_alias_flag(db, ent, row.mail_handle, True)
    # Trimming only shortens the display list; the directory keeps every retired handle for routing.
    aliases = trim_aliases(aliases)
    row.mail_handle = new
    row.mail_handle_aliases = aliases
    await db.flush()
    if user is not None:
        audit.record(db, ent=ent, company_id=None, user=user, entity="firm_settings", entity_id=ent,
                     action="mail_handle", label="Firm mail address", before=before, after={"mail_handle": new})
    return new
