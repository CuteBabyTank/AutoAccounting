"""Billing schedule date maths (pure, no DB).

Occurrence n of a rule is always computed from the anchor, so a month-end
anchor (31st) clamps in short months and returns to the 31st afterwards.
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


def occurrence(rule: Rule, n: int) -> date:
    """The n-th (0-based) statement date."""
    if n < 0:
        raise ValueError("n must be >= 0")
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
