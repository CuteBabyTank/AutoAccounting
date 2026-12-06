"""The schedule runner: catch-up planning, review mode, idempotence and ended schedules (no DB)."""

import asyncio
import uuid
from contextlib import asynccontextmanager
from datetime import date
from types import SimpleNamespace

from sqlalchemy.exc import IntegrityError

from app.services.accounting.billing import tick
from app.services.accounting.compute.billing_schedule import Rule
from app.services.accounting.compute.notifications import build

FIRM = uuid.uuid4()
TODAY = date(2027, 3, 10)


def test_catch_up_holds_old_occurrences():
    rule = Rule("monthly", date(2027, 1, 5), "never", None, None)
    got = tick.plan_runs(rule, 0, TODAY, True)
    assert got == [(0, date(2027, 1, 5), False), (1, date(2027, 2, 5), False), (2, date(2027, 3, 5), True)]


def test_review_mode_never_sends():
    rule = Rule("monthly", date(2027, 1, 5), "never", None, None)
    assert [send for _, _, send in tick.plan_runs(rule, 0, TODAY, False)] == [False, False, False]


class _Result:
    def __init__(self, rows):
        self.rows = rows

    def scalars(self):
        return self

    def first(self):
        return self.rows[0] if self.rows else None

    def scalar_one_or_none(self):
        return self.rows[0] if self.rows else None


class FakeDb:
    """Serves each due schedule once (as the real query would after the loop excludes seen ones)."""

    def __init__(self, schedules, company, events=None):
        self.queue, self.company, self.events = list(schedules), company, events if events is not None else []
        self.updates = []

    async def get(self, model, key):
        return SimpleNamespace(id=key)

    async def execute(self, q):
        text = str(q)
        if text.startswith("UPDATE"):
            self.updates.append(q.compile().params)
            return _Result([])
        if "aa_billing_schedules" in text:
            return _Result([self.queue.pop(0)] if self.queue else [])
        return _Result([self.company])

    @asynccontextmanager
    async def begin_nested(self):
        yield

    async def commit(self):
        self.events.append("commit")

    async def rollback(self):
        self.events.append("rollback")


def _schedule(**kw):
    base = dict(id=uuid.uuid4(), enterprise_id=FIRM, company_id=uuid.uuid4(), lines=[{"description": "x", "amount": "1"}],
                add_vat=False, frequency="monthly", anchor_date=TODAY, end_kind="never", end_date=None, end_count=None,
                due_days=15, auto_send=True, active=True, next_run_on=TODAY, created_count=0, occurrence_offset=0,
                last_error="")
    base.update(kw)
    return SimpleNamespace(**base)


COMPANY = SimpleNamespace(id=uuid.uuid4(), archived_at=None, email="client@example.com")


def _patch(monkeypatch, made, events=None, features_on=None):
    stmts = {}

    async def create(db, **kw):
        key = (kw["schedule_id"], kw["issue_date"])
        if key in made:
            raise IntegrityError("insert", {}, Exception('violates unique constraint "uq_aa_billing_statement_schedule_date"'))
        made.add(key)
        st = SimpleNamespace(id=uuid.uuid4(), status="draft", send_error="", due_date=kw["due_date"], sending_at=None)
        stmts[st.id] = st
        return st

    async def lock(db, ent, statement_id):
        return stmts.get(statement_id)

    async def begin_send(db, stmt, *, user, again=False):
        stmt.sending_at = "now"
        return SimpleNamespace(stmt=stmt)

    async def deliver(out):
        if events is not None:
            events.append("send")
        return None

    def finish_send(db, stmt, out, error, *, user):
        stmt.sending_at = None
        if error is None:
            stmt.status = "sent"
        else:
            stmt.send_error = f"The email didn't go out ({error})."

    async def firm_effective_for(db, user):
        return features_on if features_on is not None else {"billing": True, "mail": True}

    async def ensure_handle(db, ent):
        return "firm"

    monkeypatch.setattr(tick.statements, "today", lambda: TODAY)
    monkeypatch.setattr(tick.statements, "create", create)
    monkeypatch.setattr(tick.statements, "begin_send", begin_send)
    monkeypatch.setattr(tick.statements, "finish_send", finish_send)
    monkeypatch.setattr(tick.outbox, "deliver", deliver)
    monkeypatch.setattr(tick, "_lock_statement", lock)
    monkeypatch.setattr(tick.features, "firm_effective_for", firm_effective_for)
    monkeypatch.setattr(tick.handles, "ensure_handle", ensure_handle)


