from app.services.accounting import rls
from app.services.accounting.mail.handles import address, candidate_handles, handle_problem, slugify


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


def test_lookup_function_is_defined_at_startup():
    sql = [s for s in rls.rls_statements() if "aa_firm_by_mail_handle" in s]
    assert len(sql) == 1 and "SECURITY DEFINER" in sql[0] and "search_path" in sql[0]
