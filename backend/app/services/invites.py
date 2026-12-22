"""Invites: a firm owner or manager emails someone a link that adds them to the firm ("space") when they accept.

Rules (constraints of the spaces design):
* A 256-bit random token (``secrets.token_urlsafe(32)``); only its SHA-256 is stored. 7 days, single use. A resend
  gives the same row a new token (the old link stops working); a new invite to the same address cancels the old one.
* The accepting account's **verified** email must equal the invited one (trimmed, lowercased).
* Owners invite managers or employees; managers invite employees only. Platform admins can't invite, accept
  or be joined (an admin's space takes no one).
* 50 invites per firm per day and 3 per address per hour (in-memory, per instance like the other limiters).
* A firm whose owner is suspended or platform-disabled can't send invites, and its invites can't be accepted. That
  needs the DB, so callers check it (``firm_unavailable``) after the pure ``invite_problem``.
* ``invites`` and ``memberships`` have no RLS: every query here filters by firm, id, email or token hash. Audit rows
  (aa_audit_events) are RLS-checked against the session's bound space when flushed, so acceptance writes them while
  bound to the invited firm, then puts the person's own binding back.
* Seats: a personal plan (Pro, Max, trial) can't add people (409 ``upgrade``). On Company / Custom, the firm's live
  memberships plus its pending unexpired invites at the invite's seat level must leave a free seat
  (``compute.seat_capacity``; Custom has Pro seats only), else 409 ``no_seat``. Checked under the firm owner's row
  lock, before the invite quota is spent. A lapsed plan still lets the firm invite (inviting does no paid work).
* Logs carry ids only, never addresses or links.
"""

import hashlib
import logging
import re
import unicodedata
import secrets
import uuid
from datetime import datetime, timedelta
from urllib.parse import quote

from fastapi import HTTPException
from sqlalchemy import func, select

from app.auth.security import RateLimiter
from app.config import settings
from app.dependencies import bind_session_user
from app.models.membership import Invite, MemberRole, Membership
from app.models.user import User, UserRole
from app.services import email_service, memberships
from app.services.accounting import audit
from app.services.plans import allowance
from app.services.plans.compute import PlanView, SubView, old_custom_applies, only_level, seat_capacity

logger = logging.getLogger("auth.audit")

INVITE_TTL = timedelta(days=7)
invite_firm_limiter = RateLimiter(max_attempts=50, window_seconds=86400)
invite_address_limiter = RateLimiter(max_attempts=3, window_seconds=3600)

# team_invite audit snapshots: never the token hash.
AUDIT_FIELDS = ("email", "role", "seat_level", "invited_by", "expires_at", "accepted_at", "accepted_user_id",
                "revoked_at")
_MEMBER_FIELDS = ("firm_id", "role", "is_active", "access")  # same as routers/team._AUDIT_FIELDS

NOT_VALID = "This invite link isn't valid."
NO_EMAIL = "Email isn't set up yet, so invites can't be sent."
TOO_MANY = "Too many invites. Try again later."
PAUSED = "This firm's account is paused."

SUBJECT = "You're invited to join a team on AutoAccounting"
PERSON_FALLBACK = "A team member"
FIRM_FALLBACK = "a team"
PENDING_ELSEWHERE = "There's already a pending invite for this address. Ask your firm owner to change it."
NAME_MAX = 80
UPGRADE = "Upgrade to Company to add people"
SEAT_NAMES = {"pro": "Pro", "max": "Max"}

# Platform admins have only their own space: they neither invite nor can be joined.
_INVITER_ROLES = {
    UserRole.ENTERPRISE: (MemberRole.MANAGER, MemberRole.EMPLOYEE),
    UserRole.MANAGER: (MemberRole.EMPLOYEE,),
}


# --- pure -------------------------------------------------------------------------------------------------------

def normalize_email(raw: str) -> str:
    return (raw or "").strip().lower()


def hash_token(raw: str) -> str:
    return hashlib.sha256((raw or "").encode()).hexdigest()


def new_token() -> tuple[str, str]:
    raw = secrets.token_urlsafe(32)
    return raw, hash_token(raw)


CUSTOM_NO_SEAT = "No free seat. Ask AutoAccounting to add a seat."


