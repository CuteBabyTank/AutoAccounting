from datetime import date

from app.services.accounting.compute.billing_schedule import (
    Rule,
    due,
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
