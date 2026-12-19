# Plans, limits and Polar Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Firms pay for AutoAccounting through Polar on Trial / Pro / Max / Company / Custom plans; pages and Casper are limited per seat and the limits replace the peso page-rate budget.

**Architecture:** Platform `plans` table (seeded, admin-edited) + one `aa_subscriptions` row per space. Pure plan maths in `services/plans/compute.py`; one enforcement module `services/plans/allowance.py` replaces the plan side of `usage_service` (same reservation semantics, same row-lock order). Polar is reached with plain `httpx` (`services/polar/client.py`) and its webhooks verified by a hand-written Standard Webhooks check; the webhook re-fetches the subscription and applies Polar's state. Builds on branch `feat/spaces-invites` (memberships, spaces); this branch is `feat/plans-polar`.

**Tech Stack:** FastAPI, async SQLAlchemy 2, Postgres FORCE RLS, httpx, Next.js 15 / React / TS, plain HTML homepage.

**Spec:** `docs/superpowers/specs/2026-12-19-plans-spaces-and-subscriptions-design.md` (sections "The plans", "Project 2", "Project 3", "Constraints that apply throughout").

## Global Constraints

- All prices in **USD**. Seed: Trial free 30 days, 1 seat, 1,000 pages, 600,000 Casper tokens/day; Pro $25/mo ($250/yr), 1 seat, 2,000 pages, 600,000; Max $100/mo ($1,000/yr), 1 seat, 10,000 pages, 3,000,000; Company per seat Pro $22/mo ($220/yr) or Max $90/mo ($900/yr), min 2 seats, each seat Pro or Max limits; Custom admin-set. Page pack $5 = 500 pages (one-time, firm pool, never expires while paid).
- Page cycle starts at Polar `current_period_start`; yearly plans reset monthly on the start day (clamped to month end, as `compute/billing_schedule`); trial cycle = the 30 days. No carry-over. Casper stays daily (Manila midnight).
- A page counts against the uploader's seat (`aa_uploads.uploaded_by`, `aa_extract_runs.created_by`); `source="email"` files and files with no person count against the owner's seat. Debit seat first, then pool.
- Refusal copy at the limit: "You've used this month's pages. They refill on <date>, or buy a page pack." Lapsed copy: "Your trial has ended. Choose a plan to keep reading documents." (paid lapse: "Your plan has ended. Choose a plan to keep reading documents."). Personal-plan invite refusal: "Upgrade to Company to add people". Trial disposable refusal: "Use a work or personal email to start a trial".
- Lapsed = read-only for paid work only: no new pages read (upload, Extract, email attachments held with reason `plan_inactive`) and no Casper. Books, filings, downloads, exports never check the plan. Data never deleted. Pages already admitted before the lapse still finish.
- `page_rate` / `page_rate_tiers` / `budget` / `special_page_rate` stay in the schema but stop gating; the admin Page rate card is removed. `ApiUsage` monthly counts stay (admin stats).
- Existing firms on deploy: `aa_subscriptions` status `custom`, no end date, `custom_limits = {seats: <live members>, pages: 2000, casper_tokens: 600000}`; peso balance not converted. A firm moved off Custom keeps its old limits for 30 days with an owner banner "Your plan changes on <date>: choose a plan".
- Trial: needs `users.email_verified_at`; one per `trial_claims.normalized_email` (lowercase; gmail.com / googlemail.com drop dots and `+tag`; all domains drop `+tag`); disposable domains refused (vendored list `backend/app/data/disposable_domains.txt`); ≤ 3 trials per client IP per day (`edge.client_ip`, stored as `ip_hash` = SHA-256 of IP + `JWT_SECRET`). Admin can extend or grant a trial.
- New aa_* tables: RLS (`rls._FIRM_TABLES`) + explicit `enterprise_id` filters + `schema.py`; `aa_subscriptions` also gets a SELECT-only admin policy. Platform tables `plans`, `trial_claims`, `polar_events` have no RLS and no firm data.
- Transaction pooler: no session state, no advisory locks; row locks only, firm owner row first (`db.refresh(owner, with_for_update=True)`), as `usage_service` does today.
- Every change audited before commit (`audit.record`); new entity `subscription` (area `billing` in `accounting_audit.ENTITY_AREA`, labels in `AuditTrail.tsx`). Webhook changes are system events.
- No new Python dependency: Polar via `httpx`, signature check hand-written (HMAC-SHA256, `hmac.compare_digest`).
- Polar env: `POLAR_ACCESS_TOKEN`, `POLAR_WEBHOOK_SECRET`, `POLAR_SERVER` (`sandbox|production`, default `sandbox`); Secret Manager `AA_POLAR_ACCESS_TOKEN`, `AA_POLAR_WEBHOOK_SECRET`. Empty token = Plans page shows "Billing isn't set up yet"; trials still work. Base URLs `https://sandbox-api.polar.sh/v1` / `https://api.polar.sh/v1`; header `Authorization: Bearer <token>`.
- Logs carry ids and counts, never emails, names or card details. Routes under `/api/accounting` / `/api/team` go in `features.ROUTES` or `ALWAYS_ON`. Homepage copy rule: no subhead under section headings.

