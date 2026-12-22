"""Invites: the pure rules (who may invite whom, whether an invite can be accepted, masking, tokens)."""

import hashlib
import uuid
from datetime import datetime, timedelta, timezone

from app.models.membership import Invite, MemberRole
from app.models.user import User, UserRole
from app.services.invites import can_invite, clean_name, invite_problem, mask_email, new_token, normalize_email

NOW = datetime(2026, 12, 1, tzinfo=timezone.utc)
FIRM = uuid.uuid4()


def invite(**kw):
    values = dict(id=uuid.uuid4(), firm_id=FIRM, email="ana@firm.ph", role=MemberRole.EMPLOYEE,
                  token_hash="0" * 64, invited_by=FIRM, expires_at=NOW + timedelta(days=7), created_at=NOW,
                  accepted_at=None, accepted_user_id=None, revoked_at=None)
    values.update(kw)
    return Invite(**values)


def user(email="ana@firm.ph", verified=True, role=UserRole.UNVERIFIED, id=None):
    return User(id=id or uuid.uuid4(), email=email, role=role, is_active=True,
                email_verified_at=NOW if verified else None)


def test_manager_can_invite_only_employees():
    assert can_invite(UserRole.MANAGER, MemberRole.EMPLOYEE)
    assert not can_invite(UserRole.MANAGER, MemberRole.MANAGER)
    assert can_invite(UserRole.ENTERPRISE, MemberRole.MANAGER)
    assert not can_invite(UserRole.EMPLOYEE, MemberRole.EMPLOYEE)


def test_nobody_invites_an_owner():
    assert not can_invite(UserRole.ENTERPRISE, MemberRole.ENTERPRISE)
    assert not can_invite(UserRole.ADMIN, MemberRole.EMPLOYEE)  # an admin's space takes no one
    assert not can_invite(UserRole.UNVERIFIED, MemberRole.EMPLOYEE)


def test_email_match_ignores_case_and_spaces():
    inv = invite(email=normalize_email("  Ana@Firm.PH "))
    assert invite_problem(inv, user(email="ana@firm.ph"), NOW) is None
    assert invite_problem(invite(), user(email=" ANA@firm.ph"), NOW) is None


def test_wrong_account_and_unverified_are_refused():
    inv = invite(email="ana@firm.ph")
    assert invite_problem(inv, user(email="bob@firm.ph"), NOW) == "wrong_account"
    assert invite_problem(inv, user(email="ana@firm.ph", verified=False), NOW) == "unverified"


def test_expired_used_revoked_admin_own_firm():
    assert invite_problem(invite(expires_at=NOW), user(), NOW) == "expired"
    assert invite_problem(invite(revoked_at=NOW), user(), NOW) == "revoked"
    assert invite_problem(invite(accepted_at=NOW), user(), NOW) == "used"
    assert invite_problem(invite(), user(email="bob@firm.ph"), NOW) == "wrong_account"
    assert invite_problem(invite(), user(verified=False), NOW) == "unverified"
    assert invite_problem(invite(), user(role=UserRole.ADMIN), NOW) == "admin"
    assert invite_problem(invite(), user(id=FIRM, role=UserRole.ENTERPRISE), NOW) == "own_firm"


def test_problem_order_is_the_listed_one():
    # An expired, revoked, used invite for someone else reads "expired" first.
    both = invite(expires_at=NOW - timedelta(days=1), revoked_at=NOW, accepted_at=NOW)
    assert invite_problem(both, user(email="bob@firm.ph"), NOW) == "expired"
    assert invite_problem(invite(revoked_at=NOW, accepted_at=NOW), user(), NOW) == "revoked"


def test_mask_email():
    assert mask_email("ana@firm.ph") == "a••••@firm.ph"
    assert mask_email("A@x.com") == "a••••@x.com"


def test_token_is_stored_hashed():
    raw, digest = new_token()
    assert len(raw) >= 43 and digest == hashlib.sha256(raw.encode()).hexdigest()
    assert new_token()[0] != raw


def test_clean_name_strips_control_text_links_and_domains():
    assert clean_name("Boss\r\nBcc: x@evil.ph  &  Co", "a team") == "Boss Bcc: & Co"
    assert clean_name("Visit https://evil.example now", "a team") == "Visit now"
    assert clean_name("go www.evil now", "a team") == "go now"
    assert clean_name("evil.ph", "a team") == "a team"
    assert clean_name("Ana Cruz, CPA", "A team member") == "Ana Cruz, CPA"
    assert clean_name("Rev. 2.0 Co", "a team") == "Rev. 2.0 Co"
    assert clean_name(None, "A team member") == "A team member"
    long = clean_name("x" * 200, "a team")
    assert len(long) == 80 and long.endswith("…")


def test_clean_name_normalizes_before_checking_domains():
    assert clean_name("evil．com", "a team") == "a team"            # fullwidth full stop
    assert clean_name("Visit www．evil．com", "a team") == "Visit"
    assert clean_name("evil。com", "a team") == "a team"            # ideographic full stop
    assert clean_name("evil｡com", "a team") == "a team"             # halfwidth ideographic full stop
    assert clean_name("Ana evil.\u200bcom", "A team member") == "Ana"  # zero-width space split
    assert clean_name("Ana\u200d Cruz", "A team member") == "Ana Cruz"
    assert clean_name("Ｂｏｓｓ ＆ Ｃｏ", "a team") == "Boss & Co"


def test_an_invite_stops_working_when_its_sender_can_no_longer_send_it(monkeypatch):
    import asyncio
    from types import SimpleNamespace
    from app.services import invites, memberships
    firm, manager = uuid.uuid4(), uuid.uuid4()
    sender = {}

    async def found(db, firm_id, user_id, *, lock=False):
        return sender.get((firm_id, user_id))

    monkeypatch.setattr(memberships, "membership_or_none", found)

    def ok(invited_by, role=MemberRole.EMPLOYEE):
        row = Invite(firm_id=firm, invited_by=invited_by, role=role)
        return asyncio.run(invites.inviter_can_still_invite(None, row))

    assert ok(firm, MemberRole.MANAGER) is True  # the owner
    assert ok(None) is False  # sender deleted
    assert ok(manager) is False  # removed (no live membership)
    sender[(firm, manager)] = SimpleNamespace(is_active=True, role=MemberRole.MANAGER)
    assert ok(manager) is True
    assert ok(manager, MemberRole.MANAGER) is False  # a manager never invites managers
    sender[(firm, manager)] = SimpleNamespace(is_active=False, role=MemberRole.MANAGER)
    assert ok(manager) is False  # deactivated
    sender[(firm, manager)] = SimpleNamespace(is_active=True, role=MemberRole.EMPLOYEE)
    assert ok(manager) is False  # demoted
