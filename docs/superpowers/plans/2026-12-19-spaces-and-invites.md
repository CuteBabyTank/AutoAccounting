# Spaces and Invites Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** One sign-in can belong to several spaces (firms), switch between them per browser tab with the company as
the default, and firm owners / managers add people by emailed invite instead of attaching existing sign-ups.

**Architecture:** A new platform table `memberships` (no RLS, like `users`) is the source of truth for who belongs to
which firm and with what role / access. The JWT carries `ws` (the firm id of the space); `get_current_user` loads that
membership and puts the effective `role` / `enterprise_id` / `access` on the loaded `User` as *committed* values, so
every existing route, `scope_for`, features and access keep working. RLS reads a second GUC `app.current_firm_id` and
admits a firm only when `memberships` has a live row for (current user, that firm); unset firm GUC = the user's own
firm, so every background job that binds the owner is untouched. `users.role` / `users.enterprise_id` become a mirror
of the default space, kept by `memberships.sync_user_row`.

**Tech Stack:** FastAPI, SQLAlchemy 2 async, Postgres RLS, python-jose JWT, Next.js 15 / React / TypeScript.

**Spec:** `docs/superpowers/specs/2026-12-19-plans-spaces-and-subscriptions-design.md` (Project 1). Projects 2
(plans) and 3 (Polar) get their own plans after this ships.

## Global Constraints

- The firm id stays the owner's user id everywhere. A person owns at most one space (id = their user id).
- `memberships` and `invites` are platform tables **without RLS**; every query on them filters by `firm_id` or
  `user_id` in the app.
- Default space at sign-in: the oldest live membership in a firm the person doesn't own, else their own.
- Platform admins have only their own space: they can't accept invites or be invited.
- Invite: 256-bit token, only its SHA-256 stored, expires 7 days, single use, resend cancels the old token; the
  accepting account's **verified** email must equal the invited email (lowercased, trimmed).
- Owner invites `manager` or `employee`; a manager invites `employee` only.
- Invite limits: 50 per firm per day, 3 per address per hour.
- `SELF_SERVE_SPACES` env (default `false`): "Start your own space" only when true (project 2 turns it on).
- Transaction pooler: `SET LOCAL` / `set_config(..., true)` only; row locks, no advisory locks.
- Every change to firm people calls `audit.record` before commit (`team_member`; new entity `team_invite`, area `team`).
- New `/api/team` routes go in `features.ROUTES` (`tests/test_features.py`).
- Logs carry ids and counts, never email addresses.
- Copy: plain words ("space", "company", "personal"), no dashes in UI strings, matching the existing UI.

## Review Focus