def can_invite(caller_role: UserRole, role: MemberRole) -> bool:
    return role in _INVITER_ROLES.get(caller_role, ())


def seat_refusal(sub: SubView | None, plan: PlanView | None, level: str, taken: int,
                 now: datetime) -> dict | None:
    """The 409 detail when an invite at ``level`` has no seat, or None. ``taken`` counts the seats already held at
    that level (all people on Custom, whose seats have one level)."""
    if sub is None or plan is None:
        return {"code": "upgrade", "message": UPGRADE}
    custom = old_custom_applies(sub, plan, now)
    if not custom and plan.kind != "seats":
        return {"code": "upgrade", "message": UPGRADE}
    if taken < seat_capacity(sub, plan, now).get(level, 0):
        return None
    if custom:  # seats on Custom are set by the platform admin: nothing to buy here
        return {"code": "no_seat", "message": CUSTOM_NO_SEAT, "level": level, "custom": True}
    out = {"code": "no_seat", "message": f"No free {SEAT_NAMES[level]} seat. Add a seat to invite someone.",
           "level": level}
    price = ((plan.seat_levels or {}).get(level) or {}).get("price_month_cents")
    if price is not None:
        out["price_month_cents"] = int(price)
    return out


def mask_email(email: str) -> str:
    local, _, domain = normalize_email(email).partition("@")
    return f"{local[:1]}••••@{domain}"


def state_problem(invite: Invite, now: datetime) -> str | None:
    """Whether the invite itself can still be used, whoever opens it."""
    if invite.expires_at <= now:
        return "expired"
    if invite.revoked_at is not None:
        return "revoked"
    if invite.accepted_at is not None:
        return "used"
    return None


def invite_problem(invite: Invite, user: User, now: datetime) -> str | None:
    """Why ``user`` can't accept ``invite`` (in this order), or None. Firm availability is the caller's check."""
    problem = state_problem(invite, now)
    if problem:
        return problem
    if normalize_email(user.email) != invite.email:
        return "wrong_account"
    if user.email_verified_at is None:
        return "unverified"
    if user.role == UserRole.ADMIN:
        return "admin"
    if invite.firm_id == user.id:
        return "own_firm"
    return None


def problem_message(code: str, invite: Invite) -> str:
    return {
        "expired": "This invite has expired. Ask for a new one.",
        "revoked": "This invite was cancelled. Ask for a new one.",
        "used": "This invite has already been used.",
        "wrong_account": f"This invite is for {mask_email(invite.email)}. Sign in with that email to accept it.",
        "unverified": "Confirm your email first, then open the invite again.",
        "admin": "Platform admins can't join a firm.",
        "own_firm": "This is your own space.",
        "firm_unavailable": PAUSED,
        "inactive": "Your access to this firm is turned off. Ask the firm owner to turn it back on.",
    }[code]


_CONTROL = re.compile(r"[\x00-\x1f\x7f-\x9f\u2028\u2029]")
_DOMAIN_LIKE = re.compile(r"\.[^\W\d_]{2,}")


def clean_name(raw: str | None, fallback: str) -> str:
    """A user-typed name safe to put in an email or page: no control characters or newlines, whitespace collapsed,
    no word that looks like a link or domain ("://", "www.", a dot followed by 2+ letters), at most 80 characters.
    Empty after cleaning = ``fallback``. Normalized with NFKC first, with format characters dropped."""
    # NFKC first: fullwidth / ideographic dots ("．", "。", "｡") become "." so the domain check sees them; format
    # characters (zero-width spaces and joiners, category Cf) are dropped so they can't split a domain.
    text = unicodedata.normalize("NFKC", raw or "").replace("。", ".")
    text = "".join(ch for ch in text if unicodedata.category(ch) != "Cf")
    words = _CONTROL.sub(" ", text).split()
    kept = [w for w in words if "://" not in w and "www." not in w.lower() and not _DOMAIN_LIKE.search(w)]
    text = " ".join(kept)
    if len(text) > NAME_MAX:
        text = text[:NAME_MAX - 1].rstrip() + "…"
    return text or fallback


def person_name(user: User | None) -> str:
    """The inviter as shown to others: their nickname, never derived from their email address."""
    return clean_name(getattr(user, "nickname", None), PERSON_FALLBACK)


