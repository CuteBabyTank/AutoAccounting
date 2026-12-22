"""Pages limited per seat by plan: admission, the cheap refusal and the per-seat charge (fake session, no DB)."""

import logging
import uuid
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from app.models.accounting import (
    AAExtractRun, AAPagePool, AAPagePoolEntry, AAPageUsage, AASubscription, AAUpload,
)
from app.models.membership import Membership
from app.models.plans import Plan
from app.models.user import User, UserRole
from app.services.plans import allowance

NOW = datetime(2027, 1, 20, 3, 0, tzinfo=timezone.utc)
ANCHOR = datetime(2026, 12, 4, 0, 0, tzinfo=timezone.utc)
LIMIT_COPY = "You've used this month's pages. They refill on Feb 4, or buy a page pack."


def sub_row(**kw):
    base = dict(plan_key="custom", status="custom", trial_ends_at=None, cycle_anchor=ANCHOR,
                current_period_start=None, current_period_end=None, cancel_at_period_end=False, seats={},
                interval=None, custom_limits={"seats": 2, "pages": 2000, "casper_tokens": 600000},
                pending_change=None, created_at=ANCHOR)
    return SimpleNamespace(**(base | kw))


PLANS = {
    "custom": SimpleNamespace(key="custom", kind="custom", pages=0, casper_tokens=0, seat_levels=None,
                              min_seats=1, max_seats=None),
    "company": SimpleNamespace(key="company", kind="seats", pages=0, casper_tokens=0, min_seats=2, max_seats=None,
                               seat_levels={"pro": {"pages": 2000, "casper_tokens": 600000},
                                            "max": {"pages": 10000, "casper_tokens": 3000000}}),
    "pro": SimpleNamespace(key="pro", kind="personal", pages=2000, casper_tokens=600000, seat_levels=None,
                           min_seats=1, max_seats=1),
    "trial": SimpleNamespace(key="trial", kind="personal", pages=1000, casper_tokens=600000, seat_levels=None,
                             min_seats=1, max_seats=1),
}


class Result:
    def __init__(self, rows):
        self.rows = rows

    def all(self):
        return list(self.rows)

    def scalar_one_or_none(self):
        return self.rows[0] if self.rows else None


class FakeDB:
    """Answers the allowance's queries from plain dicts; records the order of locks and writes."""

    def __init__(self, owner, sub=None, members=(), used=None, uploads=(), extracts=(), pool=None):
        self.owner = owner
        self.sub = sub
        self.members = {owner.id: "pro", **{m: "pro" for m in members}}
        self.used = dict(used or {})  # {(user_id, cycle_start): pages}
        self.uploads = list(uploads)  # (uploaded_by, source, pages)
        self.extracts = list(extracts)  # (created_by, pages)
        self.pool = None if pool is None else SimpleNamespace(enterprise_id=owner.id, pages=pool)
        self.usage_rows: dict = {}
        self.added = []
        self.events = []

    async def refresh(self, row, **kwargs):
        assert kwargs == {"with_for_update": True}
        self.events.append(("lock", "owner"))

    async def flush(self):
        self.events.append(("flush",))

    def add(self, row):
        self.added.append(row)
        if isinstance(row, AAPageUsage):
            self.usage_rows[(row.user_id, row.cycle_start)] = row

    async def execute(self, stmt):
        col = stmt.column_descriptions[0]
        entity, name = col["entity"], col["name"]
        params = stmt.compile().params
        locked = stmt._for_update_arg is not None
        if entity is AASubscription:
            return Result([self.sub] if self.sub else [])
        if entity is Plan:
            return Result([PLANS[self.sub.plan_key]])
        if entity is Membership:
            return Result(list(self.members.items()))
        if entity is AAUpload:
            return Result(self.uploads)
        if entity is AAExtractRun:
            return Result(self.extracts)
        if entity is AAPageUsage and name == "user_id":
            start = next(v for k, v in params.items() if k.startswith("cycle_start"))
            rows = {u: p for (u, s), p in self.used.items() if s == start}
            rows |= {u: r.pages - (r.pool_pages or 0) for (u, s), r in self.usage_rows.items() if s == start}
            return Result(list(rows.items()))
        if entity is AAPageUsage:
            self.events.append(("lock" if locked else "read", "usage"))
            user = next(v for k, v in params.items() if k.startswith("user_id"))
            start = next(v for k, v in params.items() if k.startswith("cycle_start"))
            row = self.usage_rows.get((user, start))
            if row is None and (user, start) in self.used:
                row = self.usage_rows[(user, start)] = AAPageUsage(
                    enterprise_id=self.owner.id, user_id=user, cycle_start=start, pages=self.used[(user, start)],
                    pool_pages=0)
            return Result([row] if row else [])
        if entity is AAPagePool and name == "pages":
            return Result([self.pool.pages] if self.pool else [])
        if entity is AAPagePool:
            self.events.append(("lock" if locked else "read", "pool"))
            return Result([self.pool] if self.pool else [])
        raise AssertionError(f"unexpected query {entity} {name}")


