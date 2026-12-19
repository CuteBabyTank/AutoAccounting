"""Plan maths (pure, no DB, no I/O): cycles, plan state, seat limits and pool admission."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone
from typing import NamedTuple
from uuid import UUID

from app.services.accounting.compute.billing_schedule import Rule, occurrence

TRIAL_DAYS = 30
PENDING_DAYS = 30
_DOT_DOMAINS = {"gmail.com", "googlemail.com"}


@dataclass(frozen=True)
class SubView:
    plan_key: str
    status: str
    trial_ends_at: datetime | None = None
    cycle_anchor: datetime | None = None
    current_period_start: datetime | None = None
    current_period_end: datetime | None = None
    cancel_at_period_end: bool = False
    seats: dict | None = None
    interval: str | None = None
    custom_limits: dict | None = None
    pending_change: dict | None = None
    created_at: datetime | None = None


@dataclass(frozen=True)
class PlanView:
    key: str
    kind: str  # personal|seats|pack|custom
    pages: int = 0
    casper_tokens: int = 0
    seat_levels: dict | None = None
    min_seats: int = 1
    max_seats: int | None = None


class SeatUse(NamedTuple):
    limit: int
    used: int
    pending: int


def normalize_email(email: str) -> str:
    """Lowercase; drop +tag everywhere; gmail.com / googlemail.com also drop dots in the name."""
    local, _, domain = email.strip().lower().partition("@")
    local = local.split("+", 1)[0]
    if domain in _DOT_DOMAINS:
        local = local.replace(".", "")
    return f"{local}@{domain}"


def _utc(dt: datetime) -> datetime:
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def _month_step(anchor: datetime, n: int) -> datetime:
    d = occurrence(Rule("monthly", anchor.date(), "never", None, None), n)
    return datetime.combine(d, anchor.timetz())


def _monthly_from(anchor: datetime, now: datetime) -> tuple[datetime, datetime]:
    if now < anchor:
        return anchor, _month_step(anchor, 1)
    n = (now.year - anchor.year) * 12 + now.month - anchor.month
    while n > 0 and _month_step(anchor, n) > now:
        n -= 1
    while _month_step(anchor, n + 1) <= now:
        n += 1
    return _month_step(anchor, n), _month_step(anchor, n + 1)


def cycle_window(sub: SubView, now: datetime) -> tuple[datetime, datetime]:
    """The page cycle containing `now` as (start, end)."""
    now = _utc(now)
    if sub.status == "trial" and sub.trial_ends_at:
        end = _utc(sub.trial_ends_at)
        return end - timedelta(days=TRIAL_DAYS), end
    if (sub.plan_key not in ("custom",) and sub.status != "custom" and sub.interval != "year"
            and sub.current_period_start and sub.current_period_end):
        return _utc(sub.current_period_start), _utc(sub.current_period_end)
    if sub.cycle_anchor:
        return _monthly_from(_utc(sub.cycle_anchor), now)
    start = datetime(now.year, now.month, 1, tzinfo=timezone.utc)
    nxt = datetime(now.year + (now.month == 12), now.month % 12 + 1, 1, tzinfo=timezone.utc)
    return start, nxt


def _custom_ends(sub: SubView) -> datetime | None:
    raw = (sub.custom_limits or {}).get("ends_at")
    if not raw:
        return None
    if isinstance(raw, datetime):
        return _utc(raw)
    if isinstance(raw, date):
        return datetime.combine(raw, time.min, tzinfo=timezone.utc)
    return _utc(datetime.fromisoformat(str(raw).replace("Z", "+00:00")))


def lapse_reason(sub: SubView | None, now: datetime) -> str | None:
    """Why the firm can't read pages: trial_over, ended, no_plan; None while active."""
    now = _utc(now)
    if sub is None:
        return "no_plan"
    if sub.status == "trial":
        return None if sub.trial_ends_at and _utc(sub.trial_ends_at) > now else "trial_over"
    if sub.status in ("active", "past_due"):
        return None
    if sub.status == "canceled":
        return None if sub.current_period_end and _utc(sub.current_period_end) > now else "ended"
    if sub.status == "custom":
        ends = _custom_ends(sub)
        return None if ends is None or ends > now else "ended"
    if sub.status == "lapsed":
        return "trial_over" if sub.plan_key == "trial" else "ended"
    return "no_plan"


def plan_state(sub: SubView | None, now: datetime) -> str:
    """active | trial | custom | lapsed."""
    if lapse_reason(sub, now) is not None or sub is None:
        return "lapsed"
    return {"trial": "trial", "custom": "custom"}.get(sub.status, "active")


def _is_custom(sub: SubView, plan: PlanView) -> bool:
    return sub.status == "custom" or plan.kind == "custom"


def seat_limits(sub: SubView, plan: PlanView, seat_level: str, now: datetime) -> tuple[int, int]:
    """(pages, Casper tokens per day) for one seat. A pending change never alters
    these: `plan` is the current plan until the change's date passes."""
    if _is_custom(sub, plan):
        c = sub.custom_limits or {}
        return int(c.get("pages", 0)), int(c.get("casper_tokens", 0))
    if plan.kind == "seats":
        lvl = (plan.seat_levels or {}).get(seat_level)
        if not lvl:
            return 0, 0
        return int(lvl.get("pages", 0)), int(lvl.get("casper_tokens", 0))
    return plan.pages, plan.casper_tokens


def seat_capacity(sub: SubView, plan: PlanView) -> dict[str, int]:
    """Seats per level."""
    if _is_custom(sub, plan):
        return {"pro": int((sub.custom_limits or {}).get("seats", 1))}
    if plan.kind == "seats":
        return {k: int(v) for k, v in (sub.seats or {}).items()}
    return {"pro": 1}


def admission_ok(seats: dict[UUID, SeatUse], pool: int) -> bool:
    """True when pages beyond every seat's limit fit in the firm pool."""
    return sum(max(0, s.used + s.pending - s.limit) for s in seats.values()) <= pool


def split_debit(limit: int, used: int, pages: int) -> tuple[int, int]:
    """(seat pages, pool pages): pages beyond the seat's limit go to the pool."""
    seat = max(0, min(pages, limit - used))
    return seat, pages - seat


def pending_change(plan_key: str, now: datetime) -> dict:
    """The `pending_change` value: the old limits keep applying for 30 days."""
    return {"plan_key": plan_key, "at": (now + timedelta(days=PENDING_DAYS)).isoformat()}
