# Plans, spaces and subscriptions (Polar)

Status: design, 2026-12-19. Three projects, built in this order: **1. Spaces + invites**, **2. Plans + limits**,
**3. Polar payment**. Each ships on its own; 2 needs 1, 3 needs 2.

## Why

AutoAccounting has no way for a firm to pay on its own. Today the platform admin turns a sign-up into a firm by hand
("Make firm"), tops up a prepaid peso balance by hand, and every page read is debited from it. The owner wants
self-serve monthly plans "like Claude": try it free for a month, then pay; the allowance refills every month; a
solo plan, a bigger solo plan, and a per-seat company plan; and a person can belong to their firm and also have
their own space, switching between them in the account menu, with the company as the default.

**Success:** a stranger signs up, verifies their email, gets a 30-day Pro trial with no card, uses it, pays through
Polar, and their pages refill on their billing date. A firm owner invites staff by email, each seat has its own
allowance, and the meters show usage in percent like Claude's.

**Anti-goals (a failure even if it "works"):**
- One firm ever seeing another firm's data because of the new spaces. Isolation is the first requirement.
- Endless free trials from throwaway accounts.
- Locking a firm out of its own records when it stops paying (tax records must stay readable ≥ 5 years).
- Charging twice, or reading pages nobody paid for, when a webhook is late, repeated or out of order.

**Non-goals:** a permanent free plan; Polar usage meters; PH-peso pricing; changing the books, returns or the
firm's own client billing statements (`services/accounting/billing/`, which is unrelated: the firm billing its
clients).

## Approaches considered

**Spaces.**
- **A. Space in the session (chosen).** The token carries the space (`ws` = firm id); RLS checks the person is a
  live member of that firm (`memberships`). Per tab, safe for background jobs.
- **B. Rewrite `users.role` / `users.enterprise_id` on switch.** Smallest change, but the switch is per account,
  not per tab, and a running job or a request in flight in another tab would read and write under the new firm.
  Rejected: isolation risk.

**Payment.**
- **A. Polar for money, the app for limits (chosen).** Polar: checkout, cards, invoices, tax (merchant of record),
  seat counts, customer portal. The app: counts pages and Casper tokens live and refuses at the limit.
- **B. Polar usage meters.** Metering lags ingestion; the upload path must refuse page 2,001 at upload time, so the
  app would count anyway. Rejected.

**Trial.** In the app (no card, `trial_ends_at` on the space), not a Polar trial, because Polar trials need a card at
checkout and the owner wants no-card trials.

## The plans (owner's decisions, my numbers where marked)

All amounts in **USD**. All values live in a `plans` table editable on Platform admin; the numbers below are the
seed. "Pages" = pages read (detection + extraction + Extract tab), counted as today.

| Plan | Price / month | Seats | Pages / seat / cycle | Casper tokens / seat / Manila day |
|---|---|---|---|---|
| Trial | free, 30 days | 1 | 1,000 | 600,000 |
| Pro | $25 | 1 (owner only) | 2,000 | 600,000 |
| Max | $100 | 1 (owner only) | 10,000 | 3,000,000 (5× Pro) |
| Company | $22 per Pro seat, $90 per Max seat, min 2 seats | owner + staff | Pro or Max per seat | Pro or Max per seat |
| Custom | contact us | admin sets | admin sets | admin sets |

Owner decided: USD, Polar, Max = 10,000 pages, Casper Max = 5× Pro, trial = one month of Pro-level, no permanent
free plan, Pro = one person, Company priced per seat with each seat its own allowance, more plans can be added
(ladder like Claude's), Custom exists. **My calls:** prices ($25 / $100 / $22 / $90), trial pages 1,000, yearly =
2 months free ($250 / $1,000 / $220 / $900 per seat), page pack $5 for 500 pages, minimum 2 Company seats.

- **Cycle:** a paid space's page cycle runs from its Polar `current_period_start`; a yearly plan resets monthly on
  the day of its start (clamped to month end, as `compute/billing_schedule` already does). Trial cycle = the 30 days.
  Unused pages do not carry over. Casper stays daily (Manila midnight), as today.
- **Who a page counts against:** the uploader's seat (`aa_uploads.uploaded_by`, Extract runs' creator). Files that
  arrive by client email (`source="email"`) and anything with no person count against the owner's seat.
