import asyncio
from datetime import datetime, timedelta, timezone
from uuid import uuid4

from sqlalchemy.dialects import postgresql

from app.models.membership import MemberRole, Membership
from app.models.user import User, UserRole
from app.services import memberships as ms
from app.services.memberships import mirror_for, pick_space, space_kind

T0 = datetime(2026, 1, 1, tzinfo=timezone.utc)


def m(firm, user, role="employee", *, days=0, active=True):
    return Membership(firm_id=firm, user_id=user, role=MemberRole(role), is_active=active,
                      created_at=T0 + timedelta(days=days))


def test_default_is_the_company_not_the_own_space():
    me, firm = uuid4(), uuid4()
    own, company = m(me, me, "enterprise", days=0), m(firm, me, days=5)
    assert pick_space(me, [own, company], None) is company


def test_default_is_the_oldest_company():
    me, a, b = uuid4(), uuid4(), uuid4()
    assert pick_space(me, [m(b, me, days=3), m(a, me, days=1)], None).firm_id == a


def test_default_falls_back_to_own_then_none():
    me = uuid4()
    assert pick_space(me, [m(me, me, "enterprise")], None).firm_id == me
    assert pick_space(me, [], None) is None


def test_a_named_space_never_falls_back():
    me, firm, other = uuid4(), uuid4(), uuid4()
    live = [m(me, me, "enterprise"), m(firm, me)]
    assert pick_space(me, live, other) is None
    assert pick_space(me, [m(firm, me, active=False)], firm) is None
    assert pick_space(me, live, firm).firm_id == firm


def test_inactive_membership_is_skipped_by_default_rule():
    me, firm = uuid4(), uuid4()
    assert pick_space(me, [m(firm, me, active=False), m(me, me, "enterprise")], None).firm_id == me


def test_mirror_matches_the_default_space():
    me, firm = uuid4(), uuid4()
    assert mirror_for(me, [m(firm, me, "manager")]) == (UserRole.MANAGER, firm)
    assert mirror_for(me, [m(me, me, "enterprise")]) == (UserRole.ENTERPRISE, None)
    assert mirror_for(me, []) == (UserRole.UNVERIFIED, None)
    # Deactivated staff keep their place in the admin list: an inactive membership still names the mirror's
    # default when nothing active exists (the request itself never acts in it; see apply_space).
    assert mirror_for(me, [m(firm, me, active=False)]) == (UserRole.EMPLOYEE, firm)
    assert mirror_for(me, [m(firm, me, active=False), m(me, me, "enterprise")]) == (UserRole.ENTERPRISE, None)


def test_space_kind():
    me, firm = uuid4(), uuid4()
    assert space_kind(me, m(me, me, "enterprise")) == "own"
    assert space_kind(me, m(firm, me)) == "member"


class StubDb:
    def __init__(self, result=None):
        self.stmts, self.added, self.result = [], [], result

    async def execute(self, stmt):
        self.stmts.append(stmt)
        res = self
        return res

    def scalars(self):
        return self

    def all(self):
        return self.result or []

    def scalar_one_or_none(self):
        return self.result

    def add(self, row):
        self.added.append(row)

    async def flush(self):
        pass


def sql(stmt):
    return str(stmt.compile(dialect=postgresql.dialect()))


def test_live_memberships_filters_user_and_removed():
    db = StubDb()
    asyncio.run(ms.live_memberships(db, uuid4()))
    s = sql(db.stmts[0])
    assert "removed_at IS NULL" in s and "memberships.user_id =" in s


def test_member_ids_is_live_active_for_the_firm():
    s = sql(ms.member_ids(uuid4()))
    assert "removed_at IS NULL" in s and "memberships.firm_id =" in s and "is_active" in s


def test_membership_or_none_scopes_and_locks():
    db = StubDb()
    asyncio.run(ms.membership_or_none(db, uuid4(), uuid4(), lock=True))
    s = sql(db.stmts[0])
    assert "removed_at IS NULL" in s and "firm_id =" in s and "user_id =" in s and "FOR UPDATE" in s
    db2 = StubDb()
    asyncio.run(ms.membership_or_none(db2, uuid4(), uuid4()))
    assert "FOR UPDATE" not in sql(db2.stmts[0])


def test_add_member_creates_a_new_row_without_access():
    db, firm = StubDb(), uuid4()
    user = User(id=uuid4())
    row = asyncio.run(ms.add_member(db, firm, user, MemberRole.EMPLOYEE))
    assert db.added == [row] and row.firm_id == firm and row.user_id == user.id
    assert row.access is None and row.is_active is True and row.removed_at is None


def test_remove_member_sets_removed_at_and_revokes_their_open_invites():
    row, now, db = m(uuid4(), uuid4()), T0, StubDb()
    asyncio.run(ms.remove_member(db, row, now))
    assert row.removed_at == now
    [stmt] = [s for s in db.stmts if "UPDATE invites" in sql(s)]
    text = sql(stmt)
    assert "invites.firm_id" in text and "invites.invited_by" in text and "accepted_at IS NULL" in text
    assert "revoked_at IS NULL" in text


def test_sync_user_row_applies_mirror_but_not_to_admins():
    firm = uuid4()
    u = User(id=uuid4(), role=UserRole.UNVERIFIED, enterprise_id=None, is_active=False)
    db = StubDb([m(firm, u.id, "manager")])
    asyncio.run(ms.sync_user_row(db, u))
    assert (u.role, u.enterprise_id, u.is_active) == (UserRole.MANAGER, firm, False)
    a = User(id=uuid4(), role=UserRole.ADMIN, enterprise_id=None)
    db2 = StubDb([m(firm, a.id)])
    asyncio.run(ms.sync_user_row(db2, a))
    assert a.role == UserRole.ADMIN and a.enterprise_id is None and not db2.stmts


def test_has_own_space_reads_the_own_live_membership():
    me = uuid4()
    db = StubDb(uuid4())
    assert asyncio.run(ms.has_own_space(db, me)) is True
    s = sql(db.stmts[0])
    assert "memberships.firm_id =" in s and "memberships.user_id =" in s and "removed_at IS NULL" in s
    assert asyncio.run(ms.has_own_space(StubDb(None), me)) is False


def test_is_firm_owner_ignores_the_users_row_mirror():
    owner_also_staff = User(id=uuid4(), role=UserRole.EMPLOYEE, enterprise_id=uuid4())
    assert asyncio.run(ms.is_firm_owner(StubDb(uuid4()), owner_also_staff)) is True
    mirror_says_owner = User(id=uuid4(), role=UserRole.ENTERPRISE)
    assert asyncio.run(ms.is_firm_owner(StubDb(None), mirror_says_owner)) is False
    admin, db = User(id=uuid4(), role=UserRole.ADMIN), StubDb(None)
    assert asyncio.run(ms.is_firm_owner(db, admin)) is True and not db.stmts