def firm_label(owner: User | None) -> str:
    """The firm as shown on an invite: the owner's organization name, cleaned (never the owner's email)."""
    return clean_name(getattr(owner, "organization_name", None), FIRM_FALLBACK)


def firm_open(owner: User | None) -> bool:
    """Whether a firm can take new people: its owner exists, is active, isn't platform-disabled and isn't an admin.
    A closed firm reads like a paused one, so nothing more is revealed."""
    return owner is not None and memberships.owner_available(owner) and owner.role != UserRole.ADMIN


def invite_link(raw_token: str) -> str:
    origins = settings.allowed_origins
    base = origins[0] if origins else "http://localhost:3001"
    return f"{base}/invite?token={quote(raw_token)}"


def _conflict(code: str, invite: Invite) -> HTTPException:
    return HTTPException(409, {"code": code, "message": problem_message(code, invite)})


# --- lookups (monkeypatched in tests) ----------------------------------------------------------------------------

async def _invite_for_token(db, digest: str, *, lock: bool = False) -> Invite | None:
    stmt = select(Invite).where(Invite.token_hash == digest)
    if lock:
        stmt = stmt.with_for_update()
    return (await db.execute(stmt)).scalar_one_or_none()


async def _invite_for_id(db, firm_id: uuid.UUID, invite_id: uuid.UUID) -> Invite | None:
    return (await db.execute(select(Invite).where(Invite.id == invite_id, Invite.firm_id == firm_id)
                             .with_for_update())).scalar_one_or_none()


async def _invite_for_mine(db, invite_id: uuid.UUID, email: str) -> Invite | None:
    return (await db.execute(select(Invite).where(Invite.id == invite_id, Invite.email == email)
                             .with_for_update())).scalar_one_or_none()


async def _member_with_email(db, firm_id: uuid.UUID, email: str) -> bool:
    """Whether an account with this email has a live membership of this firm."""
    res = await db.execute(select(Membership.id).join(User, User.id == Membership.user_id).where(
        Membership.firm_id == firm_id, Membership.removed_at.is_(None), func.lower(User.email) == email).limit(1))
    return res.scalar_one_or_none() is not None


async def _live_for_email(db, email: str, now: datetime) -> list[Invite]:
    res = await db.execute(select(Invite).where(
        Invite.email == email, Invite.accepted_at.is_(None), Invite.revoked_at.is_(None), Invite.expires_at > now)
        .order_by(Invite.created_at))
    return list(res.scalars().all())


async def _live_for_firm(db, firm_id: uuid.UUID, now: datetime) -> list[Invite]:
    res = await db.execute(select(Invite).where(
        Invite.firm_id == firm_id, Invite.accepted_at.is_(None), Invite.revoked_at.is_(None),
        Invite.expires_at > now).order_by(Invite.created_at.desc()))
    return list(res.scalars().all())


async def _users(db, ids) -> dict[uuid.UUID, User]:
    ids = [i for i in set(ids) if i is not None]
    if not ids:
        return {}
    return {u.id: u for u in (await db.execute(select(User).where(User.id.in_(ids)))).scalars().all()}


async def _pending_for(db, firm: User, caller: User, email: str, now: datetime) -> list[Invite]:
    """The firm's earlier unused invites to this address, locked (one live link per firm and address). A live one
    with a role the caller can't manage (a manager over the owner's manager invite) is refused, not replaced.
    Runs before the rate limits, so a refused invite spends no quota."""
    rows = list((await db.execute(select(Invite).where(
        Invite.firm_id == firm.id, Invite.email == email, Invite.accepted_at.is_(None),
        Invite.revoked_at.is_(None)).with_for_update())).scalars().all())
    if any(r.expires_at > now and not can_invite(caller.role, r.role) for r in rows):
        raise HTTPException(409, PENDING_ELSEWHERE)
    return rows


async def _seats_taken(db, firm_id: uuid.UUID, level: str | None, replacing: list[uuid.UUID],
                       now: datetime) -> int:
    """Seats held at ``level`` (every level when None): live memberships (removed_at IS NULL; switched-off people
    keep their seat) plus pending, unexpired invites, leaving out the invites this one replaces."""
    members = select(func.count()).select_from(Membership).where(
        Membership.firm_id == firm_id, Membership.removed_at.is_(None))
    pending = select(func.count()).select_from(Invite).where(
        Invite.firm_id == firm_id, Invite.accepted_at.is_(None), Invite.revoked_at.is_(None), Invite.expires_at > now)
    if level is not None:
        members = members.where(Membership.seat_level == level)
        pending = pending.where(Invite.seat_level == level)
    if replacing:
        pending = pending.where(Invite.id.not_in(replacing))
    return int((await db.execute(members)).scalar_one() or 0) + int((await db.execute(pending)).scalar_one() or 0)


