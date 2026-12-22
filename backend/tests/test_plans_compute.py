from datetime import datetime, timedelta, timezone
from uuid import uuid4

from app.services.plans.compute import (
    PlanView, SeatUse, SubView, admission_ok, cycle_window, lapse_reason, normalize_email,
    pending_change, pending_due, plan_state, seat_capacity, seat_limits, split_debit,
)

NOW = datetime(2027, 3, 5, 12, tzinfo=timezone.utc)
D = timedelta(days=1)
PRO = PlanView("pro", "personal", 2000, 600000)
COMPANY = PlanView("company", "seats", seat_levels={"pro": {"pages": 2000, "casper_tokens": 600000},
                                                    "max": {"pages": 10000, "casper_tokens": 3000000}}, min_seats=2)
CUSTOM = PlanView("custom", "custom")


def test_normalize_email():
    assert normalize_email("J.Doe+x@GoogleMail.com") == "jdoe@gmail.com"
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
    assert seat_capacity(cust, CUSTOM, NOW) == {"pro": 4}
    assert seat_capacity(SubView("pro", "active"), PRO, NOW) == {"pro": 1}
    assert seat_capacity(SubView("company", "active", seats={"pro": 2, "max": 1}), COMPANY, NOW) == {"pro": 2, "max": 1}


def test_admission_and_split():
    a = uuid4()
    assert admission_ok({a: SeatUse(2000, 1990, 20)}, 0) is False
    assert admission_ok({a: SeatUse(2000, 1990, 20)}, 10) is True
    assert split_debit(2000, 1995, 10) == (5, 5)
    assert split_debit(2000, 2100, 3) == (0, 3)


def test_pending_change():
    assert pending_change("pro", NOW) == {"plan_key": "pro", "at": (NOW + 30 * D).isoformat()}


CL = {"seats": 4, "pages": 5000, "casper_tokens": 900000}


def _moved_off_custom(at):
    return SubView("pro", "active", custom_limits=CL, pending_change={"plan_key": "pro", "at": at})


def test_pending_change_keeps_old_custom_limits_until_due():
    before = _moved_off_custom((NOW + D).isoformat())
    assert seat_limits(before, PRO, "pro", NOW) == (5000, 900000)
    assert seat_capacity(before, PRO, NOW) == {"pro": 4}
    assert pending_due(before, NOW) is False
    after = _moved_off_custom((NOW - D).isoformat())
    assert seat_limits(after, PRO, "pro", NOW) == (2000, 600000)
    assert seat_capacity(after, PRO, NOW) == {"pro": 1}
    assert pending_due(after, NOW) is True
    assert pending_due(SubView("pro", "active"), NOW) is False
    assert seat_limits(_moved_off_custom(NOW), PRO, "pro", NOW) == (2000, 600000)  # at == now: due
    assert seat_limits(_moved_off_custom(NOW + D), PRO, "pro", NOW) == (5000, 900000)  # datetime at
    no_pending = SubView("pro", "active", custom_limits=CL)
    assert seat_limits(no_pending, PRO, "pro", NOW) == (2000, 600000)


def test_stale_polar_period_steps_monthly():
    s = datetime(2027, 1, 10, tzinfo=timezone.utc)
    sub = SubView("pro", "active", interval="month", current_period_start=s, current_period_end=datetime(2027, 2, 10, tzinfo=timezone.utc))
    assert cycle_window(sub, NOW) == (datetime(2027, 2, 10, tzinfo=timezone.utc), datetime(2027, 3, 10, tzinfo=timezone.utc))


def test_yearly_without_anchor_uses_period_start():
    sub = SubView("pro", "active", interval="year", current_period_start=datetime(2027, 1, 31, tzinfo=timezone.utc),
                  current_period_end=datetime(2028, 1, 31, tzinfo=timezone.utc))
    assert cycle_window(sub, NOW) == (datetime(2027, 2, 28, tzinfo=timezone.utc), datetime(2027, 3, 31, tzinfo=timezone.utc))


def test_malformed_ends_at_fails_closed():
    sub = SubView("custom", "custom", custom_limits={"ends_at": "not a date"})
    assert (plan_state(sub, NOW), lapse_reason(sub, NOW)) == ("lapsed", "ended")