## Decisions the spec left open (my calls)

- Trials and "Start your own space" open together behind the existing `SELF_SERVE_SPACES` flag (default false): the deploy changes nothing for sign-ups until the owner flips it once Polar is live.
- Admin "Make firm" starts a 30-day trial without a trial claim; the admin can then set Custom.
- A space with no `aa_subscriptions` row is treated as lapsed (fail closed) and logged `plans.no_subscription firm=<id>`; admin spaces are never billed (as today).
- Company mixed levels: one Polar subscription per seat level (Pro seats, Max seats) on one Polar customer (`external_customer_id` = firm id).
- Plan changes (Pro ↔ Max, monthly ↔ yearly) go through `PATCH /v1/subscriptions/{id}` with the new `product_id` if Polar's API offers it (implementer checks `https://polar.sh/docs/api-reference/subscriptions/update`), else the Plans page sends the owner to the Polar customer portal.
- Products are created by a script (`scripts.polar_setup`) that writes their ids into `plans.polar_product_ids`, run once per environment by a person.

## Review Focus

- Webhook delivered twice, out of order, or for a customer we don't know → no double apply, newest Polar state wins (re-fetched), unknown customer logged by id and answered 200. (Task 5 tests.)
- A seat frees up when a member leaves or a pending invite expires or is cancelled → the next invite is allowed; expired invites never hold a seat. (Task 4 tests.)
- A file admitted just before the trial ends or the cycle resets → it is still read; its pages count in the cycle it is read in, never refused mid-read. (Task 3 tests.)
- Deploy on the existing DB with no Polar configured → every existing firm keeps uploading (Custom, 2,000 pages × members) and nobody sees a paywall. (Task 1 + Task 3 tests.)
- Polar down or token wrong → checkout / portal answer 502 "Billing is unavailable right now" and nothing else in the app is affected; the webhook still stores events. (Task 5 tests.)

---

### Task 1: Plans data, seeds and the existing-firm migration

**Files:**
- Create: `backend/app/models/plans.py` (`Plan`, `TrialClaim`, `PolarEvent`), `backend/app/services/plans/__init__.py`, `backend/app/services/plans/seed.py`
- Modify: `backend/app/models/accounting.py` (`AASubscription`, `AAPageUsage`, `AAPagePool`, `AAPagePoolEntry`), `backend/app/models/membership.py` (`seat_level`), `backend/app/models/__init__.py`, `backend/app/services/accounting/schema.py`, `backend/app/services/accounting/rls.py`, `backend/app/startup_migrations.py`
- Test: `backend/tests/test_plans_data.py`