async def _check_seat(db, firm: User, level: str, replacing: list[Invite], now: datetime) -> str:
    """409 ``upgrade`` / ``no_seat`` (see ``seat_refusal``), else the seat level the person takes: the firm's own
    one when it pays for a single level. The caller holds the firm owner's row lock."""
    sub, plan = await allowance.load(db, firm.id)
    only = only_level(sub, plan, now)
    level = only or level
    per_level = (only is None and sub is not None and plan is not None and plan.kind == "seats"
                 and not old_custom_applies(sub, plan, now))
    taken = 0
    if sub is not None and plan is not None:
        taken = await _seats_taken(db, firm.id, level if per_level else None, [r.id for r in replacing], now)
    problem = seat_refusal(sub, plan, level, taken, now)
    if problem:
        logger.info("invite.no_seat firm=%s code=%s level=%s", firm.id, problem["code"], level)
        raise HTTPException(409, problem)
    return level


async def _live_membership(db, firm_id: uuid.UUID, user_id: uuid.UUID) -> Membership | None:
    """The person's live membership of this firm (the owner's own included), locked."""
    return (await db.execute(select(Membership).where(
        Membership.firm_id == firm_id, Membership.user_id == user_id, Membership.removed_at.is_(None))
        .with_for_update().execution_options(populate_existing=True))).scalar_one_or_none()


async def set_seat_level(db, *, firm: User, caller: User, member_id: uuid.UUID, level: str,
                         now: datetime) -> Membership:
    """Move a live person of the firm (the owner included) to another Company seat level. Company plans only (409
    ``upgrade`` on a personal plan, ``not_company`` on Custom, whose seats have one level); the target level needs a
    free seat counting live members and pending invites at that level (the person isn't counted: they sit on the
    other level), else 409 ``no_seat`` with the seat price. Under the firm owner's row lock, audited
    (``team_member`` / ``seat_level``); the caller commits."""
    if level not in SEAT_NAMES:
        raise HTTPException(400, "Choose a Pro or Max seat.")
    await db.execute(select(User.id).where(User.id == firm.id).with_for_update())  # the firm owner's row first
    membership = await _live_membership(db, firm.id, member_id)
    if membership is None:
        raise HTTPException(404, "Member not found")
    sub, plan = await allowance.load(db, firm.id)
    if sub is not None and plan is not None and old_custom_applies(sub, plan, now):
        raise HTTPException(409, {"code": "not_company", "message": "Seat levels are part of the Company plan.",
                                  "custom": True})
    if sub is None or plan is None or plan.kind != "seats":
        raise HTTPException(409, {"code": "upgrade", "message": UPGRADE})
    only = only_level(sub, plan, now)
    if only is not None and level != only:
        raise HTTPException(409, {"code": "one_level", "message": f"Your plan has {SEAT_NAMES[only]} seats only."})
    current = membership.seat_level or "pro"
    if current == level:
        return membership
    taken = await _seats_taken(db, firm.id, level, [], now)
    problem = seat_refusal(sub, plan, level, taken, now)
    if problem:
        logger.info("seat.no_seat firm=%s code=%s level=%s", firm.id, problem["code"], level)
        raise HTTPException(409, problem)
    membership.seat_level = level
    audit.record(db, ent=firm.id, company_id=None, user=caller, entity="team_member", entity_id=member_id,
                 action="seat_level", before={"seat_level": current}, after={"seat_level": level})
    await db.flush()
    logger.info("seat.level firm=%s member=%s level=%s", firm.id, member_id, level)
    return membership


