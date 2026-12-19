"""Daily assistant allowances and additive usage counters; days follow Manila."""

import math
import uuid
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo

from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.models.accounting import AAAssistantUsage
from app.models.user import User, UserRole
from app.services.plans import allowance
from app.services.plans.compute import used_pct

MANILA = ZoneInfo("Asia/Manila")
COUNTERS = ("turns", "calls", "prompt_tokens", "completion_tokens", "cached_tokens")
CAP_MESSAGES = {
    "firm": "Your firm has used today's assistant allowance. It resets at midnight Manila time.",
    "user": "You have used today's assistant allowance. It resets at midnight Manila time.",
}


def today() -> date:
    return datetime.now(MANILA).date()


def seconds_to_midnight(now: datetime | None = None) -> int:
    local = (now or datetime.now(MANILA)).astimezone(MANILA)
    return max(1, math.ceil((next_midnight(local) - local).total_seconds()))


def next_midnight(now: datetime | None = None) -> datetime:
    local = (now or datetime.now(MANILA)).astimezone(MANILA)
    return datetime.combine(local.date() + timedelta(days=1), time.min, tzinfo=MANILA)


def cap_reason(firm: int, user: int, firm_cap: int, user_cap: int, zero_disables: bool = True) -> str | None:
    """Which daily cap is reached. Settings caps (`zero_disables`): 0 means no cap. Plan caps: 0 means none."""
    if (firm_cap or not zero_disables) and firm >= firm_cap:
        return "firm"
    if (user_cap or not zero_disables) and user >= user_cap:
        return "user"
    return None


@dataclass(frozen=True)
class Caps:
    """Daily token caps for one person in one space. `plan` caps come from the firm's plan (0 = no allowance);
    otherwise they are the settings caps of a platform-admin space (0 = no cap). `lapse` is the plan's
    `lapse_reason` when it has lapsed (no Casper at all)."""
    firm: int
    user: int
    plan: bool = True
    lapse: str | None = None

    def reason(self, firm_used: int, user_used: int) -> str | None:
        return cap_reason(firm_used, user_used, self.firm, self.user, zero_disables=not self.plan)


def meter(used: int, caps: Caps, now: datetime | None = None) -> dict:
    """The person's own usage against their cap, for the composer: percent used (`compute.used_pct`, the same as the
    usage page), when it resets, and a warning from 80%. A plan cap of 0 reads as used up; a settings cap of 0 (no cap) as unused."""
    pct = used_pct(used, caps.user) if caps.user or caps.plan else 0
    return {"used_pct": pct, "resets_at": next_midnight(now).isoformat(), "warn": pct >= 80}


async def caps(db: AsyncSession, ent: uuid.UUID, user_id: uuid.UUID) -> Caps:
    """The caps for `user_id` in the firm `ent`: the casper tokens of their seat (0 without one), and for the firm
    the sum over every seat (`allowance.casper_table`). A platform-admin space keeps the settings caps."""
    owner = await db.get(User, ent)
    if owner is not None and owner.role == UserRole.ADMIN:
        return Caps(settings.assistant_firm_daily_tokens, settings.assistant_user_daily_tokens, plan=False)
    now = datetime.now(timezone.utc)
    sub, plan = await allowance.load(db, ent)
    lapsed = allowance.lapse(sub, ent, now)
    if lapsed is not None or sub is None or plan is None:
        return Caps(0, 0, lapse=lapsed or "no_plan")
    table = allowance.casper_table(sub, plan, await allowance.seat_levels(db, ent), now)
    return Caps(sum(table.values()), table.get(user_id, 0))


class PlatformUsage:
    # Per instance; production runs at most one instance. Restarts reset this safety cap.
    def __init__(self) -> None:
        self.day: date | None = None
        self.tokens = 0

    def _reset(self, day: date) -> None:
        if self.day != day:
            self.day, self.tokens = day, 0

    def limited(self, day: date) -> bool:
        self._reset(day)
        cap = settings.assistant_platform_daily_tokens
        return bool(cap and self.tokens >= cap)

    def add(self, totals: dict, day: date) -> None:
        self._reset(day)
        self.tokens += totals.get("prompt", 0) + totals.get("completion", 0)


platform = PlatformUsage()


def token_total(totals: dict) -> int:
    # Cached input is already included in prompt_tokens.
    return totals["prompt_tokens"] + totals["completion_tokens"]


async def daily(db: AsyncSession, ent: uuid.UUID, user_id: uuid.UUID, day: date) -> dict:
    columns = [func.coalesce(func.sum(getattr(AAAssistantUsage, key)), 0).label(key) for key in COUNTERS]
    query = select(*columns).where(AAAssistantUsage.enterprise_id == ent, AAAssistantUsage.day == day)
    firm = (await db.execute(query)).mappings().one()
    person = (await db.execute(query.where(AAAssistantUsage.user_id == user_id))).mappings().one()
    # SUM over BIGINT is NUMERIC in Postgres: plain ints for JSON.
    return {"firm": {k: int(v) for k, v in firm.items()}, "user": {k: int(v) for k, v in person.items()}}


async def record(db: AsyncSession, ent: uuid.UUID, user_id: uuid.UUID, day: date, totals: dict) -> None:
    statement = insert(AAAssistantUsage).values(
        enterprise_id=ent, user_id=user_id, day=day, turns=1, calls=totals["calls"],
        prompt_tokens=totals["prompt"], completion_tokens=totals["completion"], cached_tokens=totals["cached"],
    )
    await db.execute(statement.on_conflict_do_update(
        index_elements=["enterprise_id", "user_id", "day"],
        set_={**{key: getattr(AAAssistantUsage, key) + getattr(statement.excluded, key) for key in COUNTERS},
              "updated_at": func.now()},
    ))


async def report(db: AsyncSession, days: int) -> list[dict]:
    end = today()
    rows = await db.execute(select(
        AAAssistantUsage.enterprise_id, AAAssistantUsage.day,
        *(func.sum(getattr(AAAssistantUsage, key)).label(key) for key in COUNTERS),
    ).where(AAAssistantUsage.day.between(end - timedelta(days=days - 1), end))
      .group_by(AAAssistantUsage.enterprise_id, AAAssistantUsage.day)
      .order_by(AAAssistantUsage.day.desc(), AAAssistantUsage.enterprise_id))
    return [dict(row) for row in rows.mappings()]
