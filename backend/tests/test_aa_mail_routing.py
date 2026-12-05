import uuid

from app.services.accounting.mail.parse import ParsedMail
from app.services.accounting.mail.routing import route, sender_ok, split_local

D = "autoaccounting.ph"
A, B = uuid.uuid4(), uuid.uuid4()
T_A, T_B, CO = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
MID = f"<{uuid.uuid4()}@{D}>"


def run(to, parsed=None, handles=None, codes=None, mids=None, companies=None):
    handles = {"firm-a": A, "old-a": A, "firm-b": B} if handles is None else handles
    codes, mids, companies = codes or {}, mids or {}, companies or {}
    return route(
        envelope_to=to, parsed=parsed or ParsedMail(from_addr="juan@gmail.com"),
        firm_by_handle=handles.get, thread_by_code=codes.get, thread_by_message_id=mids.get,
        companies_by_email=lambda f, a: companies.get((f, a), []))


def test_split_local():
    assert split_local("Firm-A+ABC@AutoAccounting.ph", D) == ("firm-a", "abc")
    assert split_local("firm-a@autoaccounting.ph", D) == ("firm-a", None)
    assert split_local("firm-a+@autoaccounting.ph", D) == ("firm-a", None)
    assert split_local("firm-a@other.com", D) is None


def test_code_and_handle_agree():
    r = run("firm-a+abc@autoaccounting.ph", codes={"abc": (T_A, A, CO)})
    assert (r.outcome, r.firm_id, r.thread_id, r.company_id) == ("thread", A, T_A, CO)


def test_code_from_other_firm_falls_through():
    r = run("firm-a+abc@autoaccounting.ph", codes={"abc": (T_B, B, None)})
    assert r.outcome == "unmatched" and r.firm_id == A and r.thread_id is None


def test_alias_handle_routes():
    r = run("old-a+abc@autoaccounting.ph", codes={"abc": (T_A, A, None)})
    assert r.outcome == "thread" and r.thread_id == T_A


def test_in_reply_to_same_firm_only():
    p = ParsedMail(from_addr="x@y.com", in_reply_to=MID)
    assert run("firm-a@autoaccounting.ph", p, mids={MID: (T_A, A, None)}).thread_id == T_A
    r = run("firm-a@autoaccounting.ph", p, mids={MID: (T_B, B, None)})
    assert r.outcome == "unmatched" and r.thread_id is None


def test_references_newest_first_and_foreign_ids_not_looked_up():
    old, new = f"<{uuid.uuid4()}@{D}>", f"<{uuid.uuid4()}@{D}>"
    looked = []
    mids = {old: (T_A, A, None), new: (T_B, A, None)}
    p = ParsedMail(from_addr="x@y.com", references=[old, "<abc@evil.com>", new])
    r = route(envelope_to="firm-a@autoaccounting.ph", parsed=p, firm_by_handle={"firm-a": A}.get,
              thread_by_code=lambda c: None,
              thread_by_message_id=lambda m: looked.append(m) or mids.get(m),
              companies_by_email=lambda f, a: [])
    assert r.thread_id == T_B and looked == [new]


def test_bare_handle_one_company():
    r = run("firm-a@autoaccounting.ph", ParsedMail(from_addr="Juan@Gmail.com"), companies={(A, "juan@gmail.com"): [CO]})
    assert (r.outcome, r.company_id, r.thread_id) == ("new_thread", CO, None)


def test_bare_handle_two_companies():
    r = run("firm-a@autoaccounting.ph", companies={(A, "juan@gmail.com"): [CO, uuid.uuid4()]})
    assert r.outcome == "unmatched" and r.firm_id == A


def test_unknown_or_reserved_handle_drops():
    assert run("nobody@autoaccounting.ph").outcome == "drop"
    assert run("admin@autoaccounting.ph", handles={"admin": A}).outcome == "drop"


def test_other_domain_drops():
    assert run("firm-a@example.com").outcome == "drop"


def test_sender_unknown_still_routes_but_not_ok():
    r = run("firm-a+abc@autoaccounting.ph", ParsedMail(from_addr="stranger@x.com"), codes={"abc": (T_A, A, CO)})
    assert r.outcome == "thread"
    assert not sender_ok(from_addr="stranger@x.com", dmarc="pass", company_email="juan@gmail.com", known_senders=set())


def test_sender_ok_variants():
    assert sender_ok(from_addr="Juan@Gmail.com", dmarc="pass", company_email="juan@gmail.com", known_senders=set())
    assert sender_ok(from_addr="ana@x.com", dmarc="pass", company_email="", known_senders={"ana@x.com"})
    assert not sender_ok(from_addr="", dmarc="pass", company_email="", known_senders=set())


def test_dmarc_fail_not_ok():
    assert not sender_ok(from_addr="juan@gmail.com", dmarc="fail", company_email="juan@gmail.com", known_senders=set())


def test_dmarc_none_or_missing_not_ok():
    for verdict in ("none", ""):
        assert not sender_ok(from_addr="juan@gmail.com", dmarc=verdict, company_email="juan@gmail.com", known_senders=set())
        assert not sender_ok(from_addr="ana@x.com", dmarc=verdict, company_email="", known_senders={"ana@x.com"})