async def _revoke_earlier(db, firm: User, caller: User, rows: list[Invite], now: datetime) -> None:
    """Cancel the earlier invites ``_pending_for`` returned (only those the caller can manage)."""
    for row in rows:
        if not can_invite(caller.role, row.role):
            continue  # expired and not the caller's to touch
        before = audit.snapshot(row, AUDIT_FIELDS)
        row.revoked_at = now
        audit.record(db, ent=firm.id, company_id=None, user=caller, entity="team_invite", entity_id=row.id,
                     action="delete", before=before, after=audit.snapshot(row, AUDIT_FIELDS), reason="replaced",
                     label=row.email)


# --- team side ---------------------------------------------------------------------------------------------------

def require_sendable(firm: User) -> None:
    """403 for a paused firm or an admin's space; 503 in production when no email provider is set (development
    shows the link)."""
    if firm.role == UserRole.ADMIN:
        raise HTTPException(403, "Platform admins can't invite people.")
    if not memberships.owner_available(firm):
        raise HTTPException(403, PAUSED)
    if not email_service.ready() and settings.environment != "development":
        raise HTTPException(503, NO_EMAIL)


def _limit(firm_id: uuid.UUID, email: str) -> None:
    firm_key, address_key = str(firm_id), f"{firm_id}:{email}"
    if invite_firm_limiter.is_rate_limited(firm_key) or invite_address_limiter.is_rate_limited(address_key):
        raise HTTPException(429, TOO_MANY, headers={"Retry-After": "3600"})
    invite_firm_limiter.check_and_record(firm_key)
    invite_address_limiter.check_and_record(address_key)


async def create_invite(db, *, firm: User, caller: User, email: str, role: MemberRole,
                        now: datetime, seat_level: str = "pro") -> tuple[Invite, str]:
    """A new invite (flushed, audited; the caller commits and sends). Returns the row and the raw token."""
    email = normalize_email(email)
    if seat_level not in SEAT_NAMES:
        raise HTTPException(400, "Choose a Pro or Max seat.")
    if not can_invite(caller.role, role):
        raise HTTPException(403, "You can't invite someone with that role.")
    if await _member_with_email(db, firm.id, email):
        raise HTTPException(409, f"{email} is already in your team.")
    # The firm owner's row first (as every plan check), so two invites can't both take the last seat.
    await db.execute(select(User.id).where(User.id == firm.id).with_for_update())
    earlier = await _pending_for(db, firm, caller, email, now)
    seat_level = await _check_seat(db, firm, seat_level, earlier, now)  # like _pending_for: refused before the quota is spent
    _limit(firm.id, email)
    await _revoke_earlier(db, firm, caller, earlier, now)
    raw, digest = new_token()
    row = Invite(id=uuid.uuid4(), firm_id=firm.id, email=email, role=role, token_hash=digest, invited_by=caller.id,
                 expires_at=now + INVITE_TTL, created_at=now, seat_level=seat_level)
    db.add(row)
    audit.record(db, ent=firm.id, company_id=None, user=caller, entity="team_invite", entity_id=row.id,
                 action="create", before=None, after=audit.snapshot(row, AUDIT_FIELDS), label=email)
    await db.flush()
    return row, raw


async def resend_invite(db, *, firm: User, caller: User, invite_id: uuid.UUID, now: datetime) -> tuple[Invite, str]:
    """Same row, new token and expiry: the old link stops working. Audited; the caller commits and sends. The seat
    is checked again (an expired invite holds none, and the plan may have changed), the invite itself left out."""
    await db.execute(select(User.id).where(User.id == firm.id).with_for_update())  # the firm owner's row first
    row = await _invite_for_id(db, firm.id, invite_id)
    if row is None:
        raise HTTPException(404, "Invite not found")
    if not can_invite(caller.role, row.role):
        raise HTTPException(403, "You can't invite someone with that role.")
    if row.accepted_at is not None or row.revoked_at is not None:
        raise HTTPException(409, "This invite was already accepted or cancelled.")
    row.seat_level = await _check_seat(db, firm, row.seat_level or "pro", [row], now)
    _limit(firm.id, row.email)
    before = audit.snapshot(row, AUDIT_FIELDS)
    raw, row.token_hash = new_token()
    row.expires_at = now + INVITE_TTL
    audit.record(db, ent=firm.id, company_id=None, user=caller, entity="team_invite", entity_id=row.id,
                 action="resend", before=before, after=audit.snapshot(row, AUDIT_FIELDS), label=row.email)
    await db.flush()
    return row, raw


