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
    """Lowercase; drop +tag everywhere; gmail.com / googlemail.com also drop dots in the name,
    and googlemail.com reads as gmail.com."""
    local, _, domain = email.strip().lower().partition("@")
    local = local.split("+", 1)[0]
    if domain in _DOT_DOMAINS:
        local = local.replace(".", "")
        domain = "gmail.com"  # the same mailbox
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
        # A trial is one cycle from when it began (`cycle_anchor`) to its end: an admin extension moves only the
        # end, so pages already read keep counting (extending adds time, not pages).
        end = _utc(sub.trial_ends_at)
        start = _utc(sub.cycle_anchor) if sub.cycle_anchor else end - timedelta(days=TRIAL_DAYS)
        return min(start, end), end
    custom = sub.plan_key == "custom" or sub.status == "custom"
    start = _utc(sub.current_period_start) if sub.current_period_start else None
    end = _utc(sub.current_period_end) if sub.current_period_end else None
    if not custom and sub.interval != "year" and start and end:
        if start <= now < end:
            return start, end
        return _monthly_from(start, now)  # stale or future period: step monthly from its start
    anchor = _utc(sub.cycle_anchor) if sub.cycle_anchor else start
    if anchor:
        return _monthly_from(anchor, now)
    first = datetime(now.year, now.month, 1, tzinfo=timezone.utc)
    nxt = datetime(now.year + (now.month == 12), now.month % 12 + 1, 1, tzinfo=timezone.utc)
    return first, nxt


def _custom_ends(sub: SubView) -> datetime | None:
    raw = (sub.custom_limits or {}).get("ends_at")
    if not raw:
        return None
    if isinstance(raw, datetime):
        return _utc(raw)
    if isinstance(raw, date):
        return datetime.combine(raw, time.min, tzinfo=timezone.utc)
    try:
        return _utc(datetime.fromisoformat(str(raw).replace("Z", "+00:00")))
    except ValueError:
        return datetime.min.replace(tzinfo=timezone.utc)  # malformed: treat as ended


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
        if sub.plan_key != "custom" and pending_due(sub, now):
            return "ended"  # moved off Custom and the notice is over: choose a plan (a Polar payment sets active)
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


def _pending_at(sub: SubView) -> datetime | None:
    if not sub.pending_change:
        return None
    raw = sub.pending_change.get("at") if isinstance(sub.pending_change, dict) else None
    if not raw:
        return datetime.min.replace(tzinfo=timezone.utc)  # a notice without a date: over (fail closed)
    if isinstance(raw, datetime):
        return _utc(raw)
    try:
        return _utc(datetime.fromisoformat(str(raw).replace("Z", "+00:00")))
    except ValueError:
        return datetime.min.replace(tzinfo=timezone.utc)  # malformed: the notice is over (fail closed)


def pending_due(sub: SubView, now: datetime) -> bool:
    """True once a pending change's date has been reached."""
    at = _pending_at(sub)
    return at is not None and at <= _utc(now)


def old_custom_applies(sub: SubView, plan: PlanView, now: datetime) -> bool:
    """Custom limits apply on a custom plan, and during the notice after a move off Custom."""
    if sub.status == "custom" or plan.kind == "custom":
        return True
    at = _pending_at(sub)
    return bool(sub.custom_limits) and at is not None and at > _utc(now)


def seat_limits(sub: SubView, plan: PlanView, seat_level: str, now: datetime) -> tuple[int, int]:
    """(pages, Casper tokens per day) for one seat."""
    if old_custom_applies(sub, plan, now):
        c = sub.custom_limits or {}
        return int(c.get("pages", 0)), int(c.get("casper_tokens", 0))
    if plan.kind == "seats":
        lvl = (plan.seat_levels or {}).get(seat_level)
        if not lvl:
            return 0, 0
        return int(lvl.get("pages", 0)), int(lvl.get("casper_tokens", 0))
    return plan.pages, plan.casper_tokens


def below_min_seats(sub: SubView, plan: PlanView, now: datetime) -> bool:
    """A seats plan with fewer seats than its minimum (only one level paid, or seats lowered outside our checks,
    e.g. in Polar's checkout or portal): it gets no seat limits until it reaches the minimum."""
    if plan.kind != "seats" or old_custom_applies(sub, plan, now):
        return False
    return sum(max(0, int(v)) for v in (sub.seats or {}).values()) < max(1, plan.min_seats)


def seat_capacity(sub: SubView, plan: PlanView, now: datetime) -> dict[str, int]:
    """Seats per level (none below the plan's minimum: `below_min_seats`)."""
    if old_custom_applies(sub, plan, now):
        return {"pro": int((sub.custom_limits or {}).get("seats", 1))}
    if plan.kind == "seats":
        if below_min_seats(sub, plan, now):
            return {}
        return {k: int(v) for k, v in (sub.seats or {}).items()}
    return {"pro": 1}


def only_level(sub: SubView | None, plan: PlanView | None, now: datetime) -> str | None:
    """The one seat level a Company firm pays for: everyone sits on it, whatever level their membership holds. None
    off Company, and for a firm that has both levels."""
    if sub is None or plan is None or plan.kind != "seats" or old_custom_applies(sub, plan, now):
        return None
    levels = [k for k, v in (sub.seats or {}).items() if int(v) > 0]
    return levels[0] if len(levels) == 1 else None


def used_pct(used: int, limit: int) -> int:
    """Percent of a limit used, for every meter: rounded half up, at most 100; a limit of 0 reads as used up."""
    if limit <= 0:
        return 100
    return min(100, (200 * max(0, used) + limit) // (2 * limit))


def paid_capacity(sub: SubView, plan: PlanView, now: datetime) -> int:
    """Pages the plan's seats pay for in one cycle: every paid seat, filled or not, at its level's limit."""
    per_level = plan.kind == "seats" and not old_custom_applies(sub, plan, now)
    return sum(int(n) * seat_limits(sub, plan, level if per_level else "pro", now)[0]
               for level, n in seat_capacity(sub, plan, now).items())


def pool_needed(seats: dict[UUID, SeatUse], room: int | None = None) -> int:
    """Pending pages the pool must cover: each seat's pending pages beyond what is left of its limit, plus the
    seat-funded rest beyond `room`, what is left of the firm's paid capacity this cycle (pages read by people who
    have since left or changed level still count there, so swapping people never refills a seat)."""
    from_seats = from_pool = 0
    for s in seats.values():
        take = min(s.pending, max(0, s.limit - s.used))
        from_seats += take
        from_pool += s.pending - take
    if room is not None:
        from_pool += max(0, from_seats - room)
    return from_pool


def admission_ok(seats: dict[UUID, SeatUse], pool: int, room: int | None = None) -> bool:
    """True when the pending pages that no seat (or, with `room`, no paid capacity) covers fit in the firm pool."""
    return pool_needed(seats, room) <= pool


def split_debit(limit: int, used: int, pages: int) -> tuple[int, int]:
    """(seat pages, pool pages): pages beyond the seat's limit go to the pool."""
    seat = max(0, min(pages, limit - used))
    return seat, pages - seat


def pending_change(plan_key: str, now: datetime) -> dict:
    """The `pending_change` value: the old limits keep applying for 30 days."""
    return {"plan_key": plan_key, "at": (now + timedelta(days=PENDING_DAYS)).isoformat()}