- **Running out:** uploads are refused at the limit with "You've used this month's pages. They refill on <date>, or
  buy a page pack." Page packs add pages to a **firm pool** used by any seat after its own allowance; pool pages never
  expire while the space is paid. Casper at 100% answers 429 with the reset time; warn at 80%.
- **Lapsed (trial over unpaid, payment failed past Polar's dunning, cancelled at period end):** the space is
  **read-only for new work that costs money**: no new pages read (upload, Extract, email attachments held as today's
  exhausted-budget path does) and no Casper. Everything else stays: open, edit, file, download, export. Data is never
  deleted.
- **What replaces today's peso billing:** plans replace the prepaid page-rate budget for enforcement.
  `page_rate` / `page_rate_tiers` / `budget` / `special_page_rate` stay in the schema but stop gating uploads once
  plans ship; the admin Page rate card is removed.
- **Existing firms (owner: real firms; their balances were granted, not paid):** on migration every existing firm
  goes on **Custom**, status `custom`, no end date, with Pro-level limits per seat (2,000 pages, 600k Casper tokens)
  and as many seats as it has members. The granted peso balance is not converted and gets no refund. The admin then
  sets each firm's limits on Platform admin → Plans, or moves it to a normal plan; a firm moved off Custom gets 30
  days on its old limits with an owner banner ("Your plan changes on <date>: choose a plan") before the new limits
  apply. **Custom is also an ongoing option** for any firm the admin chooses: admin-set seats, pages and Casper per
  seat, optional end date, no Polar subscription (billed outside the app), audited.

## Project 1: Spaces and invites

### Model

- **Space = firm.** The firm id stays the owner's user id (unchanged everywhere). A person owns at most one space
  (their own, id = their user id) and can be a member of any number of others.
- **`memberships`** (new, platform table): `id`, `firm_id` (FK users.id), `user_id` (FK users.id), `role`
  (`enterprise|manager|employee`), `access` (JSONB, moved from `users.access`: per-person access belongs to the membership), `suspended_with_firm`,
  `is_active`, `created_at`, `removed_at`. Unique live `(firm_id, user_id)`.
- **Migration** (idempotent backfill, `python -m app.services.memberships_backfill [--dry-run]`, also run from
  startup migrations like other backfills): one membership per existing user from `role` / `enterprise_id` /
  `access` / `is_active` / `suspended_with_firm`. Admin gets an `enterprise` membership of its own firm.
- `users.role` keeps only the platform meaning: `admin`, `unverified`, or a plain member value for compatibility.
  `users.enterprise_id` becomes **`default_firm_id`** semantics (the space opened at sign-in). Nothing may decide firm
  access from another user's `users.role`; firm roles come from memberships.

### Session and isolation

- JWT gains `ws` (firm id). Sign-in issues it for the default space: the company membership if any (owner's
  requirement: company by default), else the person's own space. `POST /api/auth/switch {firm_id}` checks a live
  membership and returns a new token. Tokens live in `sessionStorage` (per tab), so each tab has its own space.
- `get_current_user`: after loading the user, load the membership for `ws` (missing / removed / inactive → 403
  "You're no longer in this space", the frontend falls back to the default). Put the **effective** `role`,
  `enterprise_id`, `access` on the loaded `User` with `sqlalchemy.orm.attributes.set_committed_value` (not marked
  dirty, never flushed), so every existing route, `scope_for`, `EnterpriseContext`, features and access keep working
  unchanged on the caller.
- **RLS:** `bind_session_user(db, user_id, firm_id)` sets both `app.current_user_id` and `app.current_firm_id`
  (`SET LOCAL`, reapplied per transaction as today). `_FIRM_EXPR` becomes "the firm id from the GUC, only if
  `memberships` has a live row for (current user, that firm)". When `firm_id` is omitted it defaults to the user's
  own firm (user id): every background job that binds the owner keeps working untouched. Callers that bind a
  non-owner (`pipeline.py:157`, assistant actions) must pass the firm.
- `memberships` and `invites` are **platform tables without RLS**, like `users` and `auth_tokens` (a policy on
  `memberships` would recurse into the membership check `_FIRM_EXPR` makes). Every query on them filters by firm in
  the app; a wiring test fails on unfiltered queries in routers. (Plan-time decision: the tables are named
  `memberships` / `invites`, without the `aa_` prefix, because CLAUDE.md promises FORCE RLS on every `aa_*` table.)
- Admin read policies (`*_admin_read`) unchanged (they check `users.role = 'admin'`).
- **Everything that lists "the firm's people"** (Team page, assignees, handler pickers, work board people, task
  assignment, notifications fan-out, Casper `my_work`, `assistant` isolation script, mail sender checks if any) moves
  from `users.enterprise_id = firm` to live memberships of the firm. A grep for `enterprise_id ==` on `User` and
  `User.role ==` outside auth is the checklist; `tests/` gets a wiring test that fails on new ones in routers.
- Firm suspension (`suspended_with_firm`) and per-person disable move to the membership; the platform disable
  (`platform_disabled_at`) stays on the user and blocks every space.
- **Isolation check:** extend `scripts/extract_isolation_check` style: `python -m scripts.spaces_isolation_check`
  (dev + local DB only) makes person P (employee of firm A, owner of space P), checks P's A-token can't read P's
  space and vice versa, a removed membership's token is refused at once, and a forged `ws` is refused. Run it against
  a NOBYPASSRLS role.

### Invites

- Replace `POST /api/team/members` (attach an existing unverified signup) with **invites**. `invites` (platform table): `firm_id`,
  `email` (normalized), `role` (`manager|employee`), `token_hash` (SHA-256 of a 256-bit token, as
  `auth_tokens`), `invited_by`, `expires_at` (7 days), `accepted_at`, `revoked_at`, `accepted_user_id`.
- Owner invites anyone; a manager invites employees only (same rule as access today). Sent through
  `email_service` (`EMAIL_PROVIDER`): "<Owner> invited you to <Firm> on AutoAccounting" + link `/invite?token=`.
  Resend = new token, old one cancelled. Rate limit: 50 invites / firm / day, 3 per address per hour (reuse
  `email_address_limiter` style). The answer never reveals whether the address has an account.
- Accepting: the link page shows the firm and asks the person to sign in or sign up (Google or email + password).
  **The signed-in account's verified email must equal the invited email** (else "This invite is for a••••@x.com.
  Sign in with that address."); the owner picks which address to invite (work or personal). On accept: membership
  created, invite marked accepted, audit `team_member` / `create`, token switched to that space.
- Accepting needs a free seat once plans ship (project 2); before that, unlimited.
- Removing a member = `removed_at` on the membership (their account and own space untouched). Leaving a space:
  the person can leave any space they don't own.
- Pending invites listed on Team (resend, revoke). Audit entity `team_invite` (map in `ENTITY_AREA`,
  `AuditTrail.tsx` labels).

### Own space

- Until project 2 ships, self-serve own spaces are off (`SELF_SERVE_SPACES=false`): a free, unlimited firm for
  anyone would undercut the plans. The admin's "Make firm" still creates one. With it on:
- A person without an own space sees "Start your own space" in the account menu → creates the owner membership of
  firm id = their user id + `aa_firm_settings` row, and starts their trial if eligible (project 2).
- New sign-ups with no invite land on "Start your free trial" (replaces `/pending`; "Make firm" on Platform admin
  stays for the admin to create one by hand).

### UI

- Account menu (Sidebar avatar): current space name + badge (Company / Personal), list of spaces with a check on the
  current one, "Start your own space", "Usage", sign out. Switching reloads the app shell in that space.
- Team page: Invite (email, role, seat level), pending invites, members with seat level.
- Keep `data-tour` stops visible (Team tour).

## Project 2: Plans and limits

### Data

- **`plans`** (platform table, no RLS, admin-edited): `key` (`trial|pro|max|company|custom-<firm>`), `name`, `kind`
  (`personal|seats`), `price_month_cents`, `price_year_cents`, `seat_levels` (JSON: `{pro: {pages, casper_tokens,
  price_month_cents, price_year_cents}, max: {...}}`), `pages`, `casper_tokens`, `min_seats`, `max_seats`,
  `polar_product_ids` (JSON by interval / seat level), `public` (shown on pricing), `sort`, `archived_at`.
- **`aa_subscriptions`** (one per space, firm-scoped RLS + admin read policy): `enterprise_id`, `plan_key`, `status`
  (`trial|active|past_due|canceled|lapsed|custom|legacy`), `trial_ends_at`, `cycle_anchor`, `current_period_start`,
  `current_period_end`, `cancel_at_period_end`, `seats` (JSON by level, from Polar), `polar_customer_id`,
  `polar_subscription_ids` (JSON), `custom_limits` (JSON, Custom only), `updated_from_event_at`.
- `memberships.seat_level` (`pro|max`) is added in this project.
- **`aa_page_usage`**: `enterprise_id`, `user_id` (seat), `cycle_start`, `pages` (+ `pending`), unique per
  (firm, user, cycle). **`aa_page_pool`**: firm's pack balance (pages) + ledger rows (`order_id` unique).
- **`trial_claims`** (platform, no RLS): `normalized_email` unique, `user_id`, `ip_hash`, `created_at`.

### Enforcement

- One function, `plans.page_allowance(db, firm, user) -> (limit, used, pending, pool, resets_at, state)`, replaces
  the plan side of `usage_service.assert_pending_page_budget` / `upload_budget_refusal` / `charge_for_pages`. It
  keeps today's reservation semantics (pending unread pages count, uploads and Extract share one pending set,
  refusal before work starts) and today's row lock order. Debits seat first, then pool.
