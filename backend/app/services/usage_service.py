"""
Usage tracking: monthly page counts per firm (admin stats) and the legacy page-rate config (read only).

Page admission and charging live in `services/plans/allowance.py`; the peso budget no longer gates or is debited.
"""

from datetime import datetime, timezone
from typing import Optional

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.api_usage import ApiUsage
from app.models.user import User, UserRole


async def get_enterprise_for_user(db: AsyncSession, user: User) -> Optional[User]:
    """Resolve the billing/usage owner for a user.
    Returns the user themselves if enterprise, their parent enterprise if employee,
    None for platform admin or unverified users.
    """
    if user.role == UserRole.ADMIN:
        return None
    if user.role == UserRole.ENTERPRISE:
        return user
    # Employee or unverified: load their parent enterprise
    if user.enterprise_id:
        result = await db.execute(select(User).where(User.id == user.enterprise_id))
        return result.scalar_one_or_none()
    return None


async def get_or_create_usage(db: AsyncSession, enterprise_id, year: int, month: int) -> ApiUsage:
    """Get or create the usage record for an admin in a given month."""
    result = await db.execute(
        select(ApiUsage).execution_options(populate_existing=True).where(
            ApiUsage.enterprise_id == enterprise_id,
            ApiUsage.year == year,
            ApiUsage.month == month,
        )
    )
    usage = result.scalar_one_or_none()
    if usage is None:
        usage = ApiUsage(enterprise_id=enterprise_id, year=year, month=month, pages_used=0)
        db.add(usage)
        await db.flush()
    return usage


async def increment_usage(db: AsyncSession, enterprise_id, page_count: int) -> ApiUsage:
    """Increment page usage for the current month."""
    now = datetime.now(timezone.utc)
    usage = await get_or_create_usage(db, enterprise_id, now.year, now.month)
    usage.pages_used += page_count
    await db.flush()
    return usage


DEFAULT_USAGE_CAP: Optional[int] = None  # default = unlimited (display only)


def _effective_cap(user: User) -> Optional[int]:
    """Legacy monthly page cap shown in usage stats (global_usage_cap overrides usage_cap; None = unlimited).
    It no longer gates anything."""
    if user.global_usage_cap is not None:
        return user.global_usage_cap
    if user.usage_cap is not None:
        return user.usage_cap
    return DEFAULT_USAGE_CAP


async def _resolve_admin_rate_config(db: AsyncSession) -> tuple[Optional[float], Optional[list]]:
    """Pull platform admin's flat rate + tiers (either may be null)."""
    result = await db.execute(
        select(User.page_rate, User.page_rate_tiers)
        .where(User.role == UserRole.ADMIN)
        .limit(1)
    )
    row = result.first()
    if not row:
        return None, None
    return row[0], row[1]


async def get_effective_rate_config(
    db: AsyncSession, enterprise: User
) -> tuple[Optional[float], Optional[list]]:
    """Resolve enterprise's effective rate config.

    Per-enterprise tiers override per-enterprise flat which override admin's
    tiers which override admin's flat. Returns (flat_rate, tiers), at most
    one of the two is non-null in normal config.
    """
    if enterprise.page_rate_tiers:
        return None, enterprise.page_rate_tiers
    if enterprise.special_page_rate is not None:
        return enterprise.special_page_rate, None
    admin_flat, admin_tiers = await _resolve_admin_rate_config(db)
    if admin_tiers:
        return None, admin_tiers
    return admin_flat, None


async def get_usage_stats(db: AsyncSession, enterprise_id) -> dict:
    """Get usage stats for an admin for the current month."""
    result = await db.execute(select(User).where(User.id == enterprise_id))
    enterprise = result.scalar_one_or_none()
    if not enterprise:
        return {}

    now = datetime.now(timezone.utc)
    usage = await get_or_create_usage(db, enterprise_id, now.year, now.month)
    cap = _effective_cap(enterprise)

    return {
        "pages_used": usage.pages_used,
        "usage_cap": enterprise.usage_cap,
        "global_usage_cap": enterprise.global_usage_cap,
        "effective_cap": cap,
        "remaining": max(0, cap - usage.pages_used) if cap is not None else None,
        "year": now.year,
        "month": now.month,
    }
