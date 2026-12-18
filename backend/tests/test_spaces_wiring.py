"""Nothing in the app reads a firm's people from users.enterprise_id, and every memberships / invites query is
filtered by firm or person (those platform tables have no RLS)."""

import io
import re
import tokenize
from pathlib import Path

APP = Path(__file__).resolve().parents[1] / "app"
SCANNED = [APP / "routers", APP / "services"]
ENTERPRISE_ALLOWED = {"services/memberships.py", "services/platform_disabled_backfill.py"}

_ENTERPRISE_ID = re.compile(r"\bUser\.enterprise_id\s*(==|\.in_\b)")
_START = re.compile(r"\b(select|update|delete)\(\s*(Membership|Invite)\b")


def _code(source: str) -> str:
    """The source with comments and string literals blanked (so docstrings and notes never match)."""
    out = []
    for tok in tokenize.generate_tokens(io.StringIO(source).readline):
        if tok.type == tokenize.COMMENT:
            tok = tok._replace(string="")
        elif tok.type == tokenize.STRING:  # keep the line count so reported line numbers stay right
            lines = tok.string.count("\n")
            tok = tok._replace(string='"""' + "\n" * lines + '"""' if lines else '""')
        elif tok.type == getattr(tokenize, "FSTRING_MIDDLE", -1):
            tok = tok._replace(string="\n" * tok.string.count("\n"))
        out.append(tok)
    return tokenize.untokenize(out)


def _balanced(text: str, i: int) -> int:
    """Index just past the parenthesis group opening at text[i] == '('."""
    depth = 0
    for j in range(i, len(text)):
        if text[j] == "(":
            depth += 1
        elif text[j] == ")":
            depth -= 1
            if depth == 0:
                return j + 1
    return len(text)


def _statement(code: str, start: int) -> tuple[str, str]:
    """(the select(...) head, the chained calls after it) for the call starting at ``start``."""
    open_paren = code.index("(", start)
    end = _balanced(code, open_paren)
    head, chain = code[start:end], []
    chained = re.compile(r"\s*\.\s*(\w+)\s*\(")
    while (m := chained.match(code, end)) is not None:
        call_end = _balanced(code, m.end() - 1)
        chain.append((m.group(1), code[m.end():call_end - 1]))
        end = call_end
    return head, chain


def _files():
    for root in SCANNED:
        for path in sorted(root.rglob("*.py")):
            yield path.relative_to(APP).as_posix(), _code(path.read_text())


def test_nothing_lists_firm_people_from_users_enterprise_id():
    bad = [f"{rel}:{code[:m.start()].count(chr(10)) + 1}" for rel, code in _files() if rel not in ENTERPRISE_ALLOWED
           for m in _ENTERPRISE_ID.finditer(code)]
    assert not bad, "read memberships instead: " + ", ".join(bad)


def test_every_membership_and_invite_query_filters_by_firm_or_person():
    bad, seen = [], 0
    for rel, code in _files():
        for m in _START.finditer(code):
            seen += 1
            model = m.group(2)
            _, chain = _statement(code, m.start())
            filters = " ".join(args for name, args in chain if name in ("where", "filter", "filter_by"))
            # An invite is also found by its token hash, or by the signed-in person's own (verified) address.
            keys = "firm_id|user_id|token_hash|email" if model == "Invite" else "firm_id|user_id"
            if not re.search(rf"\b{model}\.({keys})\b|\b(firm_id|user_id)\s*=", filters):
                bad.append(f"{rel}:{code[:m.start()].count(chr(10)) + 1}")
    assert seen, "the scan found no membership queries at all"
    assert not bad, "unfiltered memberships/invites query: " + ", ".join(bad)


def test_the_scan_ignores_comments_and_docstrings_but_catches_code():
    code = _code('"""select(Membership) User.enterprise_id == x"""\n# User.enterprise_id == y\nx = 1\n')
    assert not _ENTERPRISE_ID.search(code) and not _START.search(code)
    code = _code("q = select(Membership).where(Membership.removed_at.is_(None))\n")
    _, chain = _statement(code, _START.search(code).start())
    assert chain == [("where", "Membership.removed_at.is_(None)")]