def test_tick_is_idempotent_per_occurrence(monkeypatch):
    made: set = set()
    _patch(monkeypatch, made)
    s = _schedule()
    first = asyncio.run(tick.run_firm(FakeDb([s], COMPANY), FIRM))
    assert first["created"] == 1 and first["sent"] == 1
    assert s.created_count == 1 and s.next_run_on == date(2027, 4, 10)
    # a competing run that read the schedule before it advanced makes the same occurrence again
    s.created_count, s.next_run_on = 0, TODAY
    second = asyncio.run(tick.run_firm(FakeDb([s], COMPANY), FIRM))
    assert second["created"] == 0
    assert s.created_count == 1 and len(made) == 1


def test_number_collision_is_not_swallowed(monkeypatch):
    _patch(monkeypatch, set())

    async def create(db, **kw):
        raise IntegrityError("insert", {}, Exception('violates unique constraint "uq_aa_billing_statement_number"'))

    monkeypatch.setattr(tick.statements, "create", create)
    s = _schedule()
    db = FakeDb([s], COMPANY)
    got = asyncio.run(tick.run_firm(db, FIRM))
    assert got["created"] == 0 and s.next_run_on == TODAY   # not swallowed: recorded as an error, not advanced
    assert db.updates and "Couldn't" in str(db.updates[0])


def test_ended_schedule_clears_next_run(monkeypatch):
    _patch(monkeypatch, set())
    s = _schedule(end_kind="count", end_count=1, active=True)
    asyncio.run(tick.run_firm(FakeDb([s], COMPANY), FIRM))
    assert s.created_count == 1 and s.next_run_on is None and s.active is True


def test_blocked_schedule_makes_nothing(monkeypatch):
    made: set = set()
    _patch(monkeypatch, made)
    s = _schedule()
    got = asyncio.run(tick.run_firm(FakeDb([s], SimpleNamespace(id=uuid.uuid4(), archived_at=None, email="")), FIRM))
    assert got["created"] == 0 and not made
    assert s.last_error == "No client email" and s.next_run_on == TODAY and s.created_count == 0


def test_catch_up_leaves_old_drafts_and_failed_send_is_counted(monkeypatch):
    _patch(monkeypatch, set())

    async def failing(db, stmt, *, user, again=False):
        raise ValueError("Add a valid email address for this client first.")

    monkeypatch.setattr(tick.statements, "begin_send", failing)
    s = _schedule(anchor_date=date(2027, 1, 5), next_run_on=date(2027, 1, 5))
    got = asyncio.run(tick.run_firm(FakeDb([s], COMPANY), FIRM))
    assert got == {"created": 3, "sent": 0, "held": 2, "failed": 1}
    assert s.created_count == 3 and s.next_run_on == date(2027, 4, 5)


def test_send_happens_after_commit(monkeypatch):
    events: list = []
    _patch(monkeypatch, set(), events)
    asyncio.run(tick.run_firm(FakeDb([_schedule()], COMPANY, events), FIRM))
    assert events.index("send") > events.index("commit")


def test_provider_refusal_writes_send_error(monkeypatch):
    _patch(monkeypatch, set())
    made = {}

    async def refused(out):
        made["stmt"] = out.stmt
        return "Throttling"

    monkeypatch.setattr(tick.outbox, "deliver", refused)
    got = asyncio.run(tick.run_firm(FakeDb([_schedule()], COMPANY), FIRM))
    assert got["failed"] == 1 and "Throttling" in made["stmt"].send_error and made["stmt"].status == "draft"