@pytest.fixture(autouse=True)
def _now(monkeypatch):
    class Frozen(datetime):
        current = NOW

        @classmethod
        def now(cls, tz=None):
            return cls.current

    monkeypatch.setattr(allowance, "datetime", Frozen)
    return Frozen


def firm(role=UserRole.ENTERPRISE, **kw) -> User:
    return User(id=uuid.uuid4(), role=role, email="owner@firm.ph", **kw)


CYCLE = datetime(2027, 1, 4, 0, 0, tzinfo=timezone.utc)


async def test_member_over_limit_needs_the_pool():
    owner, a = firm(), uuid.uuid4()
    db = FakeDB(owner, sub_row(), members=[a], used={(a, CYCLE): 1990}, uploads=[(a, "drop", 20)])
    with pytest.raises(ValueError) as error:
        await allowance.assert_admission(db, owner)
    assert str(error.value) == LIMIT_COPY and error.value.reason == "pages_used"
    db.pool = SimpleNamespace(pages=10)
    await allowance.assert_admission(db, owner)  # the 10 pages over A's limit fit in the pool


async def test_email_pages_count_against_the_owner_seat():
    owner, a = firm(), uuid.uuid4()
    db = FakeDB(owner, sub_row(), members=[a], used={(owner.id, CYCLE): 1995}, uploads=[(a, "email", 10)])
    with pytest.raises(ValueError, match="used this month's pages"):
        await allowance.assert_admission(db, owner)
    db.uploads = [(a, "drop", 10)]  # the same pages dropped by A count against A, who has room
    await allowance.assert_admission(db, owner)


async def test_extract_pages_count_against_the_run_creator():
    owner, a = firm(), uuid.uuid4()
    db = FakeDB(owner, sub_row(), members=[a], used={(a, CYCLE): 1990}, extracts=[(a, 20)])
    with pytest.raises(ValueError, match="used this month's pages"):
        await allowance.assert_admission(db, owner)
    db.extracts = [(uuid.uuid4(), 20)]  # a creator who left the firm: the owner's seat, which has room
    await allowance.assert_admission(db, owner)
    db.extracts = [(None, 2001)]  # no person: the owner's seat
    with pytest.raises(ValueError, match="used this month's pages"):
        await allowance.assert_admission(db, owner)


async def test_upload_refusal_only_when_the_seat_is_full_and_the_pool_empty():
    owner, a = firm(), uuid.uuid4()
    db = FakeDB(owner, sub_row(), members=[a], used={(a, CYCLE): 1990}, uploads=[(a, "drop", 10)])
    assert await allowance.upload_refusal(db, owner, a) == LIMIT_COPY
    assert await allowance.upload_refusal(db, owner, owner.id) is None  # the owner's seat still has room
    assert await allowance.upload_refusal(db, owner, uuid.uuid4()) is None  # a non-member: the owner's seat
    db.pool = SimpleNamespace(pages=1)
    assert await allowance.upload_refusal(db, owner, a) is None
    assert ("lock", "owner") not in db.events and not db.added  # no lock, no writes


