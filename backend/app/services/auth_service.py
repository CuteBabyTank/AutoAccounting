"""Authentication service: Google SSO only."""

import asyncio
import base64
import logging
from datetime import datetime, timezone
from functools import lru_cache

import requests
from fastapi import HTTPException
from google.oauth2 import id_token
from google.auth.transport.requests import Request as GoogleRequest
from sqlalchemy import func, inspect as sa_inspect, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth.jwt import create_access_token
from app.services.memberships import default_ws, ensure_admin_space
from app.config import settings
from app.models.auth_token import AuthToken
from app.models.user import User, UserRole

logger = logging.getLogger("auth.audit")

# Effective dates of frontend/public/privacy.html and terms.html; bump one when its text changes.
PRIVACY_POLICY_VERSION = "2026-10-30"
TERMS_VERSION = "2026-10-30"
# 428 details the login page answers with the consent step: a new account, or one that hasn't accepted these versions.
# An update names what changed after a colon ("privacy_consent_updated:privacy,terms") so only that is shown.
CONSENT_REQUIRED = "privacy_consent_required"
CONSENT_UPDATED = "privacy_consent_updated"


class _GoogleSession(requests.Session):
    def request(self, method: str, url: str, **kwargs) -> requests.Response:
        kwargs["timeout"] = (5, 10)  # bounded connect/read time, including Google's default timeout
        return super().request(method, url, **kwargs)


@lru_cache(maxsize=1)
def _google_request() -> GoogleRequest:
    return GoogleRequest(session=_GoogleSession())


class _AccountDeactivated(Exception):
    """Distinct signal so we can surface a friendly message without leaking
    arbitrary text from Google's token-verification ValueError."""


def _changed_documents(user: User) -> list[str]:
    """The documents updated since this person last accepted them; empty means sign in without asking."""
    changed = []
    if user.privacy_policy_version != PRIVACY_POLICY_VERSION:
        changed.append("privacy")
    if user.terms_version != TERMS_VERSION:
        changed.append("terms")
    return changed


def _record_consent(user: User) -> None:
    """One checkbox accepts both the current privacy policy and terms of service."""
    now = datetime.now(timezone.utc)
    user.privacy_accepted_at = now
    user.privacy_policy_version = PRIVACY_POLICY_VERSION
    user.terms_accepted_at = now
    user.terms_version = TERMS_VERSION


async def google_login(
    db: AsyncSession, credential: str, client_id: str, accept_privacy: bool = False,
) -> tuple[User, str]:
    if not client_id:
        raise HTTPException(status_code=500, detail="Google Auth is not configured on the server")

    try:
        try:
            # clock_skew_in_seconds tolerates minor NTP drift between us and Google's
            # token issuer. Without it, a token minted right at a second boundary can be
            # rejected as "used too early" when our clock lags by ~1s (common on the
            # Docker Desktop VM locally, and possible under NTP jitter on Cloud Run).
            idinfo = await asyncio.to_thread(
                id_token.verify_oauth2_token, credential, _google_request(), client_id, clock_skew_in_seconds=10
            )
        except ValueError:
            # Token verification failure: do NOT propagate Google's error text;
            # it can vary across SDK versions and may include diagnostic detail.
            logger.warning("google_login_failed reason=invalid_token")
            raise HTTPException(status_code=401, detail="Invalid Google token")

        email = idinfo.get("email")
        if not email or not idinfo.get("email_verified", False):
            logger.warning("google_login_failed reason=missing_or_unverified_email")
            raise HTTPException(status_code=401, detail="Invalid Google token")

        result = await db.execute(select(User).where(func.lower(User.email) == email.lower()))
        user = result.scalar_one_or_none()

        if not user:
            if not accept_privacy:
                # Nothing is stored (not even the email in logs) until the person agrees; the login page asks
                # and sends the same token back.
                logger.info("google_registration_needs_consent")
                raise HTTPException(status_code=428, detail=CONSENT_REQUIRED)
            user = User(email=email, role=UserRole.UNVERIFIED, email_verified_at=datetime.now(timezone.utc))
            _record_consent(user)
            db.add(user)
            await db.commit()
            await db.refresh(user)
            logger.info("google_registration_success user_id=%s email=%s privacy_version=%s terms_version=%s",
                        user.id, email, PRIVACY_POLICY_VERSION, TERMS_VERSION)
        else:
            if not user.is_active or user.platform_disabled_at is not None:
                logger.warning("google_login_failed reason=deactivated user_id=%s email=%s", user.id, email)
                raise _AccountDeactivated()
            if user.email_verified_at is None:
                # Someone signed up with this email and a password but never proved they own it. Google just did
                # prove it: the inbox owner takes the account, and that unproven password stops working.
                user.email_verified_at = datetime.now(timezone.utc)
                user.password_hash = None
                user.password_changed_at = datetime.now(timezone.utc)
                # Any sign-up link still out there (and the password waiting on it) stops working.
                await db.execute(update(AuthToken).where(AuthToken.user_id == user.id, AuthToken.used_at.is_(None))
                                 .values(used_at=user.password_changed_at, pending_password_hash=None))
                await db.commit()
                await db.refresh(user)
                logger.warning("google_login_claimed_unverified_account user_id=%s", user.id)
            changed = _changed_documents(user)
            if changed:
                if not accept_privacy:
                    logger.info("google_login_needs_consent user_id=%s privacy_version=%s terms_version=%s",
                                user.id, user.privacy_policy_version, user.terms_version)
                    raise HTTPException(status_code=428, detail=f"{CONSENT_UPDATED}:{','.join(changed)}")
                _record_consent(user)
                await db.commit()
                await db.refresh(user)
                logger.info("privacy_consent_recorded user_id=%s privacy_version=%s terms_version=%s",
                            user.id, PRIVACY_POLICY_VERSION, TERMS_VERSION)
            logger.info("google_login_success user_id=%s email=%s", user.id, email)

        if user.role == UserRole.UNVERIFIED:
            await _maybe_bootstrap_admin(db, user)

        token = create_access_token(str(user.id), ws=await default_ws(db, user),
                                    password_changed_at=user.password_changed_at)
        return user, token
    except _AccountDeactivated:
        raise HTTPException(status_code=403, detail="Account is deactivated")