async def revoke_invite(db, *, firm: User, caller: User, invite_id: uuid.UUID, now: datetime) -> Invite:
    row = await _invite_for_id(db, firm.id, invite_id)
    if row is None:
        raise HTTPException(404, "Invite not found")
    if not can_invite(caller.role, row.role):
        raise HTTPException(403, "You can't cancel an invite with that role.")
    if row.accepted_at is not None:
        raise HTTPException(409, "This invite was already accepted.")
    if row.revoked_at is None:
        before = audit.snapshot(row, AUDIT_FIELDS)
        row.revoked_at = now
        audit.record(db, ent=firm.id, company_id=None, user=caller, entity="team_invite", entity_id=row.id,
                     action="delete", before=before, after=audit.snapshot(row, AUDIT_FIELDS),
                     label=row.email)
        await db.flush()
    return row


async def send_invite(invite: Invite, raw_token: str, firm_name: str | None, inviter_name: str | None) -> bool:
    """Email the link. False (logged by id) when no provider is set or the send failed; never raises.

    The subject is fixed (it is logged); the names are user text, so only their cleaned forms reach the body."""
    firm_name = clean_name(firm_name, FIRM_FALLBACK)
    inviter_name = clean_name(inviter_name, PERSON_FALLBACK)
    if not email_service.ready():
        logger.info("invite.not_sent id=%s firm=%s reason=no_provider", invite.id, invite.firm_id)
        return False
    subject = SUBJECT
    text = (f"{inviter_name} invited you to join {firm_name} on AutoAccounting.\n\n"
            f"Open this link to accept:\n\n{invite_link(raw_token)}\n\n"
            "This link expires in 7 days. Sign in (or sign up) with this email address to accept it.\n\n"
            "If you weren't expecting this, you can ignore it.\n\nAutoAccounting")
    try:
        await email_service.send(invite.email, subject, text)
    except Exception as exc:  # never log the address or the link
        logger.error("invite.send_failed id=%s firm=%s error=%s", invite.id, invite.firm_id,
                     str(exc)[:120] if isinstance(exc, email_service.EmailSendError) else type(exc).__name__)
        return False
    logger.info("invite.sent id=%s firm=%s", invite.id, invite.firm_id)
    return True


# --- invitee side ------------------------------------------------------------------------------------------------

async def accept(db, raw_token: str, user: User, now: datetime) -> Membership:
    row = await _invite_for_token(db, hash_token(raw_token), lock=True)
    if row is None:
        raise HTTPException(404, NOT_VALID)
    return await accept_row(db, row, user, now)


async def accept_mine(db, invite_id: uuid.UUID, user: User, now: datetime) -> Membership:
    """Accept from the signed-in list: only an invite to the caller's own verified address."""
    if user.email_verified_at is None:
        raise HTTPException(404, NOT_VALID)
    row = await _invite_for_mine(db, invite_id, normalize_email(user.email))
    if row is None:
        raise HTTPException(404, NOT_VALID)
    return await accept_row(db, row, user, now)


async def inviter_can_still_invite(db, row: Invite) -> bool:
    """The person who sent the invite may still send it: the firm owner, or a live, active manager inviting an
    employee. A sender removed, deactivated or demoted since (or deleted: `invited_by` NULL) cancels their links."""
    if row.invited_by is None:
        return False
    if row.invited_by == row.firm_id:
        return True
    sender = await memberships.membership_or_none(db, row.firm_id, row.invited_by)
    return (sender is not None and sender.is_active and sender.role == MemberRole.MANAGER
            and row.role == MemberRole.EMPLOYEE)