async def test_trial_over_is_refused_with_the_trial_copy():
    owner = firm()
    db = FakeDB(owner, sub_row(plan_key="trial", status="trial", custom_limits=None,
                               trial_ends_at=NOW - timedelta(days=1)))
    assert await allowance.upload_refusal(db, owner, owner.id) == allowance.TRIAL_OVER_COPY
    with pytest.raises(ValueError) as error:
        await allowance.assert_admission(db, owner)
    assert str(error.value) == allowance.TRIAL_OVER_COPY and error.value.reason == "plan_lapsed"


async def test_moved_off_custom_is_refused_with_the_plan_ended_copy_after_the_notice():
    owner = firm()
    db = FakeDB(owner, sub_row(plan_key="pro", status="custom",
                               pending_change={"plan_key": "pro", "at": (NOW - timedelta(days=1)).isoformat()}))
    assert await allowance.upload_refusal(db, owner, owner.id) == allowance.PLAN_ENDED_COPY
    with pytest.raises(ValueError) as error:
        await allowance.assert_admission(db, owner)
    assert str(error.value) == allowance.PLAN_ENDED_COPY and error.value.reason == "plan_lapsed"
    during = FakeDB(owner, sub_row(plan_key="pro", status="custom",
                                   pending_change={"plan_key": "pro", "at": (NOW + timedelta(days=1)).isoformat()}))
    assert await allowance.upload_refusal(during, owner, owner.id) is None


async def test_no_subscription_is_lapsed_and_logged(caplog):
    owner = firm()
    db = FakeDB(owner)
    with caplog.at_level(logging.WARNING, logger=allowance.__name__):
        assert await allowance.upload_refusal(db, owner, owner.id) == allowance.PLAN_ENDED_COPY
        with pytest.raises(ValueError, match="Your plan has ended"):
            await allowance.assert_admission(db, owner)
    assert f"plans.no_subscription firm={owner.id}" in caplog.text


async def test_admitted_then_lapsed_still_records_the_pages():
    owner = firm()
    ended = NOW - timedelta(hours=1)
    db = FakeDB(owner, sub_row(plan_key="trial", status="trial", custom_limits=None, trial_ends_at=ended,
                               cycle_anchor=ended - timedelta(days=30)))
    await allowance.charge_pages(db, owner, owner.id, 7)
    [row] = [r for r in db.added if isinstance(r, AAPageUsage)]
    assert row.user_id == owner.id and row.pages == 7 and row.cycle_start == ended - timedelta(days=30)


async def test_pages_after_the_reset_go_to_the_new_cycle(_now):
    owner = firm()
    db = FakeDB(owner, sub_row())
    _now.current = datetime(2027, 2, 3, 23, 0, tzinfo=timezone.utc)
    await allowance.charge_pages(db, owner, owner.id, 5)
    _now.current = datetime(2027, 2, 4, 1, 0, tzinfo=timezone.utc)
    await allowance.charge_pages(db, owner, owner.id, 3)
    rows = sorted((r for r in db.added if isinstance(r, AAPageUsage)), key=lambda r: r.cycle_start)
    assert [(r.cycle_start, r.pages) for r in rows] == [(CYCLE, 5), (datetime(2027, 2, 4, tzinfo=timezone.utc), 3)]