**Interfaces:**
- Produces tables:
  - `plans`: `key` (pk, str 40: `trial|pro|max|company|pack|custom`), `name`, `kind` (`personal|seats|pack|custom`), `price_month_cents`, `price_year_cents`, `pages`, `casper_tokens`, `seat_levels` (JSONB `{pro: {pages, casper_tokens, price_month_cents, price_year_cents}, max: {...}}`), `min_seats`, `max_seats`, `polar_product_ids` (JSONB: personal `{month, year}`, company `{pro: {month, year}, max: {month, year}}`, pack `{once}`), `public`, `sort`, `archived_at`.
  - `aa_subscriptions` (unique `enterprise_id`): `plan_key`, `status` (`trial|active|past_due|canceled|lapsed|custom`), `trial_ends_at`, `cycle_anchor`, `current_period_start`, `current_period_end`, `cancel_at_period_end`, `seats` (JSONB `{pro: n, max: n}`), `interval` (`month|year|null`), `polar_customer_id`, `polar_subscription_ids` (JSONB `{pro|max|personal: id}`), `custom_limits` (JSONB `{seats, pages, casper_tokens, ends_at}`), `pending_change` (JSONB `{plan_key, at}` or null), `updated_from_event_at`, `created_at`, `updated_at`.
  - `aa_page_usage` (unique `enterprise_id, user_id, cycle_start`): `pages` int.
  - `aa_page_pool` (pk `enterprise_id`): `pages` int; `aa_page_pool_entries`: `enterprise_id`, `pages` (+/-), `reason` (`pack|admin|debit`), `order_id` (unique when not null), `created_by`, `created_at`.
  - `trial_claims`: `normalized_email` unique, `user_id`, `ip_hash`, `created_at`. `polar_events`: `id` (str pk = webhook-id), `type`, `received_at`, `processed_at`, `error`.
  - `memberships.seat_level` str 10 default `'pro'`.
- Produces `seed.seed_statements() -> list[str]` (idempotent `INSERT ... ON CONFLICT (key) DO NOTHING` for trial/pro/max/company/pack with the Global Constraints numbers) and `schema.subscription_backfill_statements() -> list[str]`.

- [ ] **Step 1: Write failing tests** in `tests/test_plans_data.py`:
  - `test_seed_values`: parse the seed rows (expose them as `seed.SEED_PLANS: list[dict]`) and assert `pro` = 2500 / 25000 cents, 2000 pages, 600000 tokens, 1 seat; `max` = 10000 / 100000, 10000, 3000000; `company.seat_levels.pro.price_month_cents == 2200`, `.max.price_month_cents == 9000`, `min_seats == 2`; `trial.pages == 1000`; `pack` 500 pages, `price_month_cents == 500` (one-time price stored there).
  - `test_seed_is_idempotent`: every seed statement contains `ON CONFLICT (key) DO NOTHING`.
  - `test_backfill_custom_for_existing_firms`: the backfill SQL inserts `status='custom'`, `plan_key='custom'`, `custom_limits` with `pages` 2000, `casper_tokens` 600000 and `seats` = count of live active memberships of the firm, only for own-space memberships (`firm_id = user_id`) of non-admin users, and only `WHERE NOT EXISTS (SELECT 1 FROM aa_subscriptions s WHERE s.enterprise_id = ...)`.
  - `test_new_tables_have_rls`: `aa_subscriptions`, `aa_page_usage`, `aa_page_pool`, `aa_page_pool_entries` are in `rls._FIRM_TABLES`; `plans`, `trial_claims`, `polar_events` are not; an `aa_subscriptions_admin_read` SELECT policy exists (same shape as `aa_extract_formats_admin_read`).
- [ ] **Step 2:** Run `docker compose exec -T backend python -m pytest -q tests/test_plans_data.py` → FAIL (import errors).
- [ ] **Step 3:** Implement models, seed, schema columns (`memberships.seat_level` additive), RLS entries, admin read policy, and wire into `startup_migrations` in this order: create_all → columns → spaces backfill → **plan seed → subscription backfill** → RLS.
- [ ] **Step 4:** Run the test file → PASS; full suite → no regressions.
- [ ] **Step 5:** Commit `feat(plans): plans tables, seeds and custom plans for existing firms`.

### Task 2: Pure plan maths

**Files:**
- Create: `backend/app/services/plans/compute.py`
- Test: `backend/tests/test_plans_compute.py`