async def accept_row(db, row: Invite, user: User, now: datetime) -> Membership:
    """Join the invite's firm (``row`` is locked). Writes the membership, then the audit rows while bound to
    the invited firm, then restores the caller's binding. The caller commits."""
    problem = invite_problem(row, user, now)
    if problem:
        raise _conflict(problem, row)
    firm_id = row.firm_id
    if not firm_open((await _users(db, [firm_id])).get(firm_id)):
        raise _conflict("firm_unavailable", row)
    if not await inviter_can_still_invite(db, row):
        raise _conflict("revoked", row)
    existing = await memberships.membership_or_none(db, firm_id, user.id, lock=True)
    if existing is not None and not existing.is_active:
        # A deactivated member stays deactivated: an invite is not a way around the owner's switch.
        raise _conflict("inactive", row)
    before = audit.snapshot(row, AUDIT_FIELDS)
    await db.flush()  # nothing pending may be written under the invited firm's binding
    membership = existing
    if membership is None:
        membership = await memberships.add_member(db, firm_id, user, row.role)  # flushes (no RLS on memberships)
        membership.seat_level = row.seat_level or "pro"  # the seat the invite was sent for
    row.accepted_at = now
    row.accepted_user_id = user.id
    await db.flush()
    prev_firm = getattr(user, "space_id", None)
    # The audit rows belong to the invited firm: RLS admits them once the live membership above exists.
    await bind_session_user(db, str(user.id), str(firm_id))
    if existing is None:
        audit.record(db, ent=firm_id, company_id=None, user=user, entity="team_member", entity_id=user.id,
                     action="create", before=None, after=audit.snapshot(membership, _MEMBER_FIELDS),
                     reason="invite", label=user.email)
    audit.record(db, ent=firm_id, company_id=None, user=user, entity="team_invite", entity_id=row.id,
                 action="update", before=before, after=audit.snapshot(row, AUDIT_FIELDS), reason="accepted",
                 label=row.email)
    await db.flush()
    await bind_session_user(db, str(user.id), str(prev_firm) if prev_firm else None)
    if existing is None:
        await memberships.sync_user_row(db, user)
    logger.info("invite.accepted id=%s firm=%s user=%s", row.id, firm_id, user.id)
    return membership


async def lookup(db, raw_token: str, now: datetime) -> dict:
    """What the public invite page shows: never the full address. 404 for anything that isn't a stored token."""
    if not raw_token or len(raw_token) > 100:
        raise HTTPException(404, NOT_VALID)
    row = await _invite_for_token(db, hash_token(raw_token))
    if row is None:
        raise HTTPException(404, NOT_VALID)
    people = await _users(db, [row.firm_id, row.invited_by])
    owner = people.get(row.firm_id)
    if owner is None:
        raise HTTPException(404, NOT_VALID)
    problem = state_problem(row, now)
    if problem is None and not firm_open(owner):
        problem = "firm_unavailable"
    return {"firm_name": firm_label(owner), "inviter_name": person_name(people.get(row.invited_by)),
            "role": row.role.value, "email_masked": mask_email(row.email), "expires_at": row.expires_at,
            "problem": problem}


async def mine(db, user: User, now: datetime) -> list[dict]:
    """Live invites to the caller's verified address, from firms that are reachable (never their own)."""
    if user.email_verified_at is None or user.role == UserRole.ADMIN:
        return []
    rows = [r for r in await _live_for_email(db, normalize_email(user.email), now) if r.firm_id != user.id]
    if not rows:
        return []
    owners = await _users(db, [r.firm_id for r in rows])
    return [{"id": str(r.id), "firm_name": firm_label(owners[r.firm_id]), "role": r.role.value,
             "expires_at": r.expires_at}
            for r in rows if firm_open(owners.get(r.firm_id))]


async def paused_in(db, user: User) -> list[str]:
    """Names of the firms where the person's place is switched off (a live membership with is_active false), so the
    Pending page can say so instead of asking for a new invite. Cleaned like any name that reaches a page."""
    if user.role == UserRole.ADMIN:
        return []
    rows = (await db.execute(select(Membership).where(
        Membership.user_id == user.id, Membership.removed_at.is_(None), Membership.is_active.is_(False),
        Membership.firm_id != user.id).order_by(Membership.created_at))).scalars().all()
    if not rows:
        return []
    owners = await _users(db, [r.firm_id for r in rows])
    names: list[str] = []
    for r in rows:
        if r.firm_id in owners:
            name = firm_label(owners[r.firm_id])
            if name not in names:
                names.append(name)
    return names


async def firm_list(db, firm_id: uuid.UUID, now: datetime) -> list[dict]:
    rows = await _live_for_firm(db, firm_id, now)
    people = await _users(db, [r.invited_by for r in rows])
    return [{"id": str(r.id), "email": r.email, "role": r.role.value, "seat_level": r.seat_level,
             "invited_by_name": person_name(people.get(r.invited_by)), "expires_at": r.expires_at}
            for r in rows]