async def test_charge_adds_to_the_seat_row_then_debits_the_pool():
    owner, a = firm(), uuid.uuid4()
    db = FakeDB(owner, sub_row(), members=[a], used={(a, CYCLE): 1990}, pool=8)
    await allowance.charge_pages(db, owner, a, 15)  # 10 fit the seat, 5 from the pool
    assert db.usage_rows[(a, CYCLE)].pages == 2005 and db.pool.pages == 3
    [entry] = [r for r in db.added if isinstance(r, AAPagePoolEntry)]
    assert entry.pages == -5 and entry.reason == "debit" and entry.enterprise_id == owner.id
    await allowance.charge_pages(db, owner, a, 10)  # admitted earlier: a short pool never refuses, clamps at 0
    assert db.pool.pages == 0 and db.usage_rows[(a, CYCLE)].pages == 2015
    assert [r.pages for r in db.added if isinstance(r, AAPagePoolEntry)] == [-5, -3]


async def test_charge_for_a_departed_person_or_email_goes_to_the_owner():
    owner = firm()
    db = FakeDB(owner, sub_row())
    await allowance.charge_pages(db, owner, uuid.uuid4(), 4)
    await allowance.charge_pages(db, owner, None, 2)
    assert db.usage_rows[(owner.id, CYCLE)].pages == 6


async def test_owner_row_is_locked_before_any_usage_row():
    owner, a = firm(), uuid.uuid4()
    db = FakeDB(owner, sub_row(), members=[a], used={(a, CYCLE): 1999}, pool=5)
    await allowance.charge_pages(db, owner, a, 3)
    locks = [e for e in db.events if e[0] == "lock"]
    assert locks == [("lock", "owner"), ("lock", "usage"), ("lock", "pool")]


async def test_admin_space_is_never_refused_or_charged():
    admin = firm(role=UserRole.ADMIN)
    db = FakeDB(admin)  # no subscription row at all
    assert await allowance.upload_refusal(db, admin, admin.id) is None
    await allowance.assert_admission(db, admin)
    await allowance.charge_pages(db, admin, admin.id, 50)
    assert not db.added


async def test_peso_budget_no_longer_gates():
    owner = firm(budget=0.0, special_page_rate=2.0, page_rate_tiers=None, usage_cap=None, global_usage_cap=None)
    db = FakeDB(owner, sub_row(), uploads=[(owner.id, "drop", 40)])
    assert await allowance.upload_refusal(db, owner, owner.id) is None
    await allowance.assert_admission(db, owner)
    await allowance.charge_pages(db, owner, owner.id, 40)
    assert owner.budget == 0.0


async def test_page_allowance_reports_the_persons_seat():
    owner, a = firm(), uuid.uuid4()
    db = FakeDB(owner, sub_row(), members=[a], used={(a, CYCLE): 120}, uploads=[(a, "drop", 3)], pool=40)
    got = await allowance.page_allowance(db, owner.id, a)
    assert (got.limit, got.used, got.pending, got.pool, got.state, got.reason) == (2000, 120, 3, 40, "custom", None)
    assert got.resets_at == datetime(2027, 2, 4, tzinfo=timezone.utc)


def test_limit_copy_date_is_manila():
    assert allowance.limit_copy(datetime(2027, 1, 3, 17, 0, tzinfo=timezone.utc)) == (
        "You've used this month's pages. They refill on Jan 4, or buy a page pack.")


# --- Sequences: the real functions in order, sharing one fake session -------------------------------------------


async def test_pool_overflow_already_paid_is_not_charged_again():
    owner, a, b = firm(), uuid.uuid4(), uuid.uuid4()
    db = FakeDB(owner, sub_row(custom_limits={"seats": 3, "pages": 2000}), members=[a, b],
                used={(a, CYCLE): 1990}, pool=8)
    await allowance.charge_pages(db, owner, a, 15)  # 10 on A's seat, 5 from the pool
    assert db.pool.pages == 3
    db.uploads = [(b, "drop", 1)]
    await allowance.assert_admission(db, owner)  # B has 2,000 free pages


