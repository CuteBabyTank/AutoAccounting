import asyncio
import uuid

from app.services.accounting.mail.handles import claim_action, firm_for_handle, address, trim_aliases, candidate_handles, handle_problem, slugify


def test_slugify():
    assert slugify("Mabuhay CPAs & Co.") == "mabuhay-cpas-co"
    assert slugify("Peñafrancia Accounting") == "penafrancia-accounting"
    assert slugify("A") == ""
    assert len(slugify("x" * 80)) == 40


def test_handle_problem():
    assert handle_problem("mabuhay-cpas") is None
    assert handle_problem("billing") == "That address is reserved."
    for bad in ("ab", "-abc", "abc-", "a--b", "ABC", "a_b", "x" * 41):
        assert handle_problem(bad) == "Use 3 to 40 letters, numbers or dashes."


def test_candidates_and_address():
    assert list(candidate_handles("acme"))[:3] == ["acme", "acme-2", "acme-3"]
    assert all(len(c) <= 40 for c in candidate_handles("x" * 40))
    assert address("acme", "k7q2abcd23") == "acme+k7q2abcd23@autoaccounting.ph"
    assert address("acme") == "acme@autoaccounting.ph"


def test_trim_aliases_keeps_newest_five():
    assert trim_aliases(["a1", "a2", "a3"]) == ["a1", "a2", "a3"]
    assert trim_aliases([f"h{i}" for i in range(8)]) == ["h3", "h4", "h5", "h6", "h7"]


def test_claim_action_outcomes():
    me, other = uuid.uuid4(), uuid.uuid4()
    assert claim_action(None, me) == "insert"
    assert claim_action(me, me) == "reactivate"
    assert claim_action(other, me) == "taken"


def test_firm_for_handle_lowercases_and_strips():
    seen = {}

    class Result:
        def scalar_one_or_none(self):
            return None

    class FakeDb:
        async def execute(self, stmt):
            seen["value"] = stmt.compile().params
            return Result()

    assert asyncio.run(firm_for_handle(FakeDb(), "  Acme  ")) is None
    assert list(seen["value"].values()) == ["acme"]
