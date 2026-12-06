from datetime import date

from app.services.accounting.compute.billing_schedule import (
    Rule,
    due,
    edited_offset,
    expand,
    next_dates,
    occurrence,
    period_label,
    rule_problem,
)


def r(freq, anchor, **kw):
    return Rule(freq, anchor, kw.get("end_kind", "never"), kw.get("end_date"), kw.get("end_count"))


def test_month_end_clamp_from_anchor():
    rule = r("monthly", date(2027, 1, 31))
    assert [occurrence(rule, i) for i in range(3)] == [date(2027, 1, 31), date(2027, 2, 28), date(2027, 3, 31)]
    assert occurrence(r("monthly", date(2028, 1, 31)), 1) == date(2028, 2, 29)


def test_biweekly_and_quarterly():
    assert occurrence(r("biweekly", date(2027, 1, 5)), 2) == date(2027, 2, 2)
    assert occurrence(r("quarterly", date(2026, 11, 30)), 1) == date(2027, 2, 28)


def test_yearly_feb_29_clamps_in_non_leap_years():
    rule = r("yearly", date(2028, 2, 29))
    assert [occurrence(rule, i) for i in range(5)] == [
        date(2028, 2, 29), date(2029, 2, 28), date(2030, 2, 28), date(2031, 2, 28), date(2032, 2, 29),
    ]


def test_end_by_date_inclusive_and_count():
    rule = r("monthly", date(2027, 1, 5), end_kind="date", end_date=date(2027, 3, 5))
    assert [d for _, d in due(rule, 0, date(2027, 12, 31))] == [date(2027, 1, 5), date(2027, 2, 5), date(2027, 3, 5)]
    assert len(due(r("weekly", date(2027, 1, 1), end_kind="count", end_count=2), 0, date(2027, 6, 1))) == 2


def test_next_dates_respects_count():
    rule = r("monthly", date(2027, 1, 5), end_kind="count", end_count=4)
    assert next_dates(rule, 2, date(2027, 1, 1)) == [date(2027, 3, 5), date(2027, 4, 5)]
    assert next_dates(rule, 4, date(2027, 1, 1)) == []


def test_due_skips_created():
    rule = r("monthly", date(2027, 1, 5))
    assert due(rule, 2, date(2027, 3, 10)) == [(2, date(2027, 3, 5))]
    assert next_dates(rule, 3, date(2027, 3, 10)) == [date(2027, 4, 5), date(2027, 5, 5), date(2027, 6, 5)]


def test_due_is_capped():
    assert len(due(r("weekly", date(2000, 1, 1)), 0, date(2027, 1, 1))) == 400


def test_period_labels():
    assert period_label("monthly", date(2027, 1, 5)) == "January 2027"
    assert period_label("quarterly", date(2027, 5, 1)) == "Q2 2027"
    assert period_label("yearly", date(2027, 5, 1)) == "2027"
    assert period_label("weekly", date(2027, 1, 5)) == "Jan 5 to Jan 11, 2027"
    assert period_label("biweekly", date(2027, 1, 5)) == "Jan 5 to Jan 18, 2027"
    assert period_label("weekly", date(2026, 12, 29)) == "Dec 29, 2026 to Jan 4, 2027"


def test_expand():
    assert expand("Retainer for {period}", "Q1 2027") == "Retainer for Q1 2027"


def test_rule_problem():
    ok = r("monthly", date(2027, 1, 5))
    assert rule_problem(ok) is None
    assert rule_problem(r("daily", date(2027, 1, 5))) == "Pick how often to bill."
    assert rule_problem(r("monthly", date(2027, 1, 5), end_kind="date")) == "The end date must be on or after the first statement."
    assert rule_problem(r("monthly", date(2027, 1, 5), end_kind="date", end_date=date(2027, 1, 4))) == (
        "The end date must be on or after the first statement."
    )
    assert rule_problem(r("monthly", date(2027, 1, 5), end_kind="date", end_date=date(2027, 1, 5))) is None
    for bad in (None, 0, 601):
        assert rule_problem(r("monthly", date(2027, 1, 5), end_kind="count", end_count=bad)) == (
            "Number of statements must be between 1 and 600."
        )
    assert rule_problem(r("monthly", date(2027, 1, 5), end_kind="count", end_count=600)) is None
    assert rule_problem(r("monthly", date(2027, 1, 5), end_kind="forever")) == "Pick when billing ends."