async def test_seat_within_the_remaining_pool_is_admitted_beyond_it_refused():
    owner, a, b = firm(), uuid.uuid4(), uuid.uuid4()
    db = FakeDB(owner, sub_row(custom_limits={"seats": 3, "pages": 2000}), members=[a, b],
                used={(a, CYCLE): 1990}, pool=8)
    await allowance.charge_pages(db, owner, a, 15)  # pool 8 -> 3
    db.uploads = [(a, "drop", 3)]
    await allowance.assert_admission(db, owner)
    db.uploads = [(a, "drop", 4)]
    with pytest.raises(ValueError, match="used this month's pages"):
        await allowance.assert_admission(db, owner)


async def test_downgrade_below_used_still_admits_other_seats():
    owner, a, b = firm(), uuid.uuid4(), uuid.uuid4()
    db = FakeDB(owner, sub_row(custom_limits={"seats": 3, "pages": 2000}), members=[a, b], used={(a, CYCLE): 1990})
    db.sub = sub_row(custom_limits={"seats": 3, "pages": 1000})  # limit now below A's used pages
    db.uploads = [(b, "drop", 1)]
    await allowance.assert_admission(db, owner)
    db.uploads = [(a, "drop", 1)]
    with pytest.raises(ValueError, match="used this month's pages"):
        await allowance.assert_admission(db, owner)


async def test_extract_sample_overflow_does_not_poison_the_pool(monkeypatch):
    from unittest.mock import AsyncMock

    from app.routers import accounting_extract

    owner, a, b = firm(), uuid.uuid4(), uuid.uuid4()
    db = FakeDB(owner, sub_row(custom_limits={"seats": 3, "pages": 2000}), members=[a, b],
                used={(a, CYCLE): 1998}, pool=4)

    async def get(model, ident):
        assert model is User and ident == owner.id
        return owner

    db.get = get
    monkeypatch.setattr(accounting_extract, "is_firm_owner", AsyncMock(return_value=True))
    db.commit = db.rollback = AsyncMock()
    await accounting_extract._admit_sample(db, owner.id, a, 5)  # a 5-page sample: 2 on A's seat, 3 from the pool
    assert db.pool.pages == 1 and db.usage_rows[(a, CYCLE)].pages == 2003
    db.uploads = [(b, "drop", 2000)]
    await allowance.assert_admission(db, owner)
    db.extracts = [(a, 1)]
    await allowance.assert_admission(db, owner)  # the pool's last page
    db.extracts = [(a, 2)]
    with pytest.raises(ValueError):
        await allowance.assert_admission(db, owner)


# --- Seat capacity -------------------------------------------------------------------------------------------------


async def test_company_seats_go_to_the_owner_then_the_oldest_members():
    owner, a, b = firm(), uuid.uuid4(), uuid.uuid4()  # members in created_at order: a, then b
    db = FakeDB(owner, sub_row(plan_key="company", status="active", custom_limits=None, seats={"pro": 2},
                               current_period_start=CYCLE, current_period_end=datetime(2027, 2, 4, tzinfo=timezone.utc),
                               interval="month"), members=[a, b])
    assert (await allowance.page_allowance(db, owner.id, owner.id)).limit == 2000
    assert (await allowance.page_allowance(db, owner.id, a)).limit == 2000
    assert (await allowance.page_allowance(db, owner.id, b)).limit == 0
    db.uploads = [(b, "drop", 1)]
    with pytest.raises(ValueError):  # b's pages can only come from the pool
        await allowance.assert_admission(db, owner)
    db.pool = SimpleNamespace(pages=1)
    await allowance.assert_admission(db, owner)


async def test_company_seat_levels_are_counted_separately():
    owner, a, b = firm(), uuid.uuid4(), uuid.uuid4()
    db = FakeDB(owner, sub_row(plan_key="company", status="active", custom_limits=None, seats={"pro": 1, "max": 1},
                               current_period_start=CYCLE, current_period_end=datetime(2027, 2, 4, tzinfo=timezone.utc),
                               interval="month"), members=[a, b])
    db.members[a] = "max"
    limits = [(await allowance.page_allowance(db, owner.id, p)).limit for p in (owner.id, a, b)]
    assert limits == [2000, 10000, 0]


