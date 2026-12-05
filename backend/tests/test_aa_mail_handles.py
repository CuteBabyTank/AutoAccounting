from app.services.accounting.mail.handles import address, trim_aliases, candidate_handles, handle_problem, slugify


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