def test_failure_after_the_provider_call_leaves_it_sending_without_an_error(monkeypatch):
    """The provider answered but recording it failed: the statement stays "sending" (shown as "may have been
    sent" later), no send_error claims it didn't go out, and the next run doesn't send it again."""
    _patch(monkeypatch, set())
    sent = []

    async def deliver(out):
        sent.append(out.stmt)
        return None

    def finish_send(db, stmt, out, error, *, user):
        raise RuntimeError("connection lost")

    monkeypatch.setattr(tick.outbox, "deliver", deliver)
    monkeypatch.setattr(tick.statements, "finish_send", finish_send)
    db = FakeDb([_schedule()], COMPANY)
    got = asyncio.run(tick.run_firm(db, FIRM))
    stmt = sent[0]
    assert got["failed"] == 1 and stmt.sending_at is not None and stmt.send_error == "" and not db.updates
    assert asyncio.run(tick._send(db, FIRM, stmt.id)) is False and len(sent) == 1


def test_bad_schedule_does_not_stop_the_next(monkeypatch):
    made: set = set()
    _patch(monkeypatch, made)
    real = tick.statements.create

    async def create(db, **kw):
        if kw["schedule_id"] == bad.id:
            raise ValueError("Keep each description under 201 characters.")
        return await real(db, **kw)

    monkeypatch.setattr(tick.statements, "create", create)
    bad, good = _schedule(), _schedule()
    db = FakeDb([bad, good], COMPANY)
    got = asyncio.run(tick.run_firm(db, FIRM))
    assert got["created"] == 1 and good.created_count == 1 and bad.next_run_on == TODAY
    assert db.updates and "Keep each description" in str(db.updates[0])


def test_billing_off_firm_is_skipped_and_mail_off_leaves_drafts(monkeypatch):
    made: set = set()
    _patch(monkeypatch, made, features_on={"billing": False, "mail": True})
    assert asyncio.run(tick.run_firm(FakeDb([_schedule()], COMPANY), FIRM))["created"] == 0 and not made
    _patch(monkeypatch, made, features_on={"billing": True, "mail": False})
    got = asyncio.run(tick.run_firm(FakeDb([_schedule()], COMPANY), FIRM))
    assert got["created"] == 1 and got["sent"] == 0 and got["held"] == 1


def test_lazy_runs_once_per_window(monkeypatch):
    calls = []

    async def run_firm(db, ent, *, limit=None):
        calls.append(ent)
        return {"created": 0, "sent": 0, "held": 0, "failed": 0}

    monkeypatch.setattr(tick, "run_firm", run_firm)
    ent = uuid.uuid4()
    asyncio.run(tick.lazy(None, ent))
    asyncio.run(tick.lazy(None, ent))
    assert calls == [ent]


def test_billing_notifications():
    args = dict(user_id="me", cards=[], summaries={}, cwt={}, tasks=[], today=TODAY, days=7)
    got = build(**args, billing={"ready": 3, "failed": 1})
    assert [(n.kind, n.key, n.title) for n in got] == [
        ("billing_failed", "billing:failed:1", "1 billing statement didn't send"),
        ("billing_ready", "billing:ready:3", "3 billing statements ready to send")]
    assert build(**args, billing=None) == [] and build(**args, billing={"ready": 0, "failed": 0}) == []
    proof = build(**args, billing={"ready": 0, "failed": 0, "proof": 1})
    assert [(n.kind, n.key, n.title) for n in proof] == [("billing_proof", "billing:proof:1", "1 payment proof to check")]


def test_internal_tick_needs_the_secret(monkeypatch):
    import pytest
    from fastapi import HTTPException
    from app.config import settings
    from app.routers import inbound

    req = lambda auth: SimpleNamespace(headers={"authorization": auth})  # noqa: E731
    monkeypatch.setattr(settings, "inbound_secret", "")
    with pytest.raises(HTTPException) as e:
        asyncio.run(inbound.billing_tick(req("Inbound x")))
    assert e.value.status_code == 503
    monkeypatch.setattr(settings, "inbound_secret", "s3cret")
    with pytest.raises(HTTPException) as e:
        asyncio.run(inbound.billing_tick(req("Inbound wrong")))
    assert e.value.status_code == 401

    async def run_all():
        return {"created": 2, "sent": 1, "held": 1, "failed": 0}

    monkeypatch.setattr(tick, "run_all", run_all)
    assert asyncio.run(inbound.billing_tick(req("Inbound s3cret")))["created"] == 2