def dev_login_enabled() -> bool:
    """Both an explicit opt-in flag and a development environment are required,
    so neither a forgotten ENVIRONMENT nor a stray flag can expose it alone."""
    return settings.enable_dev_login and settings.environment == "development"


DEV_ADMIN_EMAIL = "dev-admin@example.com"


async def dev_login(db: AsyncSession, email: str | None) -> tuple[User, str]:
    """Development-only sign-in, standing in for Google SSO until a client ID
    is configured. With no email it signs in as the oldest platform admin
    (or BOOTSTRAP_ADMIN_EMAIL / a dev admin on a fresh database). The first
    user on a database with no admin becomes the platform admin."""
    if not dev_login_enabled():
        raise HTTPException(status_code=404, detail="Not found")

    if not email:
        admin_email = (await db.execute(
            select(User.email).where(User.role == UserRole.ADMIN, User.is_active.is_(True))
            .order_by(User.created_at).limit(1)
        )).scalar_one_or_none()
        email = admin_email or settings.bootstrap_admin_email or DEV_ADMIN_EMAIL
    email = email.strip().lower()
    user = (await db.execute(select(User).where(User.email == email))).scalar_one_or_none()
    if not user:
        user = User(email=email, role=UserRole.UNVERIFIED)
        db.add(user)
        await db.commit()
        await db.refresh(user)
        logger.info("dev_registration user_id=%s email=%s", user.id, email)
    elif not user.is_active or user.platform_disabled_at is not None:
        raise HTTPException(status_code=403, detail="Account is deactivated")

    if user.role == UserRole.UNVERIFIED:
        has_admin = (await db.execute(
            select(User.id).where(User.role == UserRole.ADMIN).limit(1)
        )).first()
        if not has_admin:
            user.role = UserRole.ADMIN
            await ensure_admin_space(db, user)
            await db.commit()
            await db.refresh(user)
            logger.info("dev_bootstrap_admin_granted user_id=%s email=%s", user.id, email)

    logger.info("dev_login_success user_id=%s email=%s", user.id, email)
    return user, create_access_token(str(user.id), ws=await default_ws(db, user),
                                     password_changed_at=user.password_changed_at)


async def _maybe_bootstrap_admin(db: AsyncSession, user: User) -> None:
    """First sign-in of ``BOOTSTRAP_ADMIN_EMAIL`` becomes the platform admin,
    but only while the platform has no admin yet (a fresh database)."""
    wanted = (settings.bootstrap_admin_email or "").strip().lower()
    if not wanted or user.email.lower() != wanted:
        return
    has_admin = (await db.execute(
        select(User.id).where(User.role == UserRole.ADMIN).limit(1)
    )).first()
    if has_admin:
        return
    user.role = UserRole.ADMIN
    await ensure_admin_space(db, user)
    await db.commit()
    await db.refresh(user)
    logger.info("bootstrap_admin_granted user_id=%s email=%s", user.id, user.email)


def avatar_data_uri(user: User) -> str | None:
    """The profile picture as a data: URI, or None. Needs `avatar` loaded (it is deferred)."""
    if "avatar" in sa_inspect(user).unloaded or not user.avatar:
        return None
    return "data:image/webp;base64," + base64.b64encode(user.avatar).decode()


def user_to_response(user: User) -> dict:
    """Convert User model to UserResponse dict."""
    return {
        "id": str(user.id),
        "email": user.email,
        "nickname": user.nickname,
        "avatar": avatar_data_uri(user),
        "role": user.role.value if user.role else "unverified",
        "organization_name": user.organization_name,
        "is_active": user.is_active,
        "enterprise_id": str(user.enterprise_id) if user.enterprise_id else None,
        "space_id": str(getattr(user, "space_id", None) or "") or None,
        "created_at": user.created_at,
    }
