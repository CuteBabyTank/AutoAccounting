from datetime import datetime, timedelta, timezone
from uuid import uuid4

from app.services.plans.compute import (
    PlanView, SeatUse, SubView, admission_ok, cycle_window, lapse_reason, normalize_email,
    pending_change, plan_state, seat_capacity, seat_limits, split_debit,
)

NOW = datetime(2027, 3, 5, 12, tzinfo=timezone.utc)
D = timedelta(days=1)
PRO = PlanView("pro", "personal", 2000, 600000)
COMPANY = PlanView("company", "seats", seat_levels={"pro": {"pages": 2000, "casper_tokens": 600000},
                                                    "max": {"pages": 10000, "casper_tokens": 3000000}}, min_seats=2)
CUSTOM = PlanView("custom", "custom")


def test_normalize_email():
    assert normalize_email("J.Doe+x@GoogleMail.com") == "jdoe@googlemail.com"
    assert normalize_email("a.b+c@firm.ph") == "a.b@firm.ph"


def test_yearly_window_clamps_month_end():
    sub = SubView("pro", "active", interval="year", cycle_anchor=datetime(2027, 1, 31, tzinfo=timezone.utc))
    assert cycle_window(sub, NOW) == (datetime(2027, 2, 28, tzinfo=timezone.utc), datetime(2027, 3, 31, tzinfo=timezone.utc))


def test_monthly_uses_polar_period_else_anchor():
    s, e = NOW - 3 * D, NOW + 27 * D
    assert cycle_window(SubView("pro", "active", interval="month", current_period_start=s, current_period_end=e), NOW) == (s, e)
    sub = SubView("pro", "active", interval="month", cycle_anchor=datetime(2027, 1, 20, tzinfo=timezone.utc))
    assert cycle_window(sub, NOW)[0] == datetime(2027, 2, 20, tzinfo=timezone.utc)


def test_trial_window_and_default():
    end = NOW + 10 * D
    assert cycle_window(SubView("trial", "trial", trial_ends_at=end), NOW) == (end - 30 * D, end)
    assert cycle_window(SubView("pro", "active"), NOW) == (datetime(2027, 3, 1, tzinfo=timezone.utc), datetime(2027, 4, 1, tzinfo=timezone.utc))


def test_states():
    assert (plan_state(SubView("trial", "trial", trial_ends_at=NOW - D), NOW), lapse_reason(SubView("trial", "trial", trial_ends_at=NOW - D), NOW)) == ("lapsed", "trial_over")
    assert plan_state(SubView("trial", "trial", trial_ends_at=NOW + D), NOW) == "trial"
    assert plan_state(SubView("pro", "canceled", current_period_end=NOW + D), NOW) == "active"
    assert lapse_reason(SubView("pro", "canceled", current_period_end=NOW - D), NOW) == "ended"
    past = SubView("custom", "custom", custom_limits={"ends_at": (NOW - D).isoformat()})
    assert (plan_state(past, NOW), lapse_reason(past, NOW)) == ("lapsed", "ended")
    assert plan_state(SubView("custom", "custom", custom_limits={}), NOW) == "custom"
    assert plan_state(SubView("pro", "past_due"), NOW) == "active"
    assert (plan_state(None, NOW), lapse_reason(None, NOW)) == ("lapsed", "no_plan")
    assert lapse_reason(SubView("pro", "lapsed"), NOW) == "ended"


def test_seat_limits_and_capacity():
    assert seat_limits(SubView("pro", "active"), PRO, "max", NOW) == (2000, 600000)
    assert seat_limits(SubView("company", "active"), COMPANY, "max", NOW) == (10000, 3000000)
    assert seat_limits(SubView("company", "active"), COMPANY, "zzz", NOW) == (0, 0)
    cust = SubView("custom", "custom", custom_limits={"seats": 4, "pages": 5000, "casper_tokens": 900000},
                   pending_change={"plan_key": "pro", "at": (NOW + D).isoformat()})
    assert seat_limits(cust, CUSTOM, "pro", NOW) == (5000, 900000)
    assert seat_capacity(cust, CUSTOM) == {"pro": 4}
    assert seat_capacity(SubView("pro", "active"), PRO) == {"pro": 1}
    assert seat_capacity(SubView("company", "active", seats={"pro": 2, "max": 1}), COMPANY) == {"pro": 2, "max": 1}


def test_admission_and_split():
    a = uuid4()
    assert admission_ok({a: SeatUse(2000, 1990, 20)}, 0) is False
    assert admission_ok({a: SeatUse(2000, 1990, 20)}, 10) is True
    assert split_debit(2000, 1995, 10) == (5, 5)
    assert split_debit(2000, 2100, 3) == (0, 3)


def test_pending_change():
    assert pending_change("pro", NOW) == {"plan_key": "pro", "at": (NOW + 30 * D).isoformat()}