async def test_custom_seats_equal_to_members_all_get_the_limit():
    owner, a, b = firm(), uuid.uuid4(), uuid.uuid4()
    db = FakeDB(owner, sub_row(custom_limits={"seats": 3, "pages": 2000}), members=[a, b])
    db.members[b] = "max"  # levels don't matter on Custom
    assert [(await allowance.page_allowance(db, owner.id, p)).limit for p in (owner.id, a, b)] == [2000] * 3


async def test_personal_plan_stray_member_has_no_seat():
    owner, a = firm(), uuid.uuid4()
    db = FakeDB(owner, sub_row(plan_key="pro", status="active", custom_limits=None, interval="month",
                               current_period_start=CYCLE, current_period_end=datetime(2027, 2, 4, tzinfo=timezone.utc)),
                members=[a])
    assert (await allowance.page_allowance(db, owner.id, owner.id)).limit == 2000
    assert (await allowance.page_allowance(db, owner.id, a)).limit == 0
    await allowance.charge_pages(db, owner, a, 3)  # no seat: nothing on a's seat, the pool (none) is short
    assert db.usage_rows[(a, CYCLE)].pages == 3


async def test_trial_at_its_page_limit_has_the_trial_copy():
    owner = firm()
    db = FakeDB(owner, sub_row(plan_key="trial", status="trial", custom_limits=None,
                               trial_ends_at=NOW + timedelta(days=5)), uploads=[(owner.id, "drop", 1001)])
    with pytest.raises(ValueError) as error:
        await allowance.assert_admission(db, owner)
    assert str(error.value) == allowance.TRIAL_PAGES_COPY == (
        "You've used your trial's pages. Choose a plan to keep reading documents.")
    db.uploads = [(owner.id, "drop", 1000)]
    assert await allowance.upload_refusal(db, owner, owner.id) == allowance.TRIAL_PAGES_COPY


def company_row(seats):
    return sub_row(plan_key="company", status="active", custom_limits=None, seats=seats,
                   current_period_start=CYCLE, current_period_end=datetime(2027, 2, 4, tzinfo=timezone.utc),
                   interval="month")


async def test_swapping_a_used_up_member_for_a_new_one_does_not_refill_the_seat():
    owner, alice, bob = firm(), uuid.uuid4(), uuid.uuid4()
    db = FakeDB(owner, company_row({"pro": 2}), members=[alice],
                used={(owner.id, CYCLE): 2000, (alice, CYCLE): 2000})
    del db.members[alice]  # alice removed: her usage row stays in the cycle
    db.members[bob] = "pro"  # bob takes the freed seat
    assert (await allowance.page_allowance(db, owner.id, bob)).limit == 2000
    assert await allowance.upload_refusal(db, owner, bob) == LIMIT_COPY
    db.uploads = [(bob, "drop", 1)]
    with pytest.raises(ValueError) as error:
        await allowance.assert_admission(db, owner)
    assert error.value.reason == "pages_used"
    db.pool = SimpleNamespace(enterprise_id=owner.id, pages=5)  # a page pack still covers it
    await allowance.assert_admission(db, owner)
    await allowance.charge_pages(db, owner, bob, 1)
    assert db.pool.pages == 4 and db.usage_rows[(bob, CYCLE)].pool_pages == 1


async def test_moving_to_a_freed_max_level_does_not_refill_the_departed_pages():
    owner, maxi = firm(), uuid.uuid4()
    db = FakeDB(owner, company_row({"pro": 1, "max": 1}), members=[maxi],
                used={(maxi, CYCLE): 10000, (owner.id, CYCLE): 2000})
    db.members[maxi] = "max"
    del db.members[maxi]
    db.members[owner.id] = "max"  # the owner moves to the freed Max level
    assert (await allowance.page_allowance(db, owner.id, owner.id)).limit == 10000
    db.uploads = [(owner.id, "drop", 8000)]
    with pytest.raises(ValueError, match="used this month's pages"):
        await allowance.assert_admission(db, owner)