**Interfaces:**
- Produces (pure, no DB):
  - `normalize_email(email: str) -> str`
  - `cycle_window(sub: SubView, now: datetime) -> tuple[datetime, datetime]` — trial: (trial start, `trial_ends_at`); monthly: Polar period; yearly / custom: monthly steps from `cycle_anchor` clamped to month end.
  - `plan_state(sub: SubView | None, now: datetime) -> str` — `active|trial|custom|lapsed` + `lapse_reason(sub, now) -> str | None` (`trial_over|ended|no_plan`). Rules: trial active until `trial_ends_at`; `active`/`past_due` active; `canceled` active until `current_period_end`; `custom` active until `custom_limits.ends_at` if set; `lapsed` / None lapsed.
  - `seat_limits(sub: SubView, plan: PlanView, seat_level: str, now: datetime) -> tuple[int, int]` — (pages, casper tokens); custom uses `custom_limits`; while `pending_change.at > now` the old (current) limits apply.
  - `seat_capacity(sub, plan) -> dict[str, int]` — seats per level (`{"pro": 1}` personal/trial; Polar `seats` for company; `{"pro": custom_limits.seats}` custom).
  - `admission_ok(seats: dict[UUID, SeatUse], pool: int) -> bool` with `SeatUse(limit, used, pending)`: sum of `max(0, used + pending - limit)` ≤ pool.
  - `split_debit(limit: int, used: int, pages: int) -> tuple[int, int]` — (seat pages, pool pages) = pages beyond `limit` go to the pool.
  - `SubView` / `PlanView` frozen dataclasses mirroring the Task 1 columns.
- [ ] **Step 1: Failing tests** with exact values: `normalize_email("J.Doe+x@GoogleMail.com") == "jdoe@googlemail.com"`, `"a.b+c@firm.ph" -> "a.b@firm.ph"`; yearly anchor 2027-01-31 → window on 2027-03-05 is (2027-02-28, 2027-03-31); trial ending yesterday → `lapsed`/`trial_over`; `canceled` with period end tomorrow → `active`; custom with `ends_at` past → `lapsed`/`ended`; `admission_ok({a: (2000, 1990, 20)}, 0) is False`, with pool 10 → True; `split_debit(2000, 1995, 10) == (5, 5)`; `split_debit(2000, 2100, 3) == (0, 3)`; pending change in the future keeps custom limits.
- [ ] **Step 2:** Run → FAIL. **Step 3:** Implement. **Step 4:** Run → PASS.
- [ ] **Step 5:** Commit `feat(plans): pure plan maths (cycles, state, seat limits, admission)`.

### Task 3: Page enforcement replaces the peso budget