- Casper: `assistant_user_daily_tokens` becomes the seat's `casper_tokens`; the firm cap becomes the sum of the
  firm's seats; the platform cap stays. `GET /assistant/info` returns `used_pct` and `resets_at`.
- Seats: Pro / Max / Trial = 1 member (the owner). Inviting on those plans says "Upgrade to Company to add people".
  On Company, an invite needs a free seat of the chosen level (live memberships + pending invites ≤ seats); if none,
  the owner is offered "Add a seat ($22/mo, prorated)" (project 3). Downgrading below the member count is refused
  until members are removed.
- Lapsed / trial over: see "Lapsed" above. Gate in the same function (uploads, Extract runs, email attachments
  held with reason `plan_inactive`, Casper 402-style message "Your trial has ended. Choose a plan to keep reading
  documents."). The books, filings and downloads never check the plan.

### Trial anti-spam (owner's requirement: verified email)

- Starting a trial needs `email_verified_at` (password accounts already can't sign in without it; Google accounts
  are verified by Google). No OTP added: the verify link already proves the inbox.
- One trial per person: `trial_claims.normalized_email` (lowercase; for gmail.com / googlemail.com drop dots and
  `+tag`; for all domains drop `+tag`). A person's second space never gets a second trial.
- Disposable domains refused for trials (a vendored list file in `backend/app/data/`, updatable; refusal says "Use
  a work or personal email to start a trial").
- At most 3 trials per client IP per day (`edge.client_ip`, hashed in `trial_claims.ip_hash`).
- Admin can extend a trial or grant one by hand.

### UI

- **Usage page** (account menu → Usage) and a compact meter in the account menu, Claude style:
  `Pages this cycle ████░░ 61% · Resets Jan 4`, `Casper today ██░░░ 34% · Resets at 12:00 AM`, page-pack pool
  if any. Company owners/managers also see each seat's two bars.
- Casper dock shows the bar when ≥ 80%, and the reset time at 100%.
- Plan banner: "Trial: 12 days left · Choose a plan" (owner only); lapsed banner for everyone in the space.
- **Plans page** (`/accounting/plans`, owner): current plan, seat counts, Upgrade / Change / Manage billing.
- **Homepage pricing section** (`public/index.html`): Pro, Max, Company, Custom cards; "Start free trial" CTAs to
  `/login?embed=1&trial=1`; no subhead under the section heading (copy rule); FAQ JSON-LD + `llms.txt` kept in step;
  `npm run version-assets`.
- **Platform admin → Plans:** edit plans and seat levels, see each firm's plan / status / usage, set a Custom plan,
  extend a trial, grant pool pages. All audited.

## Project 3: Polar

- Env: `POLAR_ACCESS_TOKEN`, `POLAR_WEBHOOK_SECRET`, `POLAR_SERVER` (`sandbox|production`), Secret Manager
  `AA_POLAR_*`. Empty token = Plans page shows "Billing isn't set up yet", trials still work.
- Polar products (created in the Polar dashboard; ids stored on `plans.polar_product_ids`): Pro month / year, Max
  month / year, Company Pro seat (seat-based) month / year, Company Max seat (seat-based) month / year, Page pack
  (one-time).
- **Checkout:** `POST /api/billing/checkout {plan, interval, seats}` (owner only) creates a Polar checkout session
  with `external_customer_id` = firm id and metadata `{firm_id, plan_key}`, success URL back to the Plans page.
- **Webhook:** `POST /api/polar/webhook` (outside `/api/accounting`, no feature gate; abuse middleware lets it
  through only with a valid Standard Webhooks signature; body cap 1 MiB). Verifies the signature, stores the event id
  (idempotent: `polar_events` unique id), and applies `subscription.created|updated|active|canceled|uncanceled|
  revoked` and `order.paid` (page packs) to `aa_subscriptions` / `aa_page_pool`. Out-of-order events: apply only if
  the event's `modified_at` is newer than `updated_from_event_at`; for safety, re-fetch the subscription from the
  Polar API and apply that state rather than trusting the payload alone. Answers 2xx once stored; 5xx only on real
  failure (Polar retries).
- **Seats:** the app owns who sits in a seat (memberships); Polar only holds the count. Adding a seat = Polar API
  subscription update (seats + 1, prorated) from the invite flow; removing a seat is an explicit owner action. Do not
  use Polar's seat-claim emails (our invites do that). Mixed Pro + Max seats = two seat subscriptions on one Polar
  customer.
- **Manage billing:** a Polar customer-portal session link (cards, invoices, cancel).
- **Payout check (owner, before go-live):** Polar pays out via Stripe Connect Express; confirm the Philippines is in
  the payout country list during Polar onboarding. If not, project 3 needs another provider; projects 1–2 stand.
- Audit: `subscription` entity (system events from webhooks, owner actions from routes).

## Constraints that apply throughout

- RLS + explicit `enterprise_id` filters on every new aa_* table; new aa_* tables in `rls._FIRM_TABLES` and
  `schema.py`; platform tables (`plans`, `trial_claims`, `polar_events`) have no firm data.
- New routes under `/api/accounting` / `/api/team` go in `features.ROUTES` or `ALWAYS_ON`.
- Transaction pooler: no session state, no advisory locks (row locks only, under `assignment.lock_firm` order).
- Every change audited before commit.
- New dependency (Polar SDK or `standardwebhooks`) added to `pyproject.toml` and pinned in `constraints.txt`; or
  plain `httpx` + a hand-written signature check.
- Logs carry ids and counts, never emails or card details.
- Update CLAUDE.md (gotchas for spaces, plans, Polar), `PRODUCT.md` (pricing decided), `.env.example`, deploy README.

## Left to the builder

Exact table / column names beyond those above; the disposable-domain list source; wording of banners; whether the
Usage page is its own route or a dialog; the Polar SDK vs raw HTTP; phase boundaries inside each project.