async def test_vacant_paid_seat_still_counts_in_the_budget():
    owner, alice, bob = firm(), uuid.uuid4(), uuid.uuid4()
    db = FakeDB(owner, company_row({"pro": 3}), members=[alice], used={(alice, CYCLE): 2000})
    del db.members[alice]
    db.members[bob] = "pro"
    db.uploads = [(bob, "drop", 2000), (owner.id, "drop", 2000)]  # 6,000 paid: 2,000 read + 4,000 pending
    await allowance.assert_admission(db, owner)


async def test_pool_paid_pages_do_not_use_up_the_seat_budget():
    owner, a = firm(), uuid.uuid4()
    db = FakeDB(owner, company_row({"pro": 2}), members=[a], used={(a, CYCLE): 2000}, pool=500)
    await allowance.charge_pages(db, owner, a, 300)  # all 300 from the pool
    assert db.pool.pages == 200 and db.usage_rows[(a, CYCLE)].pool_pages == 300
    db.uploads = [(owner.id, "drop", 2000)]
    await allowance.assert_admission(db, owner)  # the owner's own 2,000 are untouched by A's pack pages


async def test_charge_beyond_the_firm_budget_comes_from_the_pool():
    owner, alice, bob = firm(), uuid.uuid4(), uuid.uuid4()
    db = FakeDB(owner, company_row({"pro": 2}), members=[alice],
                used={(owner.id, CYCLE): 1500, (alice, CYCLE): 2000}, pool=1000)
    del db.members[alice]
    db.members[bob] = "pro"
    await allowance.charge_pages(db, owner, bob, 800)  # 500 left of the 4,000 paid, 300 from the pool
    row = db.usage_rows[(bob, CYCLE)]
    assert (row.pages, row.pool_pages, db.pool.pages) == (800, 300, 700)


async def test_overlapping_samples_are_admitted_one_at_a_time_and_refunded_on_failure():
    """Each sample is admitted and charged before its paid read, so a second one sees the first one's pages."""
    owner = firm()
    db = FakeDB(owner, sub_row(custom_limits={"seats": 1, "pages": 6}), pool=2)
    assert await allowance.admit_and_charge(db, owner, owner.id, 5) == 0
    with pytest.raises(allowance.PageRefused) as error:
        await allowance.admit_and_charge(db, owner, owner.id, 5)  # 1 seat page + 2 pool pages left
    assert error.value.reason == "pages_used"
    assert await allowance.admit_and_charge(db, owner, owner.id, 3) == 2  # 1 on the seat, 2 from the pool
    row = db.usage_rows[(owner.id, CYCLE)]
    assert (row.pages, row.pool_pages, db.pool.pages) == (8, 2, 0)
    await allowance.refund_pages(db, owner, owner.id, 3, 2)  # that read failed: all of it comes back
    assert (row.pages, row.pool_pages, db.pool.pages) == (5, 0, 2)
    assert db.added[-1].reason == "refund" and db.added[-1].pages == 2


async def test_sample_refused_while_lapsed():
    owner = firm()
    db = FakeDB(owner, sub_row(plan_key="trial", status="trial", custom_limits=None,
                               trial_ends_at=NOW - timedelta(days=1)))
    with pytest.raises(allowance.PageRefused) as error:
        await allowance.admit_and_charge(db, owner, owner.id, 1)
    assert error.value.reason == "plan_lapsed" and not db.added


async def test_released_held_email_files_count_against_the_person_who_added_them():
    owner, a = firm(), uuid.uuid4()
    db = FakeDB(owner, sub_row(), members=[a], used={(a, CYCLE): 2000}, uploads=[(a, "email_held", 1)])
    with pytest.raises(ValueError, match="used this month's pages"):
        await allowance.assert_admission(db, owner)  # A's seat is full, though the owner's has room
    db.uploads = [(a, "email", 1)]  # client mail filed by the receiver: the owner's seat
    await allowance.assert_admission(db, owner)