**Files:**
- Create: `backend/app/services/plans/allowance.py`
- Modify: `backend/app/services/usage_service.py` (plan side removed from `assert_pending_page_budget`, `upload_budget_refusal`, `charge_for_pages`; keep them as thin wrappers calling `allowance` so call sites change little, or switch call sites, implementer's choice), `backend/app/routers/accounting.py:80-105`, `backend/app/routers/accounting_extract.py:75-95,400-410`, `backend/app/services/accounting/upload_ingest.py:118-125`, `backend/app/services/accounting/pipeline.py:525-535`, `backend/app/services/accounting/extract/runner.py:525-535`, `backend/app/services/accounting/mail/ingest.py:335-342`
- Test: `backend/tests/test_plans_allowance.py`

**Interfaces:**
- Consumes: Task 1 models, Task 2 compute.
- Produces:
  - `async def load(db, firm_id) -> tuple[SubView | None, PlanView | None]`
  - `async def page_allowance(db, firm_id: UUID, user_id: UUID) -> Allowance` with fields `limit, used, pending, pool, resets_at, state, reason` (for the Usage page and refusals).
  - `async def upload_refusal(db, owner: User, seat_id: UUID) -> str | None` — no lock, no writes; lapsed copy or limit copy (Global Constraints), else None.
  - `async def assert_admission(db, owner: User) -> None` — `db.refresh(owner, with_for_update=True)` first, then all seats' used + pending (unread `aa_files` joined to live uploads, by `uploaded_by` unless `source='email'`; unread Extract files by run `created_by`; person missing / not a live member → owner), raises `ValueError(<copy>)` when lapsed or `not admission_ok`.
  - `async def charge_pages(db, owner: User, seat_id: UUID | None, pages: int) -> None` — owner row lock first, then upsert `aa_page_usage` for the cycle at read time, pool debit for `split_debit`'s pool part (clamped at 0, `aa_page_pool_entries` reason `debit`); never raises for a short pool (admission already happened).
  - Mail: held reason `plan_inactive` when lapsed, `pages_used` when at the limit (reuse the existing held-files path).
- [ ] **Step 1: Failing tests** (fakes, as `test_usage_*` do today):
  - custom firm with 2 members, 2,000 pages each: member A at 1,990 used + 20 pending → `assert_admission` raises the limit copy; with 10 pool pages → passes.
  - email file pages count against the owner's seat; an Extract file counts against `created_by`.
  - trial over → `upload_refusal` returns the lapsed copy; `assert_admission` raises it.
  - **admitted-then-lapsed:** `charge_pages` after the trial ends still records the pages and does not raise.
  - **cycle boundary:** pages charged after the reset go to the new `cycle_start` row.
  - no subscription row → lapsed copy and log line `plans.no_subscription`.
  - admin space → never refused, never charged.
  - lock order: the owner row is locked before any usage row (assert call order on the fake session).
  - peso budget no longer gates: firm with `budget=0` and a page rate set but plan room → admitted.
- [ ] **Step 2:** Run → FAIL. **Step 3:** Implement and switch every call site listed above. **Step 4:** Run the new file + `tests/test_usage*` + `tests/test_mail*` + `tests/test_extract*` → PASS (update old tests that asserted peso refusals to the new copy).
- [ ] **Step 5:** Commit `feat(plans): pages limited per seat by plan; peso budget stops gating`.

### Task 4: Casper limits, trials and seats

**Files:**
- Create: `backend/app/services/plans/trials.py`, `backend/app/data/disposable_domains.txt`, `backend/app/routers/billing.py` (trial route here; Polar routes added in Task 5)
- Modify: `backend/app/routers/accounting_assistant.py:78-110`, `backend/app/services/accounting/assistant/usage.py`, `backend/app/services/invites.py` (seat check), `backend/app/routers/team.py` (invite body gets `seat_level: "pro"|"max"`, default `pro`), `backend/app/routers/admin.py` (`promote_to_firm` creates a trial subscription), `backend/app/main.py` (mount `billing` router at `/api/billing`)
- Test: `backend/tests/test_plans_casper.py`, `backend/tests/test_plans_trials.py`, `backend/tests/test_plans_seats.py`

**Interfaces:**
- Casper: user cap = the caller's seat `casper_tokens`; firm cap = sum over live active members' seat caps; platform cap unchanged. Lapsed → 402 with the lapsed copy. `GET /assistant/info` adds `"meter": {"used_pct": int 0-100, "resets_at": ISO, "warn": used_pct >= 80}` and `caps` from the plan.
- `POST /api/billing/trial` (signed in, any space) → 404 unless `SELF_SERVE_SPACES`; refusals 409 with `{"code": ..., "message": ...}`: `unverified`, `already_owner`, `trial_used`, `disposable`, `ip_limit`; on success `create_own_space` + `aa_subscriptions` (`trial`, `trial_ends_at` = now + 30 days, `cycle_anchor` = now) + `trial_claims` row + audit `subscription/create`, returns a token for the new space (as `/api/auth/spaces/own` does). `trials.can_start(email, ip, db) -> str | None` returns the refusal code.
- Seats: `invites.create_invite` refuses `"Upgrade to Company to add people"` (409 `code: upgrade`) on personal / trial plans; on Company / Custom, live active memberships + pending unexpired invites at that `seat_level` must be < `seat_capacity[level]` else 409 `code: no_seat` with `{"level", "price_month_cents"}` (Company) so the UI can offer "Add a seat". Accepting an invite writes `memberships.seat_level` from the invite (`invites.seat_level` column, additive).
- [ ] **Step 1: Failing tests:** Max seat gets 3,000,000 user cap, Pro 600,000; Company with 2 Pro + 1 Max seats firm cap = 4,200,000; info `used_pct` 34 for 204,000 of 600,000; 80% → `warn`; lapsed chat → 402. Trials: unverified → `unverified`; `j.doe+1@gmail.com` after `jdoe@gmail.com` claimed → `trial_used`; `x@mailinator.com` → `disposable`; 4th from one IP in a day → `ip_limit`; flag off → 404; success creates subscription 30 days out and a claim. Seats: Pro plan invite → `upgrade`; Company 2 Pro seats with owner + 1 member → `no_seat`; an **expired** pending invite does not hold a seat; a cancelled invite or a removed member frees one; admin Make firm → trial row exists.
- [ ] **Step 2:** Run → FAIL. **Step 3:** Implement. **Step 4:** Run the three files + `tests/test_assistant*` + `tests/test_invites*` + `tests/test_spaces*` → PASS.
- [ ] **Step 5:** Commit `feat(plans): Casper limits per seat, email-verified trials, seat checks on invites`.

### Task 5: Polar client, checkout, portal, seats and webhook

**Files:**
- Create: `backend/app/services/polar/__init__.py`, `client.py`, `webhook.py`, `apply.py`; `backend/scripts/polar_setup.py`, `backend/scripts/polar_webhook_sample.py`
- Modify: `backend/app/config.py` (Polar env), `backend/app/routers/billing.py`, `backend/app/main.py` (abuse middleware: let `POST /api/polar/webhook` through when `webhook-id`, `webhook-timestamp`, `webhook-signature` headers are all present; signature itself is checked in the route; default 1 MiB body cap), `.env.example`
- Test: `backend/tests/test_polar_webhook.py`, `backend/tests/test_polar_billing.py`

**Interfaces:**
- `client.PolarClient(token, server)` (httpx.AsyncClient, timeout 15 s, raises `PolarUnavailable` on transport errors / 5xx / 401): `create_checkout(products: list[str], external_customer_id: str, metadata: dict, success_url: str, seats: int | None, customer_email: str | None) -> str` (`POST /checkouts/`, returns `url`); `customer_portal(external_customer_id: str, return_url: str) -> str` (`POST /customer-sessions/`, returns `customer_portal_url`); `get_subscription(id) -> dict` (`GET /subscriptions/{id}`); `update_seats(id, seats: int) -> dict` (`PATCH /subscriptions/{id}` `{"seats": n, "proration_behavior": "prorate"}`); `cancel_at_period_end(id, flag: bool)`; `change_product(id, product_id)` if supported (see decisions). Endpoint paths verified against `https://polar.sh/docs/api-reference` before use.
- `webhook.verify(body: bytes, headers: Mapping[str, str], secret: str, now: datetime) -> dict` — Standard Webhooks: signed content `f"{id}.{timestamp}.{body}"`, HMAC-SHA256; key = base64-decode of the part after `whsec_`, falling back to the UTF-8 bytes of the whole secret (Polar's older secrets); `webhook-signature` may hold several space-separated `v1,<b64>` entries; reject timestamps more than 300 s from `now`; raises `ValueError` → route answers 401.
- Routes (owner of the current space only, else 403; empty token → 503 "Billing isn't set up yet"; `PolarUnavailable` → 502 "Billing is unavailable right now"):
  - `POST /api/billing/checkout {plan: "pro"|"max"|"company", interval: "month"|"year", seats?: {pro?: int, max?: int}}` → `{url}`; Company needs total seats ≥ `min_seats` and ≥ live members; metadata `{firm_id, plan_key}`, `external_customer_id` = firm id, success URL `<first FRONTEND_URL>/accounting/plans?checkout={CHECKOUT_ID}`.
  - `POST /api/billing/seats {level, add: 1}` → existing level subscription: `update_seats`; none: checkout for that level's seat product. `POST /api/billing/seats {level, remove: 1}` refused below occupied seats.
  - `POST /api/billing/change {plan, interval}` → refuses Company → personal while members > 1; uses `change_product` or returns `{portal: url}`.
  - `GET /api/billing/portal` → `{url}`. `POST /api/billing/pack` → checkout for the pack product (quantity 1).
  - `GET /api/billing/status` → plan, state, seats, interval, period end, pending change, billing configured flag (any member; prices only for the owner).
  - `POST /api/polar/webhook` → verify; insert `polar_events` (duplicate id → 200 without applying); then `apply.handle(db, event)`; answer 200 once stored, 500 only when storing fails. Unknown customer / product → log ids, mark processed with `error`, 200.
- `apply.handle`: for `subscription.*` re-fetch with `get_subscription` and apply only if Polar's `modified_at` (fallback event `timestamp`) is newer than `updated_from_event_at`; map product id → (plan, interval, level) via `plans.polar_product_ids`; statuses `trialing|active` → `active`, `past_due|unpaid` → `past_due`, `canceled` with `cancel_at_period_end` → `canceled`, `revoked` / `incomplete_expired` / ended → `lapsed`; copy `current_period_start/end`, `seats` per level, `polar_customer_id`, subscription id per level; moving off Custom sets `pending_change = {plan_key, at: now + 30 days}` instead of replacing limits at once; `order.paid` for the pack product → pool + 500 × quantity with `order_id` unique (repeat → no-op). Bind the firm owner's own space (`bind_session_user(db, owner_id, owner_id)`) before writing; audit `subscription` system events.
- `scripts/polar_setup.py --server sandbox|production [--dry-run]` creates the 9 products (Pro month/year, Max month/year, Company Pro seat month/year with `amount_type: "seat_based"`, Company Max seat month/year, Page pack one-time) from the `plans` rows and writes the ids to `plans.polar_product_ids`; refuses if ids already exist (no duplicates). `scripts/polar_webhook_sample.py <event.json>` signs with the local `POLAR_WEBHOOK_SECRET` and posts to the local backend.
- [ ] **Step 1: Failing tests:** signature known-answer test (fixed secret, id, timestamp, body → expected base64), wrong signature → 401, timestamp 301 s old → 401, multiple signatures one valid → ok, legacy raw-key secret → ok; duplicate webhook id applied once; older event after newer → ignored (state from re-fetch); `order.paid` twice → pool +500 once; unknown customer → 200 + `error`; Custom firm subscribing to Pro → `pending_change` 30 days out, limits unchanged until then; checkout by a manager → 403; Company checkout with 1 seat → 422; no token → 503; `PolarUnavailable` → 502; seat remove below occupied → 409; webhook route passes the abuse middleware with the three headers and a python UA, and is refused without them.
- [ ] **Step 2:** Run → FAIL. **Step 3:** Implement (httpx `MockTransport` in tests; never call Polar from tests). **Step 4:** Run → PASS; full suite; ruff.
- [ ] **Step 5:** Commit `feat(polar): checkout, portal, seats and verified webhooks`.

### Task 6: Platform admin → Plans

**Files:**
- Create: `backend/app/routers/admin_plans.py`, `frontend/src/components/admin/Plans.tsx`
- Modify: `backend/app/main.py`, `frontend/src/app/admin/page.tsx` (add Plans, remove the Page rate card), `frontend/src/lib/api.ts`, `frontend/src/types/index.ts`, `frontend/src/components/accounting/AuditTrail.tsx` (`subscription` labels), `backend/app/routers/accounting_audit.py` (`ENTITY_AREA["subscription"] = "billing"`), `backend/app/services/accounting/audit.py` (`ENTITIES`)
- Test: `backend/tests/test_admin_plans.py`

**Interfaces:**
- Admin only (`require_admin`): `GET /api/admin/plans` (rows); `PUT /api/admin/plans/{key}` (prices, pages, tokens, seat levels, public, sort; key and kind immutable); `GET /api/admin/firms/plans` (each firm: plan, state, seats, members, this cycle's pages used / limit, pool); `PUT /api/admin/firms/{firm_id}/plan` with one of `{custom: {seats, pages, casper_tokens, ends_at?}}`, `{extend_trial_days: 1-90}`, `{grant_trial: true}`, `{move_to: plan_key}` (from Custom → `pending_change` 30 days); `POST /api/admin/firms/{firm_id}/pool {pages: 1-100000, reason}`. Each writes under the firm owner's binding and audits `subscription` (admin as actor).
- [ ] **Step 1: Failing tests:** non-admin 403; editing `pro.pages` to 2500 persists; set Custom writes `custom_limits` + audit; extend trial adds days to `trial_ends_at`; pool grant adds an entry + balance; move Custom → Pro sets `pending_change.at` = now + 30 days.
- [ ] **Step 2:** Run → FAIL. **Step 3:** Implement backend + admin UI (table of firms, edit dialog; Page rate card removed). **Step 4:** Run → PASS; `npm run lint && npx tsc --noEmit`.
- [ ] **Step 5:** Commit `feat(plans): platform admin plans and firm limits`.

### Task 7: Usage meters, plan banners and the Plans page

**Files:**
- Create: `frontend/src/app/accounting/plans/page.tsx`, `frontend/src/components/plans/UsageMeter.tsx`, `frontend/src/components/plans/PlanBanner.tsx`, `frontend/src/app/usage/page.tsx`, `frontend/src/lib/plans-api.ts`, `frontend/src/types/plans.ts`
- Modify: `backend/app/routers/billing.py` (`GET /api/billing/usage`: the caller's seat pages bar + Casper bar + pool; owners/managers also every seat), `frontend/src/components/layout/SpaceMenu.tsx` (compact meter + Usage + Plans links), `frontend/src/components/assistant/AssistantDock.tsx` (bar at ≥ 80 %, reset time at 100 %), AuthGate shell (banner mount), `frontend/src/app/pending/page.tsx` ("Start your free trial" when `self_serve_spaces`, posts `/api/billing/trial`, shows refusal messages), Team invite form (seat level picker on Company; `upgrade` / `no_seat` handling with "Add a seat ($22/mo, prorated)")
- Test: `backend/tests/test_billing_usage.py`, `frontend/src/components/plans/UsageMeter.test.tsx`

**Interfaces:**
- Meter rows read `Pages this cycle ████░░ 61% · Resets Jan 4` and `Casper today ██░░░ 34% · Resets at 12:00 AM` (Manila); pool row "Page pack: 320 pages left" when > 0.
- Banners: owner on trial "Trial: <n> days left · Choose a plan"; everyone in a lapsed space "This space's plan has ended. Reading documents and Casper are paused." (+ "Choose a plan" for the owner); owner with `pending_change` "Your plan changes on <date>: choose a plan".
- Plans page (owner; others see plan name and state only): current plan, seats by level, period end, Upgrade / Change / Add seat / Buy page pack / Manage billing buttons calling Task 5 routes and following the returned URL; "Billing isn't set up yet" when not configured; on return with `?checkout=` shows "Thanks, your plan is updating…" and polls `GET /api/billing/status` (every 2 s, 30 s max).
- [ ] **Step 1: Failing tests:** usage route returns `used_pct` 61 for 1,220 / 2,000 and Manila `resets_at`; employee sees only their own seat; meter component renders the exact strings above for given props (vitest).
- [ ] **Step 2:** Run → FAIL. **Step 3:** Implement. **Step 4:** Backend test PASS; `npm run lint && npx tsc --noEmit && npm test && npm run build` clean.
- [ ] **Step 5:** Commit `feat(plans): usage meters, plan banners and the Plans page`.

### Task 8: Homepage pricing, docs and end-to-end check

**Files:**
- Modify: `frontend/public/index.html` (pricing section: Pro, Max, Company, Custom cards with the Global Constraints prices, monthly/yearly toggle, "Start free trial" → `/login?embed=1&trial=1`, Custom → the existing contact email; FAQ entries on the trial and plans with matching JSON-LD), `frontend/public/styles.css`, `frontend/public/app.js` (toggle), `frontend/public/llms.txt`, `frontend/src/app/login/page.tsx` (`trial=1` → after sign-in go to `/pending` which offers the trial), `CLAUDE.md` (gotcha "Plans and Polar"; update the Billing-is-opt-in first-run line), `PRODUCT.md`, `.env.example`, `deploy/README.md` (Polar setup: sandbox token + webhook endpoint `https://<domain>/api/polar/webhook` with the events listed in Task 5, `scripts.polar_setup`, secrets `AA_POLAR_*`, flip `SELF_SERVE_SPACES` last), `deploy/config.sh` (secret names)
- Create: `backend/scripts/plans_check.py` (development + local DB only, same guards as `spaces_isolation_check`): two throwaway firms, a trial and a Custom; checks that firm A's pages / usage / subscription are invisible to B, a forged webhook is refused, a signed sample `subscription.active` for A changes only A, `order.paid` twice adds the pool once; removes everything in `finally`; never calls Polar.
- [ ] **Step 1:** Write the script; run `docker compose exec -T backend python -m scripts.plans_check` → all OK.
- [ ] **Step 2:** Homepage: `cd frontend && npm run version-assets`; check the page in a browser at `http://localhost:3001/#pricing` (desktop and 390 px wide); FAQ JSON-LD matches the visible FAQ.
- [ ] **Step 3:** Full backend suite + ruff + frontend lint / tsc / test / build all clean.
- [ ] **Step 4:** Commit `feat(plans): homepage pricing, docs and plans check`.