- **A forged or stale `ws`** (another firm's id, a removed membership, a deactivated one) must get 403 and never fall
  back to that firm's data; the frontend then switches to the default space. Tested in Task 3.
- **Two tabs in two spaces**: an upload started in space A keeps filing into A while the person works in B in another
  tab (the job binds A's owner, never the token's space). Tested in Task 5 (`pipeline` bind stays firm-explicit).
- **Removed member mid-session**: their next request in that space is refused at once, even with an unexpired token.
  Tested in Task 3.
- **Existing firms on deploy**: every current owner / manager / employee keeps exactly the access they had, including
  deactivated and suspended-with-firm members staying off. Tested in Task 1 (backfill SQL) and Task 2 (mirror).
- **Invite to an address that already has an account under a different case / with spaces around it** joins the same
  account; an invite opened while signed in as someone else is refused with the masked address. Tested in Task 6.

---

## File Structure

Backend (`backend/app/`):
- `models/membership.py` (create): `Membership`, `Invite`.
- `services/memberships.py` (create): pure rules + DB helpers for spaces (pick, mirror, member filter, create/remove).
- `services/invites.py` (create): invite rules, token, send, accept.
- `routers/spaces.py` (create): `/api/auth/spaces`, `/api/auth/switch`, leave, own space.
- `routers/invites.py` (create): public `/api/invites/*`.
- `routers/team.py` (modify): members from memberships; invite routes replace `POST /members`.
- `routers/admin.py` (modify): make firm / change role / firm suspension through memberships.
- `dependencies.py`, `auth/jwt.py`, `services/accounting/rls.py`, `services/accounting/schema.py`,
  `services/auth_service.py`, `services/password_auth.py`, `services/features.py`, `services/accounting/work.py`,
  `services/accounting/assistant/scope.py`, `services/accounting/assistant/actions.py`,
  `services/accounting/mail/ingest.py`, `services/accounting/pipeline.py`, `config.py`, `main.py` (modify).
- `scripts/spaces_isolation_check.py` (create).

Frontend (`frontend/src/`):
- `types/index.ts`, `lib/auth.tsx`, `lib/api.ts` (modify), `lib/spaces.ts` (create).
- `components/layout/Sidebar.tsx` + `components/layout/SpaceMenu.tsx` (create).
- `app/invite/page.tsx` (create), `app/pending/page.tsx`, `app/team/page.tsx` (modify),
  `components/team/InviteForm.tsx`, `components/team/PendingInvites.tsx` (create).

---

### Task 1: Membership and invite tables, backfill, RLS on memberships

**Files:**
- Create: `backend/app/models/membership.py`
- Modify: `backend/app/models/__init__.py` (import so `create_all` sees them), `backend/app/services/accounting/schema.py`
  (`backfill_statements`), `backend/app/services/accounting/rls.py`
- Test: `backend/tests/test_memberships_schema.py`, update `backend/tests/test_accounting_rls.py`

**Interfaces:**
- Produces: `Membership` (`__tablename__ = "memberships"`): `id: UUID pk`, `firm_id: UUID FK users.id ondelete
  CASCADE, index`, `user_id: UUID FK users.id ondelete CASCADE, index`, `role: MemberRole` (str enum
  `enterprise|manager|employee`, values_callable like `UserRole`), `access: dict | None JSONB`, `is_active: bool
  default True`, `suspended_with_firm: bool default False`, `created_at`, `removed_at: datetime | None`. Partial unique
  index `uq_memberships_live` on `(firm_id, user_id) WHERE removed_at IS NULL`.
- Produces: `Invite` (`__tablename__ = "invites"`): `id`, `firm_id FK users.id`, `email: str(255)` (normalized),
  `role: MemberRole`, `token_hash: str(64) unique`, `invited_by: UUID FK users.id ondelete SET NULL, nullable`,
  `expires_at`, `created_at`, `accepted_at`, `accepted_user_id`, `revoked_at`. Index `(firm_id, email)`.
- Produces: `rls._FIRM_EXPR` reads both GUCs (below).

- [ ] **Step 1: Write the failing tests**

```python
# tests/test_memberships_schema.py
from app.services.accounting.schema import backfill_statements

def _backfill() -> str:
    return "\n".join(s for s in backfill_statements() if "memberships" in s)

def test_backfill_runs_only_on_an_empty_table():
    sql = _backfill()
    assert "INSERT INTO memberships" in sql
    assert "NOT EXISTS (SELECT 1 FROM memberships)" in sql

def test_backfill_maps_owners_admins_and_staff():
    sql = _backfill()
    assert "role IN ('admin', 'enterprise')" in sql          # own firm, role enterprise
    assert "role IN ('manager', 'employee')" in sql and "enterprise_id IS NOT NULL" in sql
    for column in ("access", "is_active", "suspended_with_firm"):
        assert column in sql

def test_backfill_reactivates_staff_accounts_after_moving_their_flag():
    # Staff deactivation moves to the membership; the account itself turns back on (platform disables stay).
    sql = "\n".join(backfill_statements())
    assert "UPDATE users SET is_active = true" in sql and "platform_disabled_at IS NULL" in sql
```

```python
# tests/test_accounting_rls.py (add)
def test_firm_expression_requires_a_live_membership_of_the_bound_space():
    sql = "\n".join(rls_statements())
    assert "FROM memberships m" in sql
    assert "current_setting('app.current_firm_id', true)" in sql
    assert "m.removed_at IS NULL" in sql and "m.is_active" in sql

def test_memberships_and_invites_have_no_policies():
    sql = "\n".join(rls_statements())
    assert "ON memberships" not in sql and "ON invites" not in sql
```

- [ ] **Step 2: Run them to see them fail**

Run: `docker compose exec backend python -m pytest -q tests/test_memberships_schema.py tests/test_accounting_rls.py`
Expected: FAIL (no backfill statements, old `_FIRM_EXPR`).

- [ ] **Step 3: Implement**

Models as in Interfaces. Backfill statements appended to `schema.backfill_statements()`, in this order:
1. Insert own-firm memberships for every user with `role IN ('admin', 'enterprise')` (`firm_id = user_id = id`,
   role `enterprise`, their `access` NULL, `is_active = true`, `suspended_with_firm = false`) and staff memberships for
   every user with `role IN ('manager', 'employee') AND enterprise_id IS NOT NULL` (`firm_id = enterprise_id`, their
   role, `access`, `is_active`, `suspended_with_firm`), the whole `INSERT ... SELECT` guarded by
   `WHERE NOT EXISTS (SELECT 1 FROM memberships)`.
2. `UPDATE users SET is_active = true WHERE role IN ('manager', 'employee') AND platform_disabled_at IS NULL AND
   is_active = false AND EXISTS (memberships row for them)`, so it runs harmlessly every start.

`_FIRM_EXPR` becomes:

```python
_FIRM_EXPR = (
    "(SELECT m.firm_id FROM memberships m "
    "WHERE m.user_id = NULLIF(current_setting('app.current_user_id', true), '')::uuid "
    "AND m.firm_id = COALESCE(NULLIF(current_setting('app.current_firm_id', true), '')::uuid, "
    "NULLIF(current_setting('app.current_user_id', true), '')::uuid) "
    "AND m.removed_at IS NULL AND m.is_active)"
)
```

Update the module docstring. Startup order is already create_all → columns → backfill → RLS, so memberships exist
before the new policy applies.

- [ ] **Step 4: Run the tests to see them pass**

Run: same as Step 2. Expected: PASS.

- [ ] **Step 5: Commit** `feat(spaces): memberships and invites tables, backfill, membership-checked RLS`

---

### Task 2: Space rules and membership helpers

**Files:**
- Create: `backend/app/services/memberships.py`
- Test: `backend/tests/test_memberships.py`

**Interfaces:**
- Produces (pure):
  - `pick_space(user_id: UUID, live: list[Membership], ws: UUID | None) -> Membership | None`: `ws` given → the live,
    active membership with that `firm_id` or `None` (never a fallback); `ws` None → default rule (oldest active
    membership with `firm_id != user_id` by `created_at`, else own, else `None`).
  - `mirror_for(user_id: UUID, live: list[Membership]) -> tuple[UserRole, UUID | None]`: role and `enterprise_id`
    for the default space (`ENTERPRISE, None` for own; staff role + firm; `UNVERIFIED, None` with none). Callers
    never apply it to admins.
  - `space_kind(user_id, m) -> Literal["own", "member"]`.
- Produces (DB):
  - `async live_memberships(db, user_id: UUID) -> list[Membership]` (`removed_at IS NULL`).
  - `member_ids(firm_id: UUID)` → a `select(Membership.user_id)` of live, active members (for `User.id.in_(...)`).
  - `async membership_or_none(db, firm_id, user_id, *, lock=False) -> Membership | None` (live only).
  - `async add_member(db, firm_id, user, role: MemberRole) -> Membership`: reactivates nothing; creates a new live
    row (a removed one stays as history), `access=None`.
  - `async remove_member(db, membership, now) -> None`: sets `removed_at`.
  - `async sync_user_row(db, user: User) -> None`: applies `mirror_for` to `users.role` / `users.enterprise_id`
    unless `user.role == ADMIN`.

- [ ] **Step 1: Write the failing tests**

```python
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

def test_inactive_membership_is_skipped_by_default_rule():
    me, firm = uuid4(), uuid4()
    assert pick_space(me, [m(firm, me, active=False), m(me, me, "enterprise")], None).firm_id == me

def test_mirror_matches_the_default_space():
    me, firm = uuid4(), uuid4()
    assert mirror_for(me, [m(firm, me, "manager")]) == (UserRole.MANAGER, firm)
    assert mirror_for(me, [m(me, me, "enterprise")]) == (UserRole.ENTERPRISE, None)
    assert mirror_for(me, []) == (UserRole.UNVERIFIED, None)
```

- [ ] **Step 2: Run** `docker compose exec backend python -m pytest -q tests/test_memberships.py` → FAIL (module missing).
- [ ] **Step 3: Implement** the functions in `services/memberships.py`.
- [ ] **Step 4: Run** the same → PASS.
- [ ] **Step 5: Commit** `feat(spaces): space choice and membership helpers`

---

### Task 3: Space in the token, effective membership per request, firm GUC

**Files:**
- Modify: `backend/app/auth/jwt.py`, `backend/app/dependencies.py`
- Test: `backend/tests/test_jwt.py` (add), `backend/tests/test_spaces_session.py` (create)

**Interfaces:**
- Consumes: `memberships.live_memberships`, `pick_space`.
- Produces:
  - `create_access_token(user_id, *, ws: str | None = None, scope=..., expires_minutes=..., password_changed_at=...)`
    adds `"ws"` when given; `create_sse_token(user_id, *, ws=None, password_changed_at=None)`.
  - `bind_session_user(db, user_id: str, firm_id: str | None = None)`: stores both in `Session.info`
    (`_SESSION_FIRM_KEY = "rls_firm_id"`), sets `app.current_firm_id` (empty string when None) alongside
    `app.current_user_id` in the same `set_config` calls; `_reapply_rls_guc` re-applies both (UUID-validated).
  - `async apply_space(db, user: User, ws: str | None) -> Membership | None` in `dependencies.py`: loads live
    memberships, `pick_space`; when `ws` is given and nothing matches → `HTTPException(403, detail={"code":
    "space_gone", "message": "You're no longer in this space."})`. On a match it sets, with
    `sqlalchemy.orm.attributes.set_committed_value`, `user.role` (unchanged for admins), `user.enterprise_id`
    (`None` when `firm_id == user.id`, else `firm_id`), `user.access` (membership's), `user.is_active` (unchanged),
    and stores `user.space_id = firm_id` (plain attribute on the instance, not a column). No match and no `ws` →
    the user is left as loaded (unverified path to `/pending`).
  - `get_current_user` calls `apply_space(db, user, payload.get("ws"))` and then
    `bind_session_user(db, str(user.id), str(space_id) if space_id else None)`.

- [ ] **Step 1: Write the failing tests**

```python
# test_jwt.py
def test_access_token_carries_the_space():
    tok = create_access_token(str(uuid4()), ws="0e2c9c1e-6f00-4a5e-9a7d-2c3e1f9b0a11")
    assert verify_token(tok)["ws"] == "0e2c9c1e-6f00-4a5e-9a7d-2c3e1f9b0a11"

def test_old_tokens_without_space_still_verify():
    assert "ws" not in verify_token(create_access_token(str(uuid4())))
```

```python
# test_spaces_session.py: db is a stub whose execute() returns the given memberships
def test_effective_role_comes_from_the_space_and_is_not_dirty(): ...
    # user row says EMPLOYEE of firm A; ws = own space → role ENTERPRISE, enterprise_id None,
    # and sqlalchemy.inspect(user).modified is False
def test_forged_space_is_refused():  # ws = a firm with no membership → 403 code space_gone
def test_removed_membership_is_refused_at_once():  # membership removed_at set → 403 space_gone
def test_deactivated_membership_is_refused(): ...
def test_admin_keeps_admin_role_in_own_space(): ...
def test_bind_sets_both_gucs():  # captured SQL contains app.current_firm_id with the firm id
```

Write each with explicit fixtures and asserts (`exc.value.status_code == 403`,
`exc.value.detail["code"] == "space_gone"`).

- [ ] **Step 2: Run** `docker compose exec backend python -m pytest -q tests/test_jwt.py tests/test_spaces_session.py` → FAIL.
- [ ] **Step 3: Implement** as in Interfaces. Pass `ws` through wherever `create_sse_token` is called today
  (grep `create_sse_token`).
- [ ] **Step 4: Run** the same plus `tests/test_sec3_token_binding.py tests/test_access.py tests/test_features.py` → PASS.
- [ ] **Step 5: Commit** `feat(spaces): space claim in the token, effective membership, firm GUC`

---

### Task 4: Sign-in default space, switch, list, leave, own space

**Files:**
- Create: `backend/app/routers/spaces.py`
- Modify: `backend/app/services/auth_service.py` (Google sign-in + `user_to_response`), `backend/app/services/password_auth.py`
  (3 token sites), `backend/app/routers/auth.py` (dev-login), `backend/app/config.py` (`self_serve_spaces: bool = False`),
  `backend/app/main.py` (include router under `/api/auth`), `.env.example` (`SELF_SERVE_SPACES=false`)
- Test: `backend/tests/test_spaces_routes.py`

**Interfaces:**
- Consumes: Task 2 helpers, Task 3 `create_access_token(ws=)`.
- Produces:
  - `async default_ws(db, user) -> str | None` in `memberships.py` (default membership's firm id as str); every
    sign-in path issues `create_access_token(..., ws=await default_ws(db, user))`.
  - `user_to_response` adds `"space_id": str(getattr(user, "space_id", None) or "") or None`.
  - `GET /api/auth/spaces` → `[{"firm_id", "name", "kind": "own"|"member", "role", "current": bool, "members": int}]`
    (`members` = live active memberships of that firm, owner included); `name` =
    firm owner's `organization_name` or their email's domain-less part; own first, then by `created_at`.
  - `POST /api/auth/switch {"firm_id": UUID}` → `TokenResponse` for that space (403 `space_gone` when not a live
    active member). Audit nothing (not a data change); log `space.switch user=<id> firm=<id>`.
  - `DELETE /api/auth/spaces/{firm_id}` → 204; refuses own space (400 "You can't leave your own space."); removes the
    membership, `sync_user_row`, audit `team_member` / `delete` with `reason="left"` in that firm.
  - `POST /api/auth/spaces/own` → 201 `TokenResponse` for the new own space; 404 when `settings.self_serve_spaces`
    is false; 409 when it exists; requires `email_verified_at`; creates the own membership + `aa_firm_settings` row
    the way admin "Make firm" does (share one helper `memberships.create_own_space(db, user)`).

- [ ] **Step 1: Write the failing tests** (router-isolation style with stubbed db, as in `tests/test_crud_membership_audit.py`):
  `test_sign_in_token_opens_the_company_by_default`, `test_switch_refuses_a_firm_you_are_not_in`,
  `test_switch_returns_a_token_for_the_space` (decoded `ws` equals firm id), `test_spaces_list_marks_current_and_own_first`,
  `test_leaving_own_space_is_refused`, `test_leaving_a_company_removes_membership_and_audits`,
  `test_own_space_route_is_off_by_default` (404).
- [ ] **Step 2: Run** `docker compose exec backend python -m pytest -q tests/test_spaces_routes.py` → FAIL.
- [ ] **Step 3: Implement.**
- [ ] **Step 4: Run** the same plus `tests/test_privacy_consent.py tests/test_passwords.py` → PASS.
- [ ] **Step 5: Commit** `feat(spaces): default space at sign-in, switch, list, leave`

---

### Task 5: Everything that lists a firm's people reads memberships

**Files:**
- Modify: `backend/app/routers/team.py` (all member routes), `backend/app/routers/admin.py` (change role, toggle
  active, firm member counts), `backend/app/services/accounting/work.py:21-32` (`firm_people`),
  `backend/app/services/accounting/assistant/scope.py:42-43`, `backend/app/services/accounting/assistant/actions.py:378,581`,
  `backend/app/services/accounting/mail/ingest.py:442-449` (`is_firm_member`), `backend/app/services/accounting/pipeline.py:157`
  (`bind_initiator` passes `firm_id`), `backend/app/services/accounting/assistant/actions.py` (any `bind_session_user`
  of a non-owner passes the action's firm)
- Test: update `backend/tests/test_crud_membership_audit.py`, `tests/test_crud_admin_audit.py`; create
  `backend/tests/test_spaces_wiring.py`

**Interfaces:**
- Consumes: `memberships.member_ids`, `membership_or_none`, `add_member`, `remove_member`, `sync_user_row`.
- Produces:
  - `team._member_or_404(db, firm_id, member_id, roles=...) -> tuple[Membership, User]` (live membership of that
    firm, `role in roles`); `MemberResponse` built from both (`role`, `is_active`, `access` from the membership).
  - `PUT /members/{id}` (activate / deactivate) writes `membership.is_active`; promote / demote write
    `membership.role`; `PUT /members/{id}/access` writes `membership.access`; `DELETE /members/{id}` =
    `remove_member` + `sync_user_row` (account and own space untouched). Audit snapshots use the membership fields
    `role, is_active, access` plus `firm_id`.
  - Admin `change_role`: to `enterprise` → `create_own_space` (keeps other memberships); to `manager|employee` with
    `enterprise_id` → remove other non-own memberships, `add_member` to that firm; to `unverified` → remove all
    non-own memberships; then `sync_user_row`. Owner rule (`409` for downgrading an owner) unchanged.
  - Admin `toggle_active` on a firm: member flags (`is_active`, `suspended_with_firm`) are updated on that firm's
    memberships (excluding the owner's own), with the same "only the ones the suspension turned off" logic.
  - `firm_people(db, ent, lock=False)`: owner (`User.id == ent`) or `User.id.in_(member_ids(ent))`; when locking, lock
    the membership rows too.
  - `assistant/scope.py`: User loader criterion `or_(User.id == ent, User.id.in_(member_ids(ent)))`; same predicate
    at `actions.py:378,581`.
  - `is_firm_member(db, firm_id, user_id)` → `user_id == firm_id or membership_or_none(...) is not None`.
- Produces (test): `test_spaces_wiring.py` scans `backend/app/routers` and `backend/app/services` and fails on any
  `User.enterprise_id ==` / `User.enterprise_id.in_` outside an allowlist (`services/memberships.py`,
  `services/platform_disabled_backfill.py`), and on any `select(Membership` / `select(Invite` without a `firm_id` or
  `user_id` filter in the same statement (regex over the source).

- [ ] **Step 1: Write the failing tests**:
  - `test_remove_member_keeps_the_account_and_ends_only_that_membership` (rewrite of the existing unlink test:
    `membership.removed_at is not None`, `user` row untouched except the mirror, audit `before.role == "employee"`,
    `after is None`).
  - `test_deactivate_member_only_affects_that_space`.
  - `test_firm_suspension_marks_memberships_not_accounts`.
  - `test_admin_make_firm_keeps_the_persons_company_membership`.
  - `test_firm_people_reads_memberships` (compiled SQL contains `memberships`).
  - The wiring test.
- [ ] **Step 2: Run** `docker compose exec backend python -m pytest -q tests/test_spaces_wiring.py tests/test_crud_membership_audit.py tests/test_crud_admin_audit.py tests/test_aa_work.py` → FAIL.
- [ ] **Step 3: Implement.** `POST /members` stays until Task 6 replaces it.
- [ ] **Step 4: Run** the whole suite: `docker compose exec backend python -m pytest -q` → all PASS;
  `docker compose exec backend ruff check app --select F,E9` → clean.
- [ ] **Step 5: Commit** `refactor(spaces): firm people, team and admin routes read memberships`

---

### Task 6: Invites

**Files:**
- Create: `backend/app/services/invites.py`, `backend/app/routers/invites.py`
- Modify: `backend/app/routers/team.py` (remove `POST /members`, add invite routes), `backend/app/services/features.py`
  (`ROUTES` for the new team paths), `backend/app/services/accounting/audit.py` (`ENTITIES` += `team_invite`),
  `backend/app/routers/accounting_audit.py` (`ENTITY_AREA["team_invite"] = "team"`), `backend/app/main.py`
- Test: `backend/tests/test_invites.py`, `backend/tests/test_invite_routes.py`

**Interfaces:**
- Produces (pure, `services/invites.py`):
  - `normalize_email(raw: str) -> str` (strip + lower).
  - `can_invite(caller_role: UserRole, role: MemberRole) -> bool` (owner/admin: manager|employee; manager: employee).
  - `invite_problem(invite: Invite, user: User, now: datetime) -> str | None` returning one of `"expired"`,
    `"revoked"`, `"used"`, `"wrong_account"`, `"unverified"`, `"admin"`, `"own_firm"`, or `None`.
  - `mask_email(email) -> str` (`"a••••@x.com"`: first character, four bullets, domain).
  - `new_token() -> tuple[str, str]` (raw `secrets.token_urlsafe(32)`, SHA-256 hex).
- Produces (DB):
  - `async create_invite(db, *, firm: User, caller: User, email: str, role: MemberRole, now) -> tuple[Invite, str]`
    (revokes earlier live invites for that firm + email; enforces limits via two `RateLimiter`s like
    `email_address_limiter`: `invite_firm_limiter` 50/day key firm id, `invite_address_limiter` 3/hour key
    firm+email; 429 "Too many invites. Try again later.").
  - `async send_invite(invite, raw_token, firm_name, inviter_name)`: `email_service.send(to, subject, text)`;
    subject `"<Inviter> invited you to <Firm> on AutoAccounting"`; body has the link
    `<first FRONTEND_URL origin>/invite?token=<raw>`, the firm name, "This link expires in 7 days.", and "If you
    weren't expecting this, you can ignore it."
  - `async accept(db, raw_token, user, now) -> Membership` (row-locks the invite; 404 for unknown hash, 409 with the
    problem code + message for the others; `wrong_account` message carries `mask_email`; an existing live membership
    of that firm → mark invite accepted and return it; else `add_member` + `sync_user_row`; audit `team_member` /
    `create` and `team_invite` / `update` (accepted) in the firm).
- Routes:
  - `GET /api/team/invites` (owner/manager) → live invites `[{id, email, role, invited_by_name, expires_at}]`.
  - `POST /api/team/invites {"email", "role"}` → 201 `{id, email, role, expires_at}`; 403 when `can_invite` is
    false; 409 "<email> is already in your team." when a live membership exists for an account with that email in
    this firm; audit `team_invite` / `create` (snapshot without the token hash).
  - `POST /api/team/invites/{id}/resend` → new token + email, old cancelled (same row, new `token_hash`,
    `expires_at`); `DELETE /api/team/invites/{id}` → `revoked_at`; both audited.
  - `GET /api/invites/{token}` (public, per-IP limit 30/10 min) → `{firm_name, inviter_name, role, email_masked,
    expires_at, problem}`; unknown → 404 "This invite link isn't valid."
  - `POST /api/invites/{token}/accept` (signed in) → `TokenResponse` for that space.
  - `GET /api/invites/mine` (signed in) → live invites for the caller's verified email:
    `[{id, firm_name, role, expires_at}]`; `POST /api/invites/mine/{id}/accept` → same as accept without a token
    (only when `invite.email == normalize_email(user.email)` and verified).

- [ ] **Step 1: Write the failing tests**:

```python
def test_manager_can_invite_only_employees():
    assert can_invite(UserRole.MANAGER, MemberRole.EMPLOYEE)
    assert not can_invite(UserRole.MANAGER, MemberRole.MANAGER)
    assert can_invite(UserRole.ENTERPRISE, MemberRole.MANAGER)
    assert not can_invite(UserRole.EMPLOYEE, MemberRole.EMPLOYEE)

def test_email_match_ignores_case_and_spaces():
    inv = invite(email=normalize_email("  Ana@Firm.PH "))
    assert invite_problem(inv, user(email="ana@firm.ph"), NOW) is None

def test_wrong_account_and_unverified_are_refused():
    inv = invite(email="ana@firm.ph")
    assert invite_problem(inv, user(email="bob@firm.ph"), NOW) == "wrong_account"
    assert invite_problem(inv, user(email="ana@firm.ph", verified=False), NOW) == "unverified"

def test_expired_used_revoked_admin_own_firm():
    ...  # one assert per code, in the order listed in Interfaces

def test_mask_email():
    assert mask_email("ana@firm.ph") == "a••••@firm.ph"

def test_token_is_stored_hashed():
    raw, digest = new_token()
    assert len(raw) >= 43 and digest == hashlib.sha256(raw.encode()).hexdigest()
```

  Route tests: `test_invite_route_refuses_manager_inviting_manager`, `test_invite_already_member_conflicts`,
  `test_resend_replaces_the_token`, `test_accept_returns_token_for_the_firm`,
  `test_accept_by_wrong_account_shows_masked_email`, `test_invite_routes_are_feature_mapped`
  (`features.ROUTES` covers `/api/team/invites`).
- [ ] **Step 2: Run** `docker compose exec backend python -m pytest -q tests/test_invites.py tests/test_invite_routes.py tests/test_features.py` → FAIL.
- [ ] **Step 3: Implement.** Abuse middleware: `/api/invites/{token}` is a normal browser GET (no change needed);
  confirm body limits default 1 MiB apply.
- [ ] **Step 4: Run** the full suite → PASS; ruff clean.
- [ ] **Step 5: Commit** `feat(team): email invites replace attaching sign-ups`

---

### Task 7: Frontend: space switcher, invite page, Team invites, pending page

**Files:**
- Create: `frontend/src/lib/spaces.ts`, `frontend/src/components/layout/SpaceMenu.tsx`, `frontend/src/app/invite/page.tsx`,
  `frontend/src/components/team/InviteForm.tsx`, `frontend/src/components/team/PendingInvites.tsx`
- Modify: `frontend/src/types/index.ts` (`User.space_id?: string | null`, `Space`, `Invite`, `MyInvite`),
  `frontend/src/lib/auth.tsx` (`switchSpace`, 403 `space_gone` handling), `frontend/src/lib/api.ts` (`teamApi`
  invites; drop `addMember`), `frontend/src/components/layout/Sidebar.tsx` (account card opens `SpaceMenu`),
  `frontend/src/app/team/page.tsx`, `frontend/src/app/pending/page.tsx`, `frontend/src/lib/personal-storage.ts` and
  `frontend/public/app.js` (clear `aa_pending_invite` on sign-out; then `npm run version-assets`)
- Test: `frontend/src/lib/spaces.test.ts`

**Interfaces:**
- Consumes: routes from Tasks 4 and 6.
- Produces:
  - `type Space = { firm_id: string; name: string; kind: "own" | "member"; role: UserRole; current: boolean; members: number }`.
  - `spacesApi = { list(): Promise<Space[]>, switchTo(firmId): Promise<{token: string}>, leave(firmId), invite(token),
    acceptInvite(token), mine(), acceptMine(id) }` in `lib/spaces.ts`.
  - `useAuth().switchSpace(firmId: string): Promise<void>`: stores the new token in `sessionStorage`
    (`autoaccounting_token`), refetches `/me`, then `window.location.assign("/accounting")` (a full reload clears
    every page's firm data).
  - On any 403 with `detail.code === "space_gone"` the axios interceptor calls `switchSpace` to the default (first
    `kind: "member"` else own from `list()`), or signs out when the list is empty.
  - `spaceLabel(space: Space): string` in `lib/spaces.ts`: `"Company"` for `member` and for an own space with other
    members, `"Personal"` for an own space used alone (`members === 1`).
- UI:
  - SpaceMenu (opens from the Sidebar account card): current space name + label; list of spaces, a check on the
    current one; "Start your own space" only when `GET /api/auth/config` reports `self_serve_spaces: true` (add the
    flag there); "Leave this space" for member spaces, with a confirm dialog; sign out.
  - `/invite?token=`: firm name, inviter, role, masked email; signed out → "Sign in or create an account with
    <masked>" opening `/login?embed=1`; the token is kept in `sessionStorage["aa_pending_invite"]` and AuthGate
    returns here after sign-in; signed in → "Join <Firm>" (accept, then the app opens in that space); problem codes
    as plain sentences ("This invite has expired. Ask <inviter> to send a new one.").
  - Team page: "Invite someone" (email + role; role select limited for managers) replaces Add member; Pending
    invites list with Resend / Revoke (confirm on revoke). Keep the Team tour's `data-tour` stops on visible elements.
  - `/pending`: lists `mine()` invites with Join buttons; else "Ask your firm to invite <your email>".
- [ ] **Step 1: Write the failing test** `spaces.test.ts`: `spaceLabel` for member / own-alone / own-with-members;
  `pickFallback(spaces)` (member first, else own, else null).
- [ ] **Step 2: Run** `cd frontend && npx vitest run src/lib/spaces.test.ts` → FAIL.
- [ ] **Step 3: Implement.**
- [ ] **Step 4: Run** `cd frontend && npm run lint && npx tsc --noEmit && npm test && npm run build` → PASS.
  Then in the running app (dev login): invite a second account (console email provider logs the link), accept, switch
  spaces in the account menu, confirm two tabs stay in their own spaces, remove the member and confirm their tab drops
  back to their default space on the next click.
- [ ] **Step 5: Commit** `feat(spaces): space switcher, invite page, team invites`

---

### Task 8: Isolation check, docs

**Files:**
- Create: `backend/scripts/spaces_isolation_check.py`
- Modify: `CLAUDE.md` (layout list + a **Spaces and invites** gotcha; update "First run" step 3 and the **Per-person
  access** note: access lives on the membership), `deploy/README.md` (run the isolation check against a NOBYPASSRLS
  role once), `.env.example`

**Interfaces:**
- `python -m scripts.spaces_isolation_check` (development + local DB only, refuses otherwise like
  `scripts/extract_isolation_check`): creates firm A (owner OA), person P (employee of A, owner of own space P), firm
  B; over HTTP checks: P's A-token can't read P-space companies and vice versa; a forged `ws` (B) gets 403
  `space_gone`; after removing P from A, P's still-valid A-token gets 403 on the next call; an invite for P accepted
  by OA is refused; under a NOBYPASSRLS role (if `ISOLATION_DB_ROLE` is set) a session bound to (P, A) sees no B rows.
  Cleans up in `finally`.
- [ ] **Step 1: Write the script** with each check printing `OK <name>` or raising.
- [ ] **Step 2: Run** `docker compose exec backend python -m scripts.spaces_isolation_check` → every line `OK`.
- [ ] **Step 3: Update the docs** (CLAUDE.md gotcha covers: memberships are authoritative, no RLS on them and always
  filter, `ws` claim, `set_committed_value` effective fields, both GUCs, default rule, invites, `SELF_SERVE_SPACES`,
  the wiring test).
- [ ] **Step 4: Run** `docker compose exec backend python -m pytest -q` → PASS.
- [ ] **Step 5: Commit** `docs(spaces): isolation check and notes`