# --- rebase (Controller Ruling S): a resume or a rule change never back-dates -------------------------------

def _with(rule, offset):
    return Rule(rule.frequency, rule.anchor, rule.end_kind, rule.end_date, rule.end_count, offset)


def test_resume_after_three_paused_months_back_dates_nothing():
    rule = r("monthly", date(2027, 1, 5))
    made = 2                                   # Jan 5 and Feb 5 went out, then it was paused
    today = date(2027, 5, 20)                  # resumed after Mar, Apr and May were skipped
    offset = edited_offset(rule, rule, made, False, True, today)
    resumed = _with(rule, offset)
    assert due(resumed, made, today) == []      # no drafts for the paused months
    assert next_dates(resumed, made, today, 2) == [date(2027, 6, 5), date(2027, 7, 5)]
    assert all(d >= today for d in next_dates(resumed, made, today, 3))


def test_resume_on_an_occurrence_day_bills_that_day_once():
    rule = r("monthly", date(2027, 1, 5))
    today = date(2027, 4, 5)
    resumed = _with(rule, edited_offset(rule, rule, 1, False, True, today))
    assert due(resumed, 1, today) == [(1, date(2027, 4, 5))]


def test_monthly_to_weekly_change_makes_no_burst():
    old = r("monthly", date(2027, 1, 5))
    made = 3                                   # Jan 5, Feb 5, Mar 5
    today = date(2027, 3, 20)
    new = r("weekly", date(2027, 1, 5))
    offset = edited_offset(old, new, made, True, True, today)
    weekly = _with(new, offset)
    assert due(weekly, made, today) == []
    first = next_dates(weekly, made, today, 1)[0]
    assert first >= today and first.weekday() == date(2027, 1, 5).weekday() and (first - today).days < 7


def test_rebase_never_repeats_the_last_statement_date():
    old = r("monthly", date(2027, 1, 5))
    today = date(2027, 3, 5)                  # the Mar 5 statement already exists (3 made)
    new = r("weekly", date(2027, 2, 26))      # weekly Fridays: Feb 26, Mar 5, Mar 12...
    weekly = _with(new, edited_offset(old, new, 3, True, True, today))
    assert next_dates(weekly, 3, today, 1) == [date(2027, 3, 12)]   # Mar 5 was already billed


def test_after_n_statements_still_counts_statements_made_across_a_rebase():
    rule = r("monthly", date(2027, 1, 5), end_kind="count", end_count=4)
    made = 2
    today = date(2027, 6, 1)
    resumed = _with(rule, edited_offset(rule, rule, made, False, True, today))
    assert next_dates(resumed, made, today, 10) == [date(2027, 6, 5), date(2027, 7, 5)]   # 2 more, 4 in all


def test_unchanged_active_schedule_keeps_its_offset_and_new_rule_without_statements_starts_at_anchor():
    old = _with(r("monthly", date(2027, 1, 5)), 3)
    today = date(2027, 6, 1)
    assert edited_offset(old, old, 2, True, True, today) == 3
    assert edited_offset(old, old, 2, True, False, today) == 3          # pausing changes nothing
    new = r("monthly", date(2027, 6, 10))
    assert edited_offset(old, new, 0, True, True, today) == 0


def test_month_end_anchor_survives_a_rebase():
    rule = r("monthly", date(2027, 1, 31))
    today = date(2027, 2, 10)
    resumed = _with(rule, edited_offset(rule, rule, 1, False, True, today))
    assert next_dates(resumed, 1, today, 3) == [date(2027, 2, 28), date(2027, 3, 31), date(2027, 4, 30)]
