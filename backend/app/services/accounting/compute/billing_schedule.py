"""Billing schedule date maths (pure, no DB).

Occurrence n of a rule is always computed from the anchor, so a month-end
anchor (31st) clamps in short months and returns to the 31st afterwards.

Statement k (0-based, k = how many the schedule has made before it) falls on
anchor step k + ``offset``. The offset starts at 0 and is moved only by
``rebase`` (a resume, or a new frequency / anchor after statements exist), so
the next statement is the first step on or after today and nothing is
back-dated, while "after N statements" still counts statements actually made.
"""

from __future__ import annotations

import calendar
from dataclasses import dataclass
from datetime import date, timedelta

FREQUENCIES = ("weekly", "biweekly", "monthly", "quarterly", "yearly")
END_KINDS = ("never", "date", "count")
MAX_COUNT = 600
DUE_LIMIT = 400

_MONTH_STEP = {"monthly": 1, "quarterly": 3, "yearly": 12}
_DAY_STEP = {"weekly": 7, "biweekly": 14}
_MONTHS = ("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")
_MONTH_NAMES = (
    "January", "February", "March", "April", "May", "June",
    "July", "August", "September", "October", "November", "December",
)


@dataclass(frozen=True)
class Rule:
    frequency: str
    anchor: date
    end_kind: str
    end_date: date | None
    end_count: int | None
    offset: int = 0


def occurrence(rule: Rule, n: int) -> date:
    """The n-th (0-based) statement date."""
    if n < 0:
        raise ValueError("n must be >= 0")
    n += rule.offset
    if n < 0:
        raise ValueError("before the anchor")
    if rule.frequency in _DAY_STEP:
        return rule.anchor + timedelta(days=_DAY_STEP[rule.frequency] * n)
    if rule.frequency in _MONTH_STEP:
        months = rule.anchor.month - 1 + _MONTH_STEP[rule.frequency] * n
        year = rule.anchor.year + months // 12
        month = months % 12 + 1
        day = min(rule.anchor.day, calendar.monthrange(year, month)[1])
        return date(year, month, day)
    raise ValueError("unknown frequency")


def occurrences(rule: Rule, *, start_index: int, until: date, limit: int = DUE_LIMIT) -> list[tuple[int, date]]:
    """(index, date) from start_index while date <= until and the rule's end allows, at most limit."""
    out: list[tuple[int, date]] = []
    i = max(start_index, 0)
    while len(out) < limit:
        if rule.end_kind == "count" and rule.end_count is not None and i >= rule.end_count:
            break
        try:
            d = occurrence(rule, i)
        except (OverflowError, ValueError):
            break
        if d > until or (rule.end_kind == "date" and rule.end_date is not None and d > rule.end_date):
            break
        out.append((i, d))
        i += 1
    return out


def next_dates(rule: Rule, created_count: int, today: date, n: int = 3) -> list[date]:
    """Preview: the next n occurrences (index >= created_count), whenever they fall."""
    return [d for _, d in occurrences(rule, start_index=created_count, until=date.max, limit=n)]


def due(rule: Rule, created_count: int, today: date) -> list[tuple[int, date]]:
    """Occurrences not yet created whose date is on or before today."""
    return occurrences(rule, start_index=created_count, until=today, limit=DUE_LIMIT)


REBASE_LIMIT = 20000


def rebase(rule: Rule, created_count: int, today: date, after: date | None = None) -> int:
    """The offset that makes statement ``created_count`` the first anchor step on or after ``today`` (and after
    ``after``, the last statement's date, so a step is never billed twice). Steps in between are skipped, never
    back-filled. ``rule.offset`` is ignored: steps are counted from the anchor."""
    base = Rule(rule.frequency, rule.anchor, rule.end_kind, rule.end_date, rule.end_count)
    floor = today if after is None or after < today else after + timedelta(days=1)
    for j in range(REBASE_LIMIT):
        try:
            d = occurrence(base, j)
        except (OverflowError, ValueError):
            break
        if d >= floor:
            return j - created_count
    return rule.offset


def edited_offset(old: Rule, new: Rule, created_count: int, was_active: bool, active: bool, today: date,
                  last_issued: date | None) -> int:
    """The offset after a schedule edit (Controller Ruling S): a resume, or a new frequency / anchor once statements
    exist, restarts at the first step on or after today (and after the last statement), so nothing paused or
    re-counted is back-dated. A new rule with nothing made yet starts from its anchor (offset 0).
    ``last_issued`` is the schedule's real last statement date (any status), never a computed one."""
    rule_changed = (old.frequency, old.anchor) != (new.frequency, new.anchor)
    if (active and not was_active) or (rule_changed and created_count > 0):
        return rebase(new, created_count, today, last_issued)
    return 0 if rule_changed else old.offset


def _short(d: date, year: bool) -> str:
    base = f"{_MONTHS[d.month - 1]} {d.day}"
    return f"{base}, {d.year}" if year else base


def period_label(frequency: str, issue: date) -> str:
    if frequency == "monthly":
        return f"{_MONTH_NAMES[issue.month - 1]} {issue.year}"
    if frequency == "quarterly":
        return f"Q{(issue.month - 1) // 3 + 1} {issue.year}"
    if frequency == "yearly":
        return str(issue.year)
    if frequency in _DAY_STEP:
        end = issue + timedelta(days=_DAY_STEP[frequency] - 1)
        if end.year != issue.year:
            return f"{_short(issue, True)} to {_short(end, True)}"
        return f"{_short(issue, False)} to {_short(end, True)}"
    raise ValueError("unknown frequency")


def expand(text: str, label: str) -> str:
    return text.replace("{period}", label)


def rule_problem(rule: Rule) -> str | None:
    if rule.frequency not in FREQUENCIES:
        return "Pick how often to bill."
    if rule.end_kind == "never":
        return None
    if rule.end_kind == "date":
        if rule.end_date is None or rule.end_date < rule.anchor:
            return "The end date must be on or after the first statement."
        return None
    if rule.end_kind == "count":
        if rule.end_count is None or not 1 <= rule.end_count <= MAX_COUNT:
            return f"Number of statements must be between 1 and {MAX_COUNT}."
        return None
    return "Pick when billing ends."