def test_naive_inputs_now_before_anchor_and_december():
    naive_now = datetime(2027, 3, 5, 12)
    sub = SubView("pro", "active", interval="year", cycle_anchor=datetime(2027, 1, 31))
    assert cycle_window(sub, naive_now) == (datetime(2027, 2, 28, tzinfo=timezone.utc), datetime(2027, 3, 31, tzinfo=timezone.utc))
    early = SubView("pro", "active", interval="year", cycle_anchor=NOW + 10 * D)
    assert cycle_window(early, NOW)[0] == NOW + 10 * D
    dec = datetime(2027, 12, 15, tzinfo=timezone.utc)
    assert cycle_window(SubView("pro", "active"), dec) == (datetime(2027, 12, 1, tzinfo=timezone.utc), datetime(2028, 1, 1, tzinfo=timezone.utc))
    yr = SubView("pro", "active", interval="year", cycle_anchor=datetime(2027, 1, 20, tzinfo=timezone.utc))
    assert cycle_window(yr, dec) == (datetime(2027, 12, 20, tzinfo=timezone.utc) - timedelta(days=30), datetime(2027, 12, 20, tzinfo=timezone.utc))


def test_exact_boundaries_are_lapsed():
    assert plan_state(SubView("trial", "trial", trial_ends_at=NOW), NOW) == "lapsed"
    assert lapse_reason(SubView("pro", "canceled", current_period_end=NOW), NOW) == "ended"
    assert lapse_reason(SubView("custom", "custom", custom_limits={"ends_at": NOW.isoformat()}), NOW) == "ended"
    assert lapse_reason(SubView("trial", "lapsed"), NOW) == "trial_over"


def test_googlemail_and_gmail_are_one_address():
    assert normalize_email("j.doe+x@googlemail.com") == normalize_email("jdoe@gmail.com") == "jdoe@gmail.com"


def test_moved_off_custom_lapses_when_the_notice_ends():
    def moved(at):
        return SubView("pro", "custom", custom_limits=CL, pending_change={"plan_key": "pro", "at": at.isoformat()})
    before, after = moved(NOW + D), moved(NOW - D)
    assert (plan_state(before, NOW), lapse_reason(before, NOW)) == ("custom", None)
    assert seat_limits(before, PRO, "pro", NOW) == (5000, 900000)
    assert (plan_state(after, NOW), lapse_reason(after, NOW)) == ("lapsed", "ended")
    assert lapse_reason(moved(NOW), NOW) == "ended"  # at == now is due
    paid = SubView("pro", "active", custom_limits=CL, pending_change={"plan_key": "pro", "at": (NOW - D).isoformat()})
    assert plan_state(paid, NOW) == "active"  # a Polar payment before or after `at` is unaffected
    assert plan_state(SubView("custom", "custom", custom_limits=CL, pending_change={"at": (NOW - D).isoformat()}), NOW) == "custom"


def test_malformed_pending_at_fails_closed():
    """An unreadable notice date counts as due: the old Custom limits stop and a moved-off firm lapses."""
    moved = SubView("pro", "custom", custom_limits=CL, pending_change={"plan_key": "pro", "at": "not a date"})
    assert pending_due(moved, NOW) is True
    assert plan_state(moved, NOW) == "lapsed"
    paid = SubView("pro", "active", custom_limits=CL, pending_change={"plan_key": "pro", "at": "garbage"})
    assert seat_limits(paid, PRO, "pro", NOW) == (2000, 600000)


def test_a_notice_without_a_date_fails_closed():
    for at in ("", 0, None):
        moved = SubView("pro", "custom", custom_limits=CL, pending_change={"plan_key": "pro", "at": at})
        assert pending_due(moved, NOW) is True and plan_state(moved, NOW) == "lapsed"
    assert pending_due(SubView("pro", "custom", custom_limits=CL, pending_change=None), NOW) is False


def test_extending_a_trial_keeps_its_cycle_start():
    began = NOW - 29 * D
    trial = SubView("trial", "trial", trial_ends_at=began + 30 * D, cycle_anchor=began)
    extended = SubView("trial", "trial", trial_ends_at=began + 31 * D, cycle_anchor=began)
    assert cycle_window(trial, NOW)[0] == cycle_window(extended, NOW)[0] == began
    assert cycle_window(extended, NOW)[1] == began + 31 * D


def test_company_below_its_minimum_gets_no_seats():
    company = PlanView("company", "seats", seat_levels={"pro": {"pages": 2000, "casper_tokens": 600000}}, min_seats=2)
    one = SubView("company", "active", seats={"pro": 1})
    assert seat_capacity(one, company, NOW) == {}
    assert seat_capacity(SubView("company", "active", seats={"pro": 1, "max": 1}), company, NOW) == {"pro": 1, "max": 1}
