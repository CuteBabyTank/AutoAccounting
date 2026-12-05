"""Notifications derived from the board, health counts and tasks (pure)."""

from datetime import date

from app.services.accounting.compute.notifications import build

TODAY = date(2026, 10, 17)


def card(key, due, status="docs_in", assignee=None):
    return {"key": key, "status": status, "due_date": due, "assignee_id": assignee, "form_label": "2550-Q",
            "period_label": "Q3 2026", "company_name": "Bayanihan", "company_id": "c1"}


def run(**kw):
    args = dict(user_id="me", cards=[], summaries={}, cwt={}, tasks=[], today=TODAY, days=7)
    args.update(kw)
    return build(**args)


def test_deadlines_within_days_for_me_or_unassigned():
    cards = [card("a", date(2026, 10, 20)), card("b", date(2026, 10, 26)), card("c", date(2026, 10, 20), "filed"),
             card("d", date(2026, 10, 15)), card("e", date(2026, 10, 20), assignee="someone"),
             card("f", date(2026, 10, 20), assignee="me")]
    got = run(cards=cards)
    assert [n.key for n in got] == ["deadline:d", "deadline:a", "deadline:f"]
    assert got[0].severity == "high" and "was due 15 Oct" in got[0].title
    assert got[1].title == "2550-Q Q3 2026 is due 20 Oct"


def test_review_key_changes_with_count():
    one = run(summaries={"c1": {"company_name": "B", "open_reviews": 3, "unreconciled_months": 0}})
    two = run(summaries={"c1": {"company_name": "B", "open_reviews": 5, "unreconciled_months": 2}})
    assert [n.key for n in one] == ["review:c1:3"]
    assert {n.key for n in two} == {"review:c1:5", "bank:c1:2"}
    assert one[0].title == "3 documents to review"


def test_2307_only_when_overdue():
    s = {"c1": {"company_name": "B", "open_reviews": 0, "unreconciled_months": 0}}
    assert run(summaries=s, cwt={"c1": (4, 0)}) == []
    got = run(summaries=s, cwt={"c1": (4, 1)})
    assert got[0].key == "cwt:c1:1" and got[0].title == "1 2307 still missing"


def test_tasks_for_the_assignee():
    tasks = [{"id": "t1", "title": "Ask for bank statement", "assignee_id": "me", "due_date": date(2026, 10, 18),
              "status": "open", "company_id": "c1", "company_name": "B"},
             {"id": "t2", "title": "Other", "assignee_id": "you", "due_date": None, "status": "open"},
             {"id": "t3", "title": "Done", "assignee_id": "me", "due_date": None, "status": "done"}]
    keys = {n.key for n in run(tasks=tasks)}
    assert keys == {"task:t1:due:2026-10-18", "task:t1:assigned"}


def test_recurring_entries_due_notify_everyone_with_count_and_date_in_the_key():
    due = [{"company_id": "c1", "company_name": "Bayanihan", "count": 3, "oldest": date(2026, 8, 31)},
           {"company_id": "c2", "company_name": "Mabuhay", "count": 0, "oldest": None}]
    [n] = run(recurring=due)
    assert n.kind == "recurring" and n.key == "recurring:c1:3:2026-08-31"
    assert n.title == "3 recurring entries due to post" and n.detail == "Bayanihan" and n.company_id == "c1"
    assert n.due_date == date(2026, 8, 31) and n.severity == "normal"
    # posting one changes the key, so a dismissed notice comes back with the new situation
    [m] = run(recurring=[{**due[0], "count": 2, "oldest": date(2026, 9, 30)}])
    assert m.key != n.key and m.title == "2 recurring entries due to post"
    assert run(recurring=[{**due[0], "count": 1}])[0].title == "1 recurring entry due to post"


def test_recurring_notification_carries_the_books_year_it_opens():
    [n] = run(recurring=[{"company_id": "c1", "company_name": "Bayanihan", "count": 1, "oldest": date(2026, 8, 31),
                          "fiscal_year": 2027}])
    assert n.fiscal_year == 2027
    [d] = run(tasks=[{"id": "t1", "title": "Chase", "assignee_id": "me", "due_date": None, "status": "open"}])
    assert d.fiscal_year is None


def test_mail_reply_notification_key_changes_with_new_message():
    row = {"thread_id": "t1", "company_id": "c1", "company_name": "Bayanihan", "subject": "2307s", "last_message_id": "m1"}
    a = run(mail=[row])
    b = run(mail=[{**row, "last_message_id": "m2"}])
    assert [n.key for n in a] == ["mail:t1:m1"] and a[0].kind == "mail_reply"
    assert a[0].title == "Bayanihan replied" and a[0].detail == "2307s"
    assert a[0].key != b[0].key
    assert run(mail=None) == [] and run() == []


def test_mail_reply_without_company_is_unmatched():
    n = run(mail=[{"thread_id": "t1", "company_id": None, "company_name": "", "subject": "Hi", "last_message_id": "m1"}])
    assert n[0].title == "Unmatched email replied" and n[0].company_id is None


async def test_unread_mail_statement_and_area_gate(monkeypatch):
    import uuid
    from types import SimpleNamespace
    from sqlalchemy.dialects import postgresql
    from app.routers import accounting_work as work
    from app.services import features

    ent, uid = uuid.uuid4(), uuid.uuid4()
    seen = []

    class Db:
        async def execute(self, stmt):
            seen.append(stmt)
            return SimpleNamespace(all=lambda: [])

    async def off(db, user):
        return {"mail": False}

    async def on(db, user):
        return {"mail": True}

    monkeypatch.setattr(features, "effective_for", off)
    assert await work._unread_mail(Db(), SimpleNamespace(id=uid), ent) is None and not seen
    monkeypatch.setattr(features, "effective_for", on)
    assert await work._unread_mail(Db(), SimpleNamespace(id=uid), ent) == []
    compiled = seen[0].compile(dialect=postgresql.dialect())
    sql = str(compiled)
    assert "aa_mail_threads.enterprise_id =" in sql and "aa_mail_threads.status =" in sql
    assert "aa_mail_threads.last_direction =" in sql and "aa_mail_reads.user_id =" in sql
    assert "aa_mail_reads.last_read_at <" in sql and "LIMIT" in sql
    vals = list(compiled.params.values())
    assert ent in vals and uid in vals and "open" in vals and "in" in vals and 20 in vals
