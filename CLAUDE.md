# AutoAccounting: Claude Code Guide

AI back office for Philippine accounting firms: drop client receipts/invoices/2307s/payroll → Gemini extracts and sorts them into a per-firm company databank, filed Company → Year → Quarter → BIR returns (2550-Q, 2551-Q, 1701-Q/1702-Q, 0619-E, 1601-EQ/C, annual 1701/1701-A/1702-RT, 1604-C alphalist + 2316s, outgoing 2307s) as filled PDFs + versioned XLSX, and BIR loose-leaf books of accounts (journals, GL, TB, closing entries, financial statements, month close). Multi-tenant: `admin` = platform owner, `enterprise` = firm owner, `manager`, `employee`, `unverified`. Auth is **Google SSO or email + password** (Argon2id).

Extracted from the SnagStock repo's `AutoAccounting` branch (2026-10-15). The branch there is kept as history; this repo is now the source of truth.

## Repo layout

The **static marketing site** lives in `frontend/public/` (`index.html`, `styles.css`, `app.js`, `assets/`; product notes in root `PRODUCT.md`): plain HTML/CSS/JS with no build step. `next.config.ts` serves it at `/` (a rewrite; the old `/homepage` redirects there permanently), so it is the app's default page. Every AutoAccounting logo and sign-out lead to `/` (`HOMEPAGE` in `lib/roles.ts`; use a plain `<a>`, not `next/link`, since it isn't a Next route). "Log in" / "Sign up now" open `/login?embed=1` in a `<dialog>` pop-up over the homepage (`public/app.js`; the links still go to `/login` without JS or in a new tab); the "Book a demo" CTAs open an email to the contact address (no booking tool yet). Copy rule: no subheads under section headings; if one is unavoidable, one sentence. SEO: the site URL is written into `index.html` (canonical, Open Graph, JSON-LD), `robots.txt`, `sitemap.xml` and `llms.txt` in `public/`; change all of them together when the domain changes, and keep the FAQ JSON-LD in step with the visible FAQ. Signed-in app pages are `noindex` (root `layout.tsx` metadata). Changes to `next.config.ts` need `docker compose restart frontend`. `styles.css` / `app.js` links carry `?v=<content hash>` (set by `frontend/scripts/version-assets.mjs`,
run as `prebuild`): Cloudflare lets browsers keep them 4 hours, so an untagged change would reach visitors late. Run
`npm run version-assets` after editing them locally and commit the updated pages.

```
backend/app/
  main.py               # FastAPI app, middleware, routers (auth, team, admin, accounting)
  startup_migrations.py # create_all → aa_* additive columns → RLS (idempotent, runs in lifespan)
  config.py             # pydantic-settings, validate_secrets_at_startup()
  database.py           # async engine; pooler auto-detect (6543 = transaction) + SSL context
  dependencies.py       # get_db, get_current_user (binds RLS user), role guards, EnterpriseContext
  auth/                 # jwt.py (HS256, 8h), security.py (in-memory RateLimiters)
  forms/                # BIR comb-cell overlay layouts (overlay.py + bir*_layout.py) + templates/*.pdf
  models/               # user, membership (memberships, invites), api_usage, accounting (all aa_* tables)
  routers/              # auth, spaces (switcher), invites (invitee side), team (firm staff + invites), admin (platform owner), accounting*.py
  services/
    accounting/         # bank_statement (parse + tie-out), bank_match (matcher, rules), bank_report_pdf,
                        # books/bank.py (store/rematch/reconcile glue), compute/bank_books + bank_reconcile;
                        # contacts (customer/supplier master), books/subledger.py + compute/subledger
                        # (A/R, A/P open items, aging, 2307s), subledger_report (aging XLSX/PDF, statement);
                        # work.py (work board loader) + compute/work, health, notifications, tasks;
                        # reports.py (live report loader) + compute/reports, report_export (XLSX/PDF),
                        # report_pack (management pack PDF + DOCX via zipfile);
                        # pipeline, extraction, matching, classify, periods, tree, storage, pdf_*,
                        # render_xlsx, filing, rls, schema; compute/ (tax engine); books/;
                        # extract/ (Extract tab: spec, checks, guard, prompts, builder, runner, export)
    gemini_service.py   # rate limiters + prompt cache + _call_gemini + PDF page rendering
    usage_service.py    # monthly page counts (admin stats); page limits per seat: services/plans/allowance.py
    form_filler_service.py  # BIR 2307 PDF fill (outgoing 2307s)
    file_service.py, spreadsheet_safe.py, atc_codes.py, budget_service.py, auth_service.py
  ocr/__init__.py       # clean_tin/date/amount/text/atc/zip
backend/tests/          # pure-logic + router-isolation tests (no DB, no Gemini)

frontend/src/
  app/{login,pending,accounting,accounting/companies,accounting/work,accounting/extract,team,admin}/page.tsx
  app/providers.tsx     # Theme + Auth + AuthGate (role routing from lib/roles.ts)
  components/accounting/  # all accounting UI panels
  components/work/      # work board pieces: CompanyHealth, TaskList/TaskForm, NotificationBell, FirmSettingsCard
  components/layout/    # Sidebar, AppFlow (shared page background)
  lib/{api,auth,roles,accounting-api,accounting-format}.ts(x)
  types/{index,accounting}.ts
  middleware.ts         # per-request nonce CSP

docs/superpowers/{specs,plans}/  # design specs + phase plans (written while in SnagStock)
```

## Commands

```bash
cp .env.example .env            # fill GEMINI_API_KEY, NEXT_PUBLIC_GOOGLE_CLIENT_ID, BOOTSTRAP_ADMIN_EMAIL
docker compose up --build -d    # db :5433, backend :8001, frontend :3001
docker compose logs -f backend

# Backend tests + lint (inside the container; no local pip)
docker compose exec backend python -m pytest -q
docker compose exec backend ruff check app --select F,E9

# Frontend
cd frontend && npm install && npm run lint && npx tsc --noEmit && npm run build
```

Backend images install with `-c backend/constraints.txt` (exact versions of the last good prod image), so an
upstream release can't change prod between builds; add a new dependency to `pyproject.toml` *and* pin it there.
Anything the app imports directly must be a main dependency, never only a dev extra or a transitive one.

Both `backend/` and `frontend/` are bind-mounted and hot-reload (frontend uses `WATCHPACK_POLLING`; `node_modules`/`.next` stay in anonymous volumes). Rebuild only after dependency changes (`docker compose up --build -d --renew-anon-volumes`) or `.env` changes (`--force-recreate`).

## First run

1. Set `BOOTSTRAP_ADMIN_EMAIL` and sign in with that Google account. It becomes the platform admin, but only while no admin exists.
2. Other people sign in once (they land on `/pending` as unverified). On **Platform admin**, click "Make firm" to turn someone into a firm owner.
3. The firm owner invites staff by email on **Team** (they accept the emailed link; an owner can also invite managers, a manager only employees) and promotes managers there.
4. **Without Google set up:** with `ENVIRONMENT=development` and `ENABLE_DEV_LOGIN=true`, `/login` shows a stand-in "Sign in with Google" button that signs straight in as the platform admin (creating one on a fresh DB) via `POST /api/auth/dev-login`. It disappears once `NEXT_PUBLIC_GOOGLE_CLIENT_ID` is set, and the backend refuses to start with `ENABLE_DEV_LOGIN` outside development.
5. Every firm space is on a plan (see Plans and Polar): existing firms start on Custom (2,000 pages, no end), new ones on a 30-day trial (only with `SELF_SERVE_SPACES=true`; Platform admin "Make firm" always starts one). Reading pages stops when a trial or plan ends. With no `POLAR_ACCESS_TOKEN` the Plans page says "Billing isn't set up yet" and trials still work. The old page rate / budget no longer gate anything.

## Env vars

Required in production: `GEMINI_API_KEY`, `JWT_SECRET` (≥32 chars), `GOOGLE_CLIENT_ID`; insecure defaults fail startup. Also: `DATABASE_URL`, `ENVIRONMENT`, `FRONTEND_URL` (comma-separated CORS origins), `ACCOUNTING_GEMINI_MODEL`, `ACCOUNTING_GEMINI_THINKING_LEVEL`, `ASSISTANT_LLM_PROVIDER` (`ollama` default, or `openai`),
`ASSISTANT_LLM_BASE_URL` (`http://host.docker.internal:11434`, no `/v1` for native Ollama),
`ASSISTANT_LLM_MODEL` (`qwen3:4b-instruct`), `ASSISTANT_LLM_API_KEY` (empty locally, Bearer key when set),
`ASSISTANT_LLM_THINK` (false, reasoning always hidden), `ASSISTANT_LLM_KEEP_ALIVE` (`30m`),
`ASSISTANT_LLM_NUM_CTX` (16384), `ASSISTANT_LLM_MAX_OUTPUT_TOKENS` (1024),
`ASSISTANT_LLM_TIMEOUT_SECONDS` (90 per call, fixed 5-second connect timeout), `ASSISTANT_TURN_SECONDS` (180),
`ASSISTANT_MAX_STEPS` (5), `ASSISTANT_MAX_CALLS_PER_STEP` (3), `ASSISTANT_OBSERVATION_CHARS` (6000),
`ASSISTANT_CONTEXT_CHARS` (48000 tool-message budget, recent/repeated results protected),
`ASSISTANT_FIRM_DAILY_TOKENS` (3000000), `ASSISTANT_USER_DAILY_TOKENS` (600000),
`ASSISTANT_PLATFORM_DAILY_TOKENS` (20000000 per instance; all caps reset at Manila midnight, 0 disables),
`ASSISTANT_HISTORY_TURNS` (12 messages), `ASSISTANT_HISTORY_CHARS` (800 per message),
`ASSISTANT_HISTORY_BUDGET_CHARS` (4000 total), `EMAIL_PROVIDER` ("" off, "console" dev, "ses"), `EMAIL_FROM`, `AWS_REGION`, `AWS_ACCESS_KEY_ID`, `AWS_SECRET_ACCESS_KEY`, `ASSISTANT_ANSWER_CHARS` (4000, truncated with `…`), `POLAR_ACCESS_TOKEN` (empty or `unset` = "Billing isn't set up yet"; Secret Manager `AA_POLAR_ACCESS_TOKEN`), `POLAR_WEBHOOK_SECRET` (empty or `unset` = the webhook answers 503; `AA_POLAR_WEBHOOK_SECRET`), `POLAR_SERVER` (`sandbox` default | `production`), `POLAR_SANDBOX_FIRMS` (comma-separated firm ids; only with `ENVIRONMENT=production` + `POLAR_SERVER=sandbox`: the only firms that may use billing, everyone else gets "Billing isn't set up yet" and webhook events recorded `sandbox_not_allowed`; clear it for production), `INBOUND_SECRET` (>= 32 chars; the Worker's shared secret for inbound mail and the billing tick, empty = both routes 503; Secret Manager `AA_INBOUND_SECRET`), `MAIL_DOMAIN` (`autoaccounting.ph`, where firm addresses live), `MAIL_AUTHSERV_ID` (`mx.cloudflare.net`, the authserv-id of the `Authentication-Results` we trust for DMARC; verify with a test email, see `deploy/README.md`), (Pay Now links use the first `FRONTEND_URL` origin), `EXTRACT_BUILDER_MODEL` (empty = the reader model), `EXTRACT_BUILDER_THINKING` (`high`), `EXTRACT_BUILDER_TIMEOUT_SECONDS` (300), `ACCOUNTING_DIR`, `MAX_FILE_SIZE_MB` (50), `MAX_BATCH_SIZE` (200), `MAX_PDF_PAGES` (500, checked at upload and before extraction), `BOOTSTRAP_ADMIN_EMAIL`, `ENABLE_DEV_LOGIN`, `JWT_SECRET_PREVIOUS`, `DATABASE_SSL_MODE`, `DATABASE_SSL_ROOT_CERT`, `DATABASE_POOLER`, Gemini rate-limit knobs. Frontend: `NEXT_PUBLIC_API_URL`, `NEXT_PUBLIC_GOOGLE_CLIENT_ID`.

Multipart bodies are capped at the smaller of the configured batch capacity and 256 MiB, plus 64 KiB per file and
1 MiB for headers/fields on batch uploads only; other bodies default to 1 MiB, with route-specific caps of 5 MiB + 64 KiB for avatars, 6/11 MiB for books/payroll imports, 2 MiB for assistant history, 4 MiB for form edits/previews and 25 MiB for bulk certificate edits; limits count received bytes regardless of Content-Length. A route allowance above 1 MiB applies only to requests carrying a signature-valid bearer token (`main._bearer_ok`); anonymous bodies get 1 MiB. The per-user request limiter runs on the token's `sub` before the user lookup.

## Gotchas

- **Legacy account disables:** run `python -m app.services.platform_disabled_backfill [--dry-run]` once after deployment; it preserves proven firm-only suspensions and restricts ambiguous legacy disables until platform review (idempotent, system-audited).
- **aa_* tables have FORCE RLS** keyed on `app.current_user_id` → the user's firm. Every DB session that touches them must `bind_session_user` (`get_current_user` does it; background jobs like `pipeline.run_extraction` do it themselves). The app's DB role must be **NOBYPASSRLS** or RLS silently does nothing.
- **Firm scope:** every accounting row carries `enterprise_id` = the firm owner's user id (`routers/accounting_scope.scope_for`). Always filter by it, even with RLS on.
- **Upload compression:** `storage.stream_upload` compresses every accepted file before it is kept
  (`services/accounting/compress.py`: photos ≤ 2400 px JPEG q80, PDF images > 240 dpi resampled to 200, fonts subset).
  The stored `sha256` is the **original** upload's (duplicate drops still match); `file_size`, `stored_path` and
  `file_type` are the kept copy's (a PNG may become a JPG). Signed / encrypted PDFs are kept byte-for-byte. The PDF
  rewrite runs in a memory-capped subprocess on `PDF_POOL` (up to `compress.PDF_WORKERS`, 3). Compression and
  rendering share `pdf_budget.PDF_CHILD_SLOTS`: at most 3 children × 768 MiB, leaving 1792 MiB of the 4 GiB
  instance for the parent and buffers. Background work waits; the page viewer can return 503 when full. Past
  `storage.PDF_QUEUE_MAX` waiting, a PDF is kept as uploaded. JPEG photos are shrunk in the browser first
  (`lib/photo-shrink.ts`, same 2400 px / q80) and flagged `shrunk` per file; the server then skips its own JPEG pass.
  Never key duplicates on a browser-supplied hash (a firm member could pre-claim one and get a later real file
  discarded): a browser-shrunk photo's `sha256` is the received file's (same browser → same bytes). Files stored before 2026-10-19: `python -m
  app.services.accounting.compress_backfill [--dry-run]` (per firm under RLS, re-runnable).
  The page viewer's images (`GET /files/{id}/pages/{n}`) have blank margins trimmed (`page_trim.py`; PDF pages are
  re-rendered from the clip, sharper); bump `v` in `accountingApi.pageImage` when that rendering changes (browser cache).
- **Storage:** documents go to `ACCOUNTING_DIR` (falls back to `backend/uploads/` in dev, gitignored). Tax records must be kept ≥5 years, so prod needs a long-retention volume. In production the upload endpoint returns 503 until `ACCOUNTING_DIR` is set.
- **Schema changes:** add aa_* columns to the model *and* `services/accounting/schema.py` (for existing DBs). Destructive changes go in `alembic/` (empty so far; `start.sh` runs `alembic upgrade head`).
- **Transaction pooler (port 6543):** statement caches are off. No session state across transactions (`SET LOCAL`/`set_config(..., true)` only), no advisory locks, temp tables or LISTEN/NOTIFY.
- **CORS middleware must be added LAST** in `main.py` so it wraps everything and answers preflight.
- **Abuse middleware** blocks empty User-Agent always and bot UAs (`curl`, `python-requests`…) in prod; skips `/api/health` + `OPTIONS`.
- **Client IP / Cloudflare:** prod sits behind the Cloudflare Worker `aa-edge` (`deploy/cloudflare/`, details in
  `deploy/README.md`). Use `app/edge.client_ip` for any per-IP logic: it trusts the Worker's `X-AA-Client-IP` only with
  the origin secret, else the last `X-Forwarded-For` entry (the first is client-forged). The lock (403 without
  `X-AA-Origin`, except `/api/health`) is `ORIGIN_LOCK=true` on the backend and `ORIGIN_SECRET` on the frontend.
- **In-memory rate limiters** are per instance; N instances ≈ N× the limit.
- **Bank statements:** `kind == "statement"` docs stay category `support`; their lines live in `aa_bank_statements` / `aa_bank_lines` (stored by `books/bank.store_statement` in the pipeline, then `bank.rematch`). A line only posts when `match_status` is `matched` (auto: one strong candidate, partial with payee + number, or a cash-deposit transfer) or `confirmed`, and its statement has an `account_code` (resolved by the last 4 digits of `aa_accounts.bank_account_no`). A document match **replaces** the doc's `paid_on` payment (`compute/bank_books.apply_bank_lines`); never add another payment path for bank-matched docs. Amount alone never auto-links. Anything that changes a line must `void_reconciliations` + `rematch` + `touch_books`. No route or job runs an unrestricted `bank.rematch(db, company)`: after a change use `deletion.safe_line_ids`; for new lines/documents (pipeline, statement first assignment, open-item import, manual Rematch) use `deletion.rematchable_line_ids` (safe lines + lines that post nothing yet). Line confirm/reject/exclude refuse lines in closed/filed/reconciled history (`_guard_line`), and a confirm can't take a document a retained line already pays. Lines keep the file page they are printed on (`aa_bank_lines.page`, via `bank_statement.file_page`; None for
  older extractions). Closing a month with unreconciled statement lines needs `override_reason` (409 `bank_unreconciled:` otherwise). `aa_companies.review_flags.opening_balance_missing` is refreshed by `bank.refresh_opening_flag`.
- **Audit log:** every router that changes firm data calls `services/accounting/audit.record(db, ent=, company_id=, user=, entity=, entity_id=, action=, before=, after=, reason=, label=)` before its commit (snapshot the row with `audit.snapshot(row, fields)` before mutating; only changed fields are stored, a no-op writes nothing; pass `before=None` for creates, `after=None` for deletes). New entities go in `audit.ENTITIES` and `ENTITY_LABELS`/`ACTION_LABELS` in `components/accounting/AuditTrail.tsx`. `aa_audit_events` is append-only (RLS has SELECT + INSERT policies only). Read via `GET /api/accounting/audit-events`, which hides entities whose area the person is refused (`accounting_audit.ENTITY_AREA`; map a new entity there). The dev DB role is a superuser, so RLS is not enforced locally; test policies with a NOBYPASSRLS role.
- **Review reasons:** set `needs_review` with `review_rules.needs_review_for(reasons)`, never `bool(reasons)`: soft reasons (`payment_unverified`) show but don't queue or block close. Per-reason details go in `aa_documents.review_notes`. Payment flags (`payment_source_unknown`, `payment_unverified`) are cleared by `review_rules.sync_payment_flags(docs, paid_ids)` (called from `relink_receipts`); bank matching passes its matched document ids as `paid_ids`. A VAT mismatch claims 12% and posts the excess to `vat_difference` (1310); documents stored before that rule are
  switched by `books/vat_backfill.backfill_vat_difference` (run from `load_periods`, idempotent, audited as a system
  event), except in filed quarters, which keep the disallowed VAT and get `review_notes.vat_math_mismatch.legacy`.
  Supplier invoices / receipts get `receipt_incomplete` (`review_rules.receipt_problems`: no seller name / TIN /
  address / serial number, or a non-BIR paper like an acknowledgement receipt; government ORs need only a number),
  with `review_notes.receipt_incomplete = {missing, not_bir}`; `sync_receipt_flag` re-checks it on every document
  PATCH. Documents stored before 2026-10-19: `python -m app.services.accounting.books.receipt_flags [--dry-run]`.
- **Work board (`routers/accounting_work.py`, `accounting_tasks.py`):** filings owed, their due dates and status are
  derived on read (`compute/work.obligations` reuses `engine.expected_forms`, `annual_form`, `due_dates`); only the
  assignee (`assigned_auto` marks automatic choices), a status override and a board "filed" date live in
  `aa_work_items`. Client `handler_id` wins auto assignment; `aa_firm_settings.auto_assign` defaults on.
  `POST /work/auto-assign` assigns unassigned open tasks/filings in the bounded board window (optionally one client),
  under a firm row lock; manual assignees are preserved. Tasks keep `completed_by`/`completed_at` until reopened.
  `GET /work/history` lists task/board/version completions and person summaries (employees see their own); unknown
  filing actors stay unknown. Backfill existing task actors with `python -m
  app.services.accounting.books.task_completed_by [--dry-run]`. A board filing does **not** post a
  payment or credit the annual return (only "Mark filed" on a version does). Notifications are derived on read
  (`compute/notifications.build`, incl. recurring entries due); `aa_notification_states` only keeps read / dismissed
  per person and key, and keys carry the count or date so a changed situation reappears. The board loads only the
  fiscal years in `compute/work.year_bounds(start, end)`. `aa_firm_settings.approve_before_close` gates every
  "filed" route through `accounting_scope.require_filing_rights`; add it to any new route that marks a return
  filed. Firm-level audit events (settings, tasks without a company) have `company_id` NULL.
- **Subledgers (A/R, A/P):** `aa_contacts` is synced from documents on read (`books/subledger.load_subledger`), keyed
  by TIN else normalized name; merges follow `merged_into_id` (`contacts.resolve`). Open items use the books' own
  payments (`document_payments` + `apply_bank_lines`), so add new payment sources there, not in the subledger.
  Default account / ATC per supplier live only in `aa_supplier_rules`. Contact edits / merges must call `audit.record`.
  Resolve payment amounts with `compute/subledger.payment_amounts` (as the books do: a write-off never shrinks a later
  open-ended payment, so money received after a write-off is a credit on the customer + a health issue, never an
  auto recovery JE). The live aging ends with a tie to the books' control (`control_tie`): CWT still in A/R and
  counter-paid documents are by-design differences.
- **Live reports (`routers/accounting_reports.py`):** every report is reshaped from `books.bank.book_entries` by pure
  `compute/reports.py` (accrual only). Closing entries (`close:*`, `fix:close:*`) are left out; earlier fiscal years'
  P&L shows as "Prior years' earnings not yet closed". Report windows go through `reports.check_window` (2000-01-01 to
  the end of next fiscal year, ≤ 10 years); keep any new report route behind it, since the engine's work grows with
  the date. An engine `ValueError` becomes an Invalid Journal Transactions row and a 409 elsewhere. Drill-down maps
  entry ids to sources in `compute/reports.entry_ref`; add a branch there when the engine gets a new id prefix.
  Adjusting entries = JEs with `is_adjusting` + `depreciation` / `inventory` sources. The management pack is saved
  in the quarter's output folder; latest paths on `aa_periods.pack_files`, notes in `pack_notes`.
- **Spreadsheet output:** run every untrusted cell through `spreadsheet_safe.csv_safe` (formula injection).
- **Reclassify / locks / templates (QBO 07):** reclassify (`routers/accounting_reclassify.py`, pure
  `compute/reclassify.py`) only changes classification (a document's `gl_account_code` / `ewt_atc`, typed JE line
  accounts), never generated postings; closed months correct themselves through `book_close.apply_closes`.
  `aa_accounts.locked` blocks new postings by people (400 via `books.chart.locked_message`) and extraction (review
  reason `account_locked`); engine-only system accounts can't be locked. Chart templates: built-ins in
  `books/templates.py`, firm ones in `aa_coa_templates`; `coa_template` on company create.
- **Imports (QBO 08):** `routers/accounting_imports.py` (stateless preview → confirm; the confirm re-parses the file),
  pure `importing.py` (amounts, date detection, fuzzy account match) + `import_rows.py` (TB / open items / JE
  builders); sheets read by `payroll_import.parse_sheet`. The opening TB writes the single `kind="opening"` JE; imported
  JEs go through `accounting_books.entry_problem` (shared with the JE form). Opening open items live in
  `aa_opening_items` and enter the engine via `opening_items.opening_doc_line` (dated the day before `books_start`,
  so only their payments post; never give them a document entry or the opening A/R / A/P doubles); anything that
  loads documents for open items / payments (loader, subledger, bank candidates) must add them too.
  **Undo:** every confirm writes an `aa_import_batches` row and tags what it wrote with `import_batch_id` (JEs, opening
  items); `written` keeps each row's `import_undo.fingerprint`, and the opening TB batch keeps the opening entry it
  replaced in `restore` (`{"opening": null}` if none). `POST /import-batches/{id}/undo` (managers) soft-deletes the
  batch's rows or restores the prior opening entry under the company row lock, refusing (409, `import_undo.undo_problem`)
  for closed months, filed quarters / annual returns, live bank reconciliations, confirmed bank matches, payments,
  write-offs and edits. A new import kind, or anything else that writes rows from an import, must tag them and keep
  fingerprints; a new way for later work to depend on imported rows needs a guard in `UndoFacts`. Imports before
  2026-10-19 have no batch and can't be undone.
- **Document reader** (`services/accounting/gemini.call_gemini_raw`, the one funnel for detection + extraction):
  `ACCOUNTING_READER=qwen` (prod) sends images / PDF pages rendered to JPEG (150 dpi, "Page N:" labels) to
  `ACCOUNTING_READER_MODEL` (`qwen/qwen3.7-flash`, OpenRouter `provider.sort=throughput` + `data_collection: deny` (Casper too; `zdr` leaves no
  host for this model), reasoning off, JSON mode; page images capped at 3 MP) via
  `services/accounting/qwen_reader.py`, reusing the assistant's base URL / key; PDFs go 2 pages a call, 8 calls per
  file at once (`pages_per_chunk` / `chunks_at_once`), Gemini 10 pages × 3. Any service failure (quota, outage,
  credits) raises `ReaderUnavailable`: detection groups those files as `reader_down` ("our reader is unavailable",
  not "couldn't read a company"), and extraction stores `pipeline.READER_DOWN_MESSAGE` instead of the provider error.
  Upload review: the dialog's × cancels the drop (all files skipped, nothing filed); "Decide later" keeps it waiting.
- **Company detection** (`pipeline.run_detection`, pure `matching.file_options` / `is_ambiguous`): a PDF's first page
  and one random later page (`sample_pages`) are read side by side; only the first page's failure fails the file.
  Every party on those pages becomes an option (databank company by TIN / name, else "new"), deduped, max 4, the
  party on the most pages first. A file is `choose` (no suggestion, Confirm stays off until a pick) when both parties
  are clients, the pages point at different clients, the suggested client isn't on every page read while another
  party is (a supplier's sales invoices to several customers), or the only match is by name. Groups carry `options`
  (router drops options whose company left the firm); the dialog shows them as cards, a "new" card opens the
  company form prefilled.
- **PDF templates** are calibrated comb-cell layouts (`forms/overlay.py`); re-calibrate when BIR revises a form.
- **Global search** (`routers/accounting_search.py`, parser `services/accounting/search.py`): one firm-scoped SELECT per group; add a new searchable table there (and its index to `schema.search_index_statements`, pg_trgm GIN only when the extension exists). Results open through `lib/search-nav.ts`: `/accounting?company=&view=&year=&quarter=&account=&month=&contact=&doc=` is parsed by `parseTarget` (UUIDs via `safeId`, shapes checked); on `/accounting` it's the `aa:open-target` event instead of a reload. The palette (`components/search/SearchPalette.tsx`, "/" or Cmd/Ctrl-K) lives in the Sidebar.
- **Recurring entries / write-offs / checklists** (`routers/accounting_recurring.py`, `accounting_writeoff.py`, `accounting_checklists.py`; pure logic in `compute/recurring.py`, `writeoff.py`, `checklists.py`): recurring templates never post on their own (no scheduler; "Post due entries" is a user action, row-locked, one JE per template per date via `aa_journal_entries.recurring_id`). A write-off is one JE whose `writeoff_items` the subledger reads back as payments (`books/subledger.writeoff_rows`), so it can't be edited, only deleted (which reopens the invoices). Anything new that computes A/R open balances must include those payments. Frontend calls for these and the cash forecast live in `lib/extras-api.ts` / `types/extras.ts`.
- **Security rules from the 2026-11 audit:** PDF chunks are built one at a time inside the reader gate
  (`pipeline._chunk_bytes`, 3 builder threads, one build at a time per job, each capped at 2× the file or `CHUNK_BYTES_FLOOR`), never all at once. CPU-heavy work in a request (image
  decode, etc.) goes through `asyncio.to_thread`, never inline on the shared event loop. Search groups are
  filtered by the caller's areas (`accounting_search.GROUP_AREA`; add a new group there). Opening-asset create / delete are gated as `books`; an asset PATCH checks its own area in the handler
  (`features.require_area`: books for an opening asset, documents for a document's). A firm suspension marks
  members `suspended_with_firm` and reactivation restores only those. A file whose extraction dies
  `jobs.MAX_INTERRUPTS` times is set aside. Validation-error logs keep only `loc`/`type`, never submitted values.
  Browser copies of a person's data (Casper chats, quick picks) are keyed by user and cleared on sign-out
  (`lib/personal-storage.ts`; keep `public/app.js` sign-out in step). The backup job always uses
  `sslmode=verify-full` with the `AA_SUPABASE_CA` secret.
- **Privacy toggle** (`lib/privacy.ts`, `PrivacyToggle`): give any dashboard amount the class `aa-amount` and it blurs while "Hide amounts" is on.
- **Books on by default:** a new company gets `books_start` = the first day of its current fiscal year (the
  `CompanyForm` default, plus `create_company` when the request leaves the field out). An explicit null keeps it
  returns-only, and the company Overview then shows `BooksOffCard` to turn books on. Companies stored before
  2026-10-20: `python -m app.services.accounting.books.books_start [--dry-run]` (start of the first quarter with
  documents, audited as a system event).
- **Extract tab** (`routers/accounting_extract.py`, package `services/accounting/extract/`, page `/accounting/extract`,
  components in `components/extract/`, `lib/extract-api.ts`; design in `docs/superpowers/specs/2026-11-13-extract-tab-design.md`):
  a standalone tool where a firm *format* (fields + checks) reads dropped documents into a table with yellow / red
  review flags and an Excel download. It never touches companies, documents, books or filings, and has its own tables
  (`aa_extract_formats`, `_drafts`, `_runs`, `_files`, `_records`, all in `rls._FIRM_TABLES`). Formats are **data**:
  prompts are generated by `extract/prompts.py` from the fields, and nothing a model writes (code, regex, formula) is
  stored or run. Every check is one of the catalogue kinds in `extract/checks.py`; a new kind needs its params in
  `spec.clean_checks`, an evaluator in `checks`, a `spec.sentence` line, a `BUILDER_PROMPT` mention and the field-param
  mirror in `components/extract/CheckList.tsx` (`FIELD_PARAMS`). Every kind except `rows_sum` needs all its fields in
  one scope. `sum` / `rows_sum` count blank terms as 0 when the target and one term are present, and skip when an
  operand is unreadable; `format atc` ignores spaces, hyphens and case. `required` and `format` checks are always red.
  Default checks: TIN format, required, and `not_future` on date fields except forward-looking ones (a key word, split
  on `_`, in `spec._FORWARD_WORDS`: due, to, end, until, valid, expiry...). Money: difference <= 0.05 passes,
  <= max(1.00, 0.1% of target) is yellow, else red; commas must be thousands groups ("1.234,50" is unreadable);
  confidence under 70 is a yellow marker (none given = no marker).
  **Missing-fields guard** (`extract/guard.py`): the owner's "what's missing" note (200 chars) only names fields. It is
  an allowlist, and rejects rather than strips (ASCII letters / digits, ñ, space and `- / . , ( ) % # & ' ; :`; newlines
  count as spaces); the phrase check runs on the whole note in a spaced and a compact view and again on the final
  names. Per draft: 5 asks, 10 fields added. Proposals are the default checks first, then the model's, through
  `spec.clean_checks`. Model-written labels / descriptions / hints / names that read like instructions
  (`guard.looks_like_instructions`) are dropped or blanked. **Drafts** (sample reads, first 5 pages) last 24 h,
  creator only (expired rows purged on `create_draft` and `GET /formats`; sample folders older than 25 h swept from
  disk at startup and at most hourly per instance, `builder.sweep_draft_folders`); formats are written by
  owner / manager only (`MANAGER_ROLES`), any firm role with the `extract` area may use them. Editing an unedited
  built-in needs a sample drop (the firm copy is made from a draft carrying `base_key`). Builder env:
  `EXTRACT_BUILDER_*`. Billing: `plans.allowance.assert_admission` counts unread Extract pages too (against the run's `created_by` seat) (uploads and
  Extract share one pending set); a sample's `min(pages, 5)` is admitted and charged before its paid read (`allowance.admit_and_charge`, committed, so overlapping samples see each other) and refunded if the read fails (`refund_pages`); a missing-fields ask is free.
  **Runs** (`extract/runner.py`): files live under `<accounting root>/extract/runs/<run id>/` (drafts under
  `extract/drafts/<draft id>/`); a run snapshots its formats and reading, re-flagging after hand edits and export
  always use the snapshot. `GET /runs` pages "Past extracts" (`offset`, `limit` <= 50 → `{"total", "offset",
  "runs"}`); `GET /runs/{id}` returns counts; records are paged at `GET /runs/{id}/records` (limit <= 200). Deleting a
  run keeps run + file rows as a tombstone and deletes its records and files. The job reuses `pipeline.read_chunks`
  with Extract's own job slots (`runner._SLOTS`: one per firm, two per instance, apart from uploads), resumes on the
  next `GET /runs/{id}`, and `runner.release_running` dates running files back at shutdown. **Lock order**
  everywhere: run row, then the firm owner row, then file rows, then records (comment at the top of `runner.py`);
  creating a run or a draft takes the owner lock before its first insert (the FK insert's KEY SHARE then a FOR
  UPDATE deadlocked overlapping drops).
  Export is capped at 20,000 records and 2,000,000 cells; text is stripped of control characters, then `csv_safe`.
  **Admin**: Platform admin → "Extract formats" (`components/admin/ExtractFormats.tsx`, `GET /api/admin/extract-formats`)
  lists every firm's formats read only, through a SELECT-only admin RLS policy (`aa_extract_formats_admin_read`); the
  admin never edits a firm's format. Feature key `extract` (in `FEATURES`, `ROUTES`, `PERSONAL_KEYS`, `FeatureKey`;
  the Team access panel reads the area list from the API).
  `python -m scripts.extract_isolation_check` (inside backend, development only: it refuses other environments and
  non-local hosts) creates two throwaway firms, an employee and an admin, checks the routes over HTTP and removes them;
  it tests application-level filtering only (the dev DB role is a superuser, so RLS needs a NOBYPASSRLS role).
- **Page tours** (`components/guide/SpotlightTour.tsx`, wrapped by `PageGuide`): the first visit to Documents, Work,
  Companies and Team, or a click on "How this works", runs an on-screen tour. It dims the page, rings each element and
  joins it to an explainer card with a dashed line. Stops are listed in `tours/spots.ts` and point at `data-tour="…"`
  attributes. A stop whose element isn't on screen (role, phone layout, no data) is skipped, so keep each `data-tour` on
  a visible element when you change a page. The illustrated slides (`GuideTour`) are offered at the end of the tour.
- **Field boxes** (click a field, the scan outlines and zooms to it; design in
  `docs/superpowers/specs/2026-11-25-field-boxes-design.md`): the reader returns `where: {key: [page, x0, y0, x1, y1]}`
  (0-1000, chunk-local page) in the extraction call it already makes; `services/accounting/field_hints.py` keeps
  them as `aa_documents.field_hints` / `aa_extract_records.hints` (fractions of the **untrimmed** page, file pages),
  or `{computed: true}` when the stored value isn't what was read (never searched for). Hints are **never drawn**.
  The browser confirms each against the page's words (`lib/field-locate.ts`, strict: with a hint exactly one match
  inside it; without one only TIN / number / date / 2+-word text found once; amounts never) and draws nothing
  otherwise. Words come from `GET …/files/{id}/pages/{n}/layout` (PDF text layer + the viewer's trim `crop`; the
  trim render and the route share `page_trim.pdf_clip`, keep it that way) or, for images / scans, Tesseract.js in the
  person's browser (`lib/page-words.ts`; worker, core and `eng` data self-hosted in `public/ocr/` by
  `scripts/copy-ocr.mjs` at predev / prebuild; CSP `'wasm-unsafe-eval'`). No OCR on the server; only pages someone
  opens are read. Words are cached in IndexedDB `aa-page-words` per person, cleared on sign-out (also in
  `public/app.js`); bump `WORDS_VERSION` when the OCR changes. A photo with an EXIF rotation gets `crop: null` (no
  boxes). A new document field needs a key in `field_hints._DOC_RAW`, the reader prompt's `where` list and
  `BOX_FIELDS` in `DocumentPanel.tsx`.
- **Notification jumps:** a bell click opens its target (`NotificationBell.target`) and rings the element marked `data-focus` for ~2 s (`lib/focus.ts` `flashFocus`, names from `focusName`; CSS `.aa-focus-flash`). A new notification kind needs a branch in `target` and a `data-focus` on what it points at.
- **PDF preview / hand edits:** every PDF button opens the preview first and downloads from there (one button, no
  separate preview/eye button; `components/accounting/PdfPreview.tsx`, read-only files use `useFilePreview`). Excel exports
  open `WorkbookPreview` the same way (`useWorkbookPreview`): the version Workbook via `GET /outputs/{id}/xlsx/preview`,
  aging / report / alphalist exports via `preview=true` on their routes (pure `xlsx_preview.py`, capped rows). Return downloads are always clean (no highlights). Editing a return's fields saves the
  period's **next version** (`POST /outputs/{id}/edits`, latest version only) with the edited figures in its snapshot
  and `snapshot["edited"] = {form: {key: books' figure}}`, so filing, amendments, the books and the annual credit all
  read them like any version; a later Generate drops them (and warns). Totals are not recalculated. 2307 / 2316 edits
  (`certificate_edits.py`) only change the exported files. Pure logic in `form_edits.py`.
- **Maintenance switches** (`services/features.py`, Platform admin → Features): the admin turns a feature off for every
  firm or pins it per firm (`feature_toggles`, `firm_feature_overrides`; no row = on). `feature_gate` on the accounting
  and team routers answers 503 by matching the request path against `ROUTES`; the admin always passes. A new route under
  `/api/accounting` or `/api/team` must go in `ROUTES` or `ALWAYS_ON` (`tests/test_features.py` fails otherwise). The
  frontend reads `GET /api/features` through `useFeatures()` (`lib/features.tsx`) to hide nav items, tree leaves and
  panels; a new switch needs its key in `FEATURES` and in `FeatureKey`.
- **Moving documents:** the document panel's Move dialog picks company, folder and quarter. Same company = the usual
  PATCH (category / period). Another company = `POST /documents/{id}/move-company` (pure `move_company.py`): the
  document is re-sorted for the target via `classify_document` from its current fields (hand edits kept), company
  links are cleared (`CLEARED_FIELDS`), the file stays put, both companies get relink + rematch + duplicates, and the
  audit log gets `move_out` / `move_in`. Refused (409, `move_problem`) for statements, assets, confirmed bank matches,
  write-offs and 2307s marked received; a new way to tie a document to its company needs a `MoveFacts` guard.
  The "Last upload" strip (`RecentUploadMove`, `GET /uploads/latest`) moves a whole drop: `POST
  /uploads/{id}/move-company` runs the same `_move_document` per document, lists refusals, and re-files a file whose
  documents all moved (unless the target already has that sha256).
- **TIN branch codes:** `seller_tin` / `buyer_tin` stay the 9-digit base everything matches on; the branch digits as
  printed ("000") live in `seller_branch` / `buyer_branch` (extraction: `Party.printed_branch`; forms still pad via
  `normalize_tin`). The panel shows / edits the full TIN (`formatTin(tin, branch)`). Documents read before
  2026-10-20: `python -m app.services.accounting.books.tin_branches [--dry-run]`.
- **Assistant** (`routers/accounting_assistant.py`, `services/accounting/assistant/`): firm chat at
  `POST /api/accounting/assistant/chat`, SSE events `start/action/observation/proposal/clarify/final/error`.
  Write mode (`ChatIn.write`, default off) requires `assistant_write` and the owner's `assistant_writes` setting
  (`off|managers|everyone`, default `managers`). Six tools only propose one record; the same person confirms within
  15 minutes under firm/action locks and Manila daily caps (40 changes/person, 10 deletes/person, 30 deletes/firm).
  Confirm/undo call the screen handlers in a savepoint-bound session and tag audits `Casper (confirmed by <name>)`;
  Casper skips supplier-rule propagation and silent task auto-assignment to keep the card exact. Undo lasts 7 days,
  refuses changed records/retained history/re-uploaded files, restores deleted tasks with the same id/full row,
  and lazily purges expired task restore data; policy is in `assistant/action_policy.py`.
  Defaults to native Ollama `POST /api/chat` (`stream=false`, `think=false`, `num_ctx=16384`, `num_predict=1024`,
  temperature 0, keep alive 30m) on `http://host.docker.internal:11434`, model `qwen3:4b-instruct`.
  Pull it on the host with `ollama pull qwen3:4b-instruct`. Docker's host gateway is configured. No Gemini key/quota dependency;
  document extraction still uses Gemini. Empty base URL gives 503. Settings/defaults are in the env list above and
  `.env.example`; recreate backend after env changes. Hosted Qwen switch: `ASSISTANT_LLM_PROVIDER=openai`,
  `ASSISTANT_LLM_BASE_URL=https://dashscope-intl.aliyuncs.com/compatible-mode/v1`, `ASSISTANT_LLM_MODEL=qwen3.8-flash`,
  `ASSISTANT_LLM_API_KEY=<DashScope key>`. Hosted requests use `max_tokens`; DashScope receives
  `enable_thinking=false`, OpenRouter `reasoning.enabled=false`. Prod uses OpenRouter
  (`https://openrouter.ai/api/v1`, `qwen/qwen3.7-flash`, key in `AA_ASSISTANT_LLM_API_KEY`). Native replies get synthetic tool ids; tool messages use `tool_name`.
  Up to two retries for connect errors / 429 / 5xx, respecting Retry-After (seconds/date) or jittered 1.5s/3s
  backoff within the call budget; no read-timeout retry. Exhausted 429s ask the person to try again; DashScope
  `data_inspection_failed` gets a rephrasing message without retry. Per-call timeout 90s, connect 5s, whole turn 180s
  including tools/retries. When near the turn budget, reserve a final call if a full call still fits, else emit a
  clear timeout. Model-unreachable gets its own error. At most 5 lookup rounds, 3 executed calls/round; repeats reuse
  results with a short same-as-earlier pointer. Forced final omits native tools (OpenAI `tool_choice=none`) and
  says it stopped early; ignored forced-final calls fall back to plain text. History is untrusted text only, capped to 12 messages × 800 chars / 4000 total.
  Observations are sanitized valid JSON ≤6000 chars, shrinking lists with omitted counts before fragment slicing;
  tool context trims oldest results to summaries above 48000 chars (recent rounds and repeated keys protected).
  Grounding keeps the original observations. Answers ≤4000 chars; provider-truncated answers end in `…` without retry.
  Per-call and turn logs include prompt/completion/cached tokens; terminal SSE events carry usage. Finished
  turns upsert `aa_assistant_usage` per firm/person/Manila day under RLS, including clarify and partial-error turns;
  usage-write failures log without breaking replies. Prompt + completion count toward daily firm/person caps (429),
  including cached input; the in-memory platform cap returns 503. Running turns finish, charged on their finish day.
  `GET /assistant/info` includes personal usage/caps and firm usage for owners/managers; admin-only
  `GET /api/admin/assistant-usage?days=30` (1–90) reads daily firm totals via a SELECT-only admin RLS policy.
  The static system prefix ends with the Manila date for DashScope's automatic prefix cache. Figures still pass
  numeric grounding and unsupported peso claims are refused. Obvious instruction attacks are declined without a model call. The short
  system prompt restricts scope to firm data/BIR notes; ambiguous company/period uses `ask_clarification`, emitted as
  a terminal `clarify` event and rendered as a question without numeric grounding. Progress labels are deterministic;
  model thinking is never streamed, even when `ASSISTANT_LLM_THINK=true`.
  Plain missing-info replies also become `clarify` before grounding (except company-only questions for a sole client).
  Universal company claims require a successful firm-wide lookup; the loop retries within budget or adds a coverage
  caveat naming checked companies. Relative filings use `within_days` / `past_days` (1–366); report `period` resolves
  calendar months / fiscal quarters and years server-side in Manila (`this_year` = fiscal year to date).
  Tools use the server's `scope_for(user)` only. Direct company/document/search queries retain explicit firm filters;
  `assistant/scope.py` adds session-local ORM `enterprise_id` criteria to all nested aa_* SELECTs (period/output,
  books, subledger, work/health included), independent of RLS and across loader commits, and removes the hook in
  `finally`. Assignee reads are owner/staff only; sources are revalidated by entity and company. Foreign UUIDs use
  the same not-found response as missing UUIDs. `python -m scripts.assistant_isolation_check` creates two throwaway
  firms, checks real tools plus positive controls without an LLM, and removes fixture users/rows in `finally`.
  Feature switch `assistant`. Casper is the assistant mascot (`components/assistant/CasperLauncher.tsx`,
  `CasperBubble.tsx`, `casper-lines.ts`, `casper-position.ts`, `Casper.css`). UI:
  `components/assistant/AssistantDock.tsx`, mounted in the AuthGate shell beside
  `<main>` (it pushes the page over at md+, a sheet on phones; launcher bottom-right, Ctrl/Cmd-J; a dragged launcher
  snaps to the nearer side edge, the left one past the sidebar, via `casper-position.snapCasper`), `ThinkingTrail.tsx`
  (live steps from `thought` / `action` / `observation` events, folded to "Ran N lookups" after) and `AnswerText.tsx`;
  stream client + `GET /assistant/info` (model name) in `lib/assistant-api.ts`. Small-model safety nets in `loop.run`:
  a firm question answered from history alone is looked up again; a part of the question a tool clearly owns
  (`guard.missing_tools`: overdue/due → filings, review → company_health) is looked up by the server itself
  (`guard.default_args`); an answer naming a tool gets one targeted extra round, else the tool sentence is dropped
  (`guard.drop_tool_talk`); an answer that only promises a lookup ("Let me check…") gets one more round; a report call
  with no period takes the one the person said (`guard.period_from`). Answers pass through `guard.humanize` (no dashes,
  dates spelled out). Quick replies: `final` / `clarify` carry `replies` (`loop.with_replies`): the firm's company
  names when it asks "which company?" (named ones, else all when ≤ 6), else `["Yes"]` for a yes/no; the dock shows
  them as buttons plus "No, I'll type it" / "Something else". A short reply is read with the question it answers
  (`guard.topic`). The Next dev indicator sits bottom-left (`next.config.ts`) so it doesn't cover the launcher.
  `quarter_returns` takes `period` (this/last month|quarter, resolved by `windows.form_period`; a month keeps only the
  returns covering it: its monthly forms, plus the quarter's own on month 3) and lists each form with what it covers,
  why the company files it, due date and filed (`tools.form_rows`). Grounding also checks dates (ISO or spelled out).
  An answer from BIR notes alone that claims what the records hold / what is required is sent back to the records once
  (`guard.claims_records`). Unknown / missing company errors list the firm's company names so the model can ask.
  Per-person rate limit: 40 turns / 10 minutes. Search sends the model the best 10 hits across all record kinds
  (`tools.SEARCH_K`) with true per-kind and overall totals (counts above 1000 per kind are marked as at least 1000);
  sources are limited to 12; list results to 25 (filings 50), GL lines 30.
- **Casper page awareness:** the accounting page publishes the open company (`lib/page-context.ts`
  `setPageCompany`). Asking without naming a company (not firm-wide, not a general BIR question:
  `companyQuestion`) shows "Is this about <company>?" (Yes / No, all companies / Another company) before any model
  call; "Yes" is remembered per chat (chip above the composer) and sends `company_id`, which the chat route accepts
  only for the firm's live companies (`tools.Ctx.focus`: `resolve_company` defaults to it, the prompt gets a FOCUS
  line). Starting suggestions differ for read and write mode and use the open company's name.
- **Casper to-dos and dates:** `my_work` (tools.py) = the person's open tasks + assigned filings, split overdue /
  today / next N days (`everyone` for managers); `guard._NEEDS` routes "what do I need to do / my tasks" to it. The
  prompt's date line carries the weekday and this/next week's dates (`prompt.calendar`), and `guard.fix_due_date`
  overwrites a proposal's due date with the one the person worded ("tomorrow", "this/next Friday"; weeks Mon to Sun).
- **Casper's capability list:** "What else can I do?" (under the suggestions, or the ? in the dock header) opens
  `components/assistant/CasperHelp.tsx`, a static list of what Casper reads and (with write mode) changes, with
  examples that drop into the composer. Keep it in step when a tool is added or removed.
- **Client email** (`routers/accounting_mail.py`, `inbound.py`, `services/accounting/mail/`: `handles`, `routing`, `parse`, `ingest`, `outbox`, `compose`; feature key `mail`; page `/accounting/inbox`, per-company Messages leaf; design in `docs/superpowers/specs/2026-12-05-client-email-and-billing-design.md`):
  each firm has one address, `<mail_handle>@MAIL_DOMAIN` (`aa_firm_settings.mail_handle`, directory `aa_mail_handles` with no RLS, retired handles stay as aliases; `handles.RESERVED` are refused), and each thread replies to `<handle>+<code>@`. Inbound: Email Routing catch-all → Worker `aa-edge` `email()` (refuses > 25 MiB, buffers `message.raw`, POSTs it with `Authorization: Inbound <INBOUND_SECRET>`, `X-AA-Origin`, `X-AA-Envelope-To/From`, UA `aa-edge-mail/1`) → `POST /api/inbound/email` (outside `/api/accounting`, no feature gate; the abuse middleware lets only the `aa-edge-mail/` and `aa-edge-cron/` UAs through with that secret, body cap 26 MiB only with a valid secret). Everything it decided about, drops included, answers 200 so Email Routing doesn't retry; only real failures are 5xx (the Worker throws and the sender retries). **Routing order** (pure `routing.route`): `handle+code` only when the thread's firm is the handle's firm (a code at another firm's handle is ignored, never crosses), then `In-Reply-To` / `References` matching one of our Message-IDs inside that firm, then a bare handle whose sender equals exactly one live company's `email` (new thread), else the firm's **Unmatched** box; unknown or reserved handle = dropped (logged by id only). Idempotent on (`enterprise_id`, `Message-ID`; a missing one gets the SHA-256 of the raw bytes); the raw `.eml` is kept under `<ACCOUNTING_DIR>/mail/<firm>/<thread>/` (tax-record retention). **Plain text only:** client HTML is converted to text, never stored or rendered; quoted history is split off. `sender_ok` needs the From to be the company's email / a CC we sent to / an accepted sender **and** `Authentication-Results` from `MAIL_AUTHSERV_ID` saying `dmarc=pass` (no verdict fails closed). **Held files:** attachments from an unknown sender, an unmatched thread, an archived company, a switched-off feature, a lapsed plan (`plan_lapsed`) or a seat out of pages (`pages_used`, `plans.allowance.refusal`) are saved in the message's folder and shown with "Add these files to documents" (a staff action through the same upload path); otherwise one `AAUpload` (`source="email"`) is made through `stream_upload` + `pipeline.start_extraction`. Skipped with a reason: non-PDF/JPEG/PNG, HEIC, images under 20 KB, or inline / `cid:` images under 60 KB (signature logos), encrypted PDFs. Past 200 inbound messages per firm per hour (`inbound_firm_limiter`, per instance) the message is still stored but its attachments are held. Sending (`outbox`, SES raw send in `to_thread`): 60 recipients/hour per person, 500/day per firm, no firm files attached, footer on every message; `Message-ID: <uuid@MAIL_DOMAIN>`, follow-ups carry `In-Reply-To` / `References`. **Nothing goes out unrecorded:** `outbox.queue_to_company` stores the message `sending` (a statement also gets `sending_at`), the caller COMMITS, `outbox.deliver` calls the provider with no lock held, then `outbox.settle` (+ `statements.finish_send` under a fresh statement lock) records `sent` / `failed`; still `sending` after `outbox.SENDING_STALE` (10 min) reads "may have been sent", is never re-sent automatically, and only a manager's explicit "Send again" (`?again=true`) sends that statement again. Statement threads (`kind="statement"`) are hidden from Inbox, company Messages, thread GET, search and the bell for anyone outside billing (`accounting_mail.sees_statements`, same 404 as a missing id). Logs carry ids and counts, never addresses, subjects or bodies. Notifications are derived on read: `mail_reply` (key carries the latest message id; read state = `aa_mail_reads`). A new mail audit entity maps to the `mail` area in `accounting_audit.ENTITY_AREA`. Dev: `python -m scripts.mail_inbound_sample <file.eml> --to handle+code@autoaccounting.ph` posts a sample as the Worker would; `python -m scripts.mail_isolation_check` (inside backend, development + local DB only) makes two throwaway firms, checks that A's code / Message-ID at B's address lands in B's Unmatched and leaves A's thread untouched, and that A's Pay Now token can't read B's QR; it removes everything in `finally`.
- **Billing statements** (`routers/accounting_billing.py`, `pay_public.py`, `inbound.py` `internal_router`, `services/accounting/billing/`: `statements`, `tick`, `pdf`, `qr`; pure `compute/billing_schedule.py`; feature key `billing`, owners and managers by default, employees read-only with the area; page `/accounting/billing`, public `/pay/<token>`): the firm's own fee statements to its client companies, always worded **"Billing statement"** and carrying `statements.not_official_line` ("This is not an official receipt or sales invoice. <Firm> will issue its BIR official receipt / invoice separately."); never call one an invoice or receipt, and nothing posts to any books. Numbers `BS-0001` per firm are allocated under the firm settings row lock; amounts are server-computed `Decimal`. The PDF (PyMuPDF, built-in Helvetica) prints "PHP " because the font has no peso sign (`pdf.CURRENCY`); screens use ₱. A schedule (one per client) makes statements from its anchor date by `compute/billing_schedule` (month-end clamps computed from the anchor). **Tick:** the Worker cron `0 0 * * *` (= 08:00 Manila) calls `POST /api/internal/billing-tick` (same secret, UA `aa-edge-cron/1`), and a manager opening the billing lists runs a throttled `tick.lazy` for that firm; each due schedule is handled under its own `FOR UPDATE SKIP LOCKED` row lock with the firm owner bound, and `UNIQUE (schedule_id, issue_date)` makes a re-run harmless (never double-bill). **Catch-up rule:** an occurrence more than 7 days old (`tick.CATCH_UP_DAYS`) is made as a draft even on auto-send; a failed auto-send leaves a draft with `send_error`. Paused schedules, archived clients and clients without an email create nothing and show why. Billing sends also need the `mail` area (`features.require_area`). "Send all ready", its count (`ready_count`) and the bell share `statements.sendable_drafts` (not mid-send, client live with a valid email). A resume, or a new frequency / anchor once statements exist, rebases the schedule (`aa_billing_schedules.occurrence_offset`, `billing_schedule.edited_offset`): the next statement is the first step on or after today, never back-dated; `created_count` stays statements made. Notifications derived on read: `billing_ready` (drafts to send), `billing_failed` and `billing_proof` (proofs to check). A sent statement is a mail thread on the company (subject "Billing statement BS-0012 · January 2027", PDF attached, Pay Now link, client replies land in that thread). **Pay Now:** a 256-bit token per statement, found through the no-RLS `aa_pay_tokens` directory; `/api/pay/{token}` (GET), `/qr/{method_id}` and `/proof` (POST, one image or PDF <= 10 MiB, re-encoded, EXIF stripped; the proof route alone gets a 10 MiB anonymous body allowance) answer the same 404 for an unknown token, a draft, a switched-off `billing` feature and a disabled owner, and are per-IP limited (10 posts / 10 min); proofs are never public and QR images are addressed by token. Status flow `draft → sent → proof_received → paid`, `void` from draft or sent (keeps its number), overdue derived on read. Audit entities `billing_schedule`, `billing_statement`, `payment_method` (area `billing`).
- **Spaces and invites** (`models/membership.py`, `services/memberships.py`, `services/invites.py`, `routers/spaces.py`,
  `routers/invites.py`, team invite routes; page `/invite`, `components/layout/SpaceMenu.tsx`, `lib/spaces.ts`; design in
  `docs/superpowers/specs/2026-12-19-plans-spaces-and-subscriptions-design.md`): a space is a firm (id = the owner's user id);
  a person owns at most one and can belong to many. **`memberships` (firm, user, role, access, is_active, removed_at) is
  authoritative**; `users.role` / `enterprise_id` only mirror the default space (`sync_user_row`), so decide ownership with
  `memberships.is_firm_owner`, never `users.role`. `memberships` and `invites` have **no RLS**: always filter by `firm_id` /
  `user_id` (`tests/test_spaces_wiring.py` fails on an unscoped people query). The JWT carries `ws` (the space); a request acts
  in it only while the membership is live, active and the owner is not suspended, else 403 `{"code": "space_gone"}`
  (never a silent fallback). Default at sign-in with no `ws`: the oldest live membership in a firm the person doesn't own,
  else their own. `dependencies.apply_space` writes the effective role / enterprise_id / access with `set_committed_value`
  and a User refresh hook re-applies them after a reload; `get_current_user_any_space` is only for `/api/auth/spaces` and
  `/switch`. `bind_session_user(db, user_id, firm_id)` sets both `app.current_user_id` and `app.current_firm_id`; RLS
  (`_FIRM_EXPR`) admits a firm only for a live active membership, and an empty firm means the person's own. **Flush each
  firm's rows under its own binding before rebinding** (`create_own_space` does). `scope_for` prefers `user.space_id`.
  **Invites:** 256-bit token, only its SHA-256 stored, 7 days, single use, resend cancels the old link; accepting needs the
  signed-in account's **verified** email to equal the invited one (else 409 `wrong_account` etc.); an owner invites
  managers / employees, a manager employees only; admin spaces take no members and admins can't accept; limits 50 per firm
  per day and 3 per address per hour; names are cleaned (`invites.clean_name`) before they go in the email; audit entity
  `team_invite` (area `team`). `SELF_SERVE_SPACES` (default false) shows "Start your own space". The pending invite key
  lives in sessionStorage and is cleared on sign-out (`personal-storage.ts`, `public/app.js`). `python -m
  scripts.spaces_isolation_check` (inside backend, development + local DB only) makes two firms and a person in both,
  mints `ws` tokens, and checks cross-space reads, forged / removed `ws` and a wrong-account accept (no email sent);
  with `ISOLATION_DB_ROLE=<NOBYPASSRLS role>` it also checks the policies as that role.
- **Plans and Polar** (`models/plans.py`, `services/plans/{seed,compute,allowance,trials}.py`, `services/polar/{client,webhook,apply}.py`, `routers/billing.py` (`/api/billing`, webhook at `/api/polar/webhook`), `routers/admin_plans.py`, `scripts/polar_setup.py`; pages `/accounting/plans`, `/usage`, `components/admin/Plans.tsx`; design in `docs/superpowers/specs/2026-12-19-plans-spaces-and-subscriptions-design.md`; prices in `PRODUCT.md`, USD): **Data.** Platform tables `plans`, `trial_claims`, `polar_events` have no RLS and no firm data. **`plans` rows are never deleted** (archive instead): the `custom` row's first insert arms the one-shot backfill that gives every existing firm a Custom subscription (`schema.py`), so deleting it would run the backfill again. `aa_subscriptions` is one row per space (FORCE RLS + admin SELECT policy), `polar_state` holds one entry per followed Polar subscription (`personal | pro | max`; Company has one, for its one seat level; the code still reads one per level, `external_customer_id` = firm id), and the row's plan, status, period and seats are derived from them (`apply.derive`). `aa_page_usage` per seat per cycle, `aa_page_pool` + entries for packs and admin grants. **Seats.** A firm buys one kind of seat, all Pro or all Max (422 / 409 `one_level`; a second kind would be a second Polar subscription), and everyone sits on it whatever `seat_level` their membership holds (`compute.only_level`). Plan capacity per level goes to the owner first, then live memberships by `created_at` (`allowance.seat_levels` / `seat_limit_table`); anyone past capacity has limit 0 (pool only). Casper's daily tokens are per seat the same way (`assistant/usage.py` reads `casper_table`). **Pages.** A page counts against the uploader's seat (`uploaded_by`, Extract `created_by`); email files and people who left count against the owner's (held email files a person adds with "Add these files to documents" are that person's upload, `source="email_held"`). Debit the seat, then the pool. The firm's seat-funded pages in a cycle (`aa_page_usage.pages - pool_pages`, people who left or changed level included) never pass `compute.paid_capacity` (every paid seat at its level's limit), so removing someone and filling the seat, or moving a person to a freed level, never refills pages already read; the rest needs the pool. Admission (`allowance.assert_admission`, upload and Extract and email attachments) and charge (`charge_pages`) lock the **firm owner's `users` row first**, then the seat usage row, then the pool; `refusal` / `upload_refusal` are lock-free pre-checks. Page cycle = Polar's `current_period_start`; yearly plans reset monthly from `cycle_anchor`; no carry-over. A space with no subscription row is lapsed (fail closed, `plans.no_subscription` logged); admin spaces are never billed. **Lapsed = no paid work only:** no new pages read and no Casper; books, filings, downloads and exports never check the plan, data is never deleted, pages admitted before the lapse finish. **Trials** (`POST /api/billing/trial`, behind `SELF_SERVE_SPACES`) need a verified email, one per `trial_claims.normalized_email` (gmail dots and `+tag` dropped), no disposable domain (`app/data/disposable_domains.txt`), at most 3 per client IP per day (`ip_hash` = SHA-256 of IP + `JWT_SECRET`, via `edge.client_ip`); admin can extend or grant one. **Webhook** (`billing.polar_webhook_route`): Standard Webhooks HMAC-SHA256 checked by hand (`polar/webhook.verify`, 5 min tolerance, 401 on any failure), then **store-then-apply**: the event id is claimed in `polar_events` in its own transaction (`claim_event`: a processed repeat answers 200 `duplicate`; one that failed with an error, or sat unprocessed 10 minutes (`RECLAIM_AFTER`), is claimed again; an unprocessed recent one is in progress elsewhere and answers 503), then applied in a second one and the outcome recorded by `mark_finished` only while the row still carries this claim's `received_at` token (a slow instance never overwrites a re-claimer). **200 only when done**: `billing.classify` splits failures. Retryable → 503 (`PolarUnavailable`: transport, 5xx, 429, 401, non-JSON; DB `OperationalError`, invalidated connections, deadlock 40P01 / serialization 40001; plus in-progress repeats and a lost outcome write). Permanent → recorded processed, 200, error-level log (`PolarRejected` 4xx as `polar_<status>`, `IntegrityError` and any other exception as `failed:<Class>`, `Unapplied` codes). `polar_events.attempts` counts claims; a retryable failure on attempt >= `MAX_ATTEMPTS` (5) is recorded `gave_up:<reason>` (200). `polar_events.payload` keeps only what apply reads (`stored_payload`: type, timestamp, data ids / product / units, customer.external_id) for the admin replay (`GET /api/admin/polar-events?failed=true`, `POST /api/admin/polar-events/{id}/replay`, audited `platform_settings` / `polar_replay`; Platform admin → Plans "Billing events with errors"). A failure to store is a 500. Polar `unpaid` = lapsed (`past_due` keeps service). **Orphans:** every followed subscription the apply drops, and an unfollowed one it supersedes while Polar still bills it, is written to `polar_state["orphans"]` in the apply transaction (read with `apply.followed` / `orphan_ids`, never iterate `polar_state` raw; an id that becomes followed leaves the list). After the response (`BackgroundTasks`; `billing.run_orphan_cancels`) `apply.cancel_orphans` re-reads the row under the owner lock, forgets ids followed again, GETs each and PATCHes `cancel_at_period_end` only if it still bills (logged `polar.orphan_cancel sub= ok=`), and forgets ids cancelled or not billing. Resumable: the owner's `/billing/status` or the firm's next event kicks stored orphans again, at most every 10 min per firm per instance (`orphan_kick_due`); `/billing/status` gives the owner `orphans: n` for the Plans page's "An old Polar plan is still billing" notice. A subscription event is never trusted alone: `apply` **re-fetches** the subscription from Polar, again once it holds the owner lock (a Company upgrade is two charges under that lock), and applies that state if its `modified_at` is newer than the last applied; a subscription the row doesn't follow is **superseded** unless active and newer than all followed ones. `customer.external_id` is the only way to find the firm (it binds that owner's space first). `order.paid` for the pack adds pages once per order id. **Upgrades** (`POST /api/billing/change`, `polar/upgrade.py`; Pro → Max → Company, or monthly → yearly, Company included) stay on the same Polar subscription: the first call only quotes (`{confirm: {charge_cents, credit_cents}}`), the owner sends `charge_cents` back, then Polar's `reset` proration charges the new price now, less a one-time discount for the unused time (to the second), and the billing date and page cycle move to today (`apply_state` moves `cycle_anchor` when a period restarts early); pages already read carry over in proportion to the credited time (`allowance.carry_used`), so a downgrade / upgrade loop never refills a seat. The credit trusts Polar's subscription amount: plan changes in Polar's portal must stay off (they defer the charge), and a partial refund isn't taken off it. Polar keeps a `once` discount on every later renewal, so it is cleared right after the charge (`CREDIT_KEY` metadata; the webhook clears one a crash left). Seats and product can't change in one Polar request, so Company is two charges (one seat, then all seats less that one). A cancelling plan is un-cancelled first and re-cancelled if the charge fails; a declined card (402) changes nothing (Polar went on charging the declined card after another was made default, until it was deleted: the message says to). Needs `discounts:write` and Polar preview access. **Downgrades** wait for the next billing date (Polar `next_period`; asking for the current plan again, "Keep Max" on the Plans page, drops it): Polar's `modified_at` doesn't move when one is scheduled, so the change route writes `polar_state[key]["next"]` itself, and `/billing/status` gives the owner `scheduled`. A plan set to cancel refuses a downgrade (409 `cancelling`). **Added seats** are charged at once for the days left (Polar `invoice`; `POST /billing/seats` answers `{confirm: {charge_cents}}` first; under $1 they go on the next bill). A Company firm changes its kind of seat through `/billing/change` with `level`: Pro → Max is an upgrade paid today, Max → Pro waits. **Renewals:** Polar charges one about 15 minutes after the period starts, and drops that charge if the plan changes first, so plan and seat changes answer 409 `renewing` until its `order.paid` (`subscription_cycle`) clears `polar_state[key]["unpaid_since"]`, a day at most (`apply.renewing`). Plans renew until cancelled. **Refunds** (`order.refunded`; Polar never ends a subscription on a refund): a full refund of the current period's `subscription_create` / `subscription_cycle` order, or of the upgrade that started it, revokes the subscription at once (`client.revoke`, then `subscription.revoked` lapses the row); partial refunds, earlier periods, the plan before an upgrade and other `subscription_update` orders change nothing; a fully refunded pack takes its unused pages back, never below 0, once per order (`refund:<order id>` entry). A cancel keeps the plan until the period ends. Seats are written locally when Polar accepts a seat PATCH (`_record_seats`) so an invite right after sees the seat; the webhook later overwrites with Polar's truth. All webhook changes are audited as system events (entity `subscription`, area `billing`). **Admin** (`admin_plans`): Set Custom is refused while Polar is live (`apply.live`, the same test `derive` uses) and forgets the ended Polar entries; only a live Polar subscription ends Custom (`derive` leaves a custom row alone otherwise, so a late revoke can't lapse it); a firm moved off Custom keeps its old limits for 30 days (`pending_change`, owner banner shown only while status is `custom` and the date is ahead), then lapses; a live Polar subscription ends Custom at once (`apply.derive` clears `pending_change`), and a malformed, empty or 0 notice date counts as due. Trials are refused moves. Plan seats and the invite limit ("Upgrade to Company to add people") follow the plan; on Custom a full firm gets `no_seat` with `custom: true` ("Ask AutoAccounting to add a seat", no Add a seat button). **Seat levels:** `PUT /api/team/members/{id}/seat {"level"}` (space owner only, anyone live incl. the owner, Company only: 409 `upgrade` / `not_company`; target level capacity-checked like invites → `no_seat` with price; owner row lock, audited `team_member` / `seat_level`; `invites.set_seat_level`); the Team page shows a picker per person only on a firm with both levels (none can be bought now); with one level the route answers 409 `one_level`. **Scripts:** `python -m scripts.polar_setup --server sandbox|production [--dry-run]` creates the nine Polar products once and writes ids to `plans.polar_product_ids`; `polar_webhook_sample <event.json>` posts a signed sample to the local webhook; `python -m scripts.plans_check` (inside backend, development + local DB only, no Polar, in-process app) makes two throwaway firms (a trial and a Custom), checks plan / usage / pool isolation, forged webhooks (401, nothing stored), that a signed `subscription.active` changes only its firm and that `order.paid` twice adds the pack once, then removes everything in `finally`; `ISOLATION_DB_ROLE=<NOBYPASSRLS role>` adds the policy checks. Setup order is in `deploy/README.md` "Polar plans" (sandbox first, `SELF_SERVE_SPACES` last).
- **Per-person access** (`services/access.py`, Team page → Access → `components/team/AccessPanel.tsx`):
  `memberships.access = {"off": [feature keys], "assistant": off|read|write}` (one per person per firm; a new membership starts
  empty: it is the setting firm's grant; `users.access` is only a mirror); the owner sets anyone's, a manager sets
  employees' only (`PUT /api/team/members/{id}/access`, audited as `team_member` / `access`). `features.effective_for`
  narrows the firm's switches by it, so `GET /api/features` hides those areas and `feature_gate` answers 403 ("ask
  your firm owner"; maintenance stays 503). Casper's read/write tools check the same areas (`tools.TOOL_AREAS`; add
  a new tool there), and the person's Casper level beats the firm's `assistant_writes` default (the firm's "off"
  and the platform switch still win). Owners and the platform admin are never limited. A new feature that people
  should be able to refuse goes in `access.PERSONAL_KEYS` and `team._ACCESS_HELP`.
- **Production (`deploy/README.md`):** Cloud Run `asia-southeast1` (`aa-backend` ≤ 1 instance, CPU always allocated so
  background extraction isn't throttled, scale to zero; `aa-frontend`), Supabase via the 6543 pooler as `aa_app` (NOBYPASSRLS; never `postgres`, which
  bypasses RLS; Data API off), uploads in a versioned bucket mounted at `/data` = `ACCOUNTING_DIR`, nightly
  `aa-db-backup` job. `bash deploy/setup-gcp.sh` once; a push to `prod` deploys (Cloud Build trigger `aa-prod-deploy`), or `bash deploy/deploy.sh` for the local tree (settings in
  `deploy/config.sh`, secrets `AA_*` in Secret Manager). Upload jobs are in-process tasks: a dead one is resumed on
  the next read of its upload (`jobs.stale_action`, `pipeline.resume`; failed after 24 h) and shutdown dates running
  ones back (`pipeline.release_running`). Keep anything new that runs after a response resumable the same way.
- **Email + password** (`services/password_auth.py`, `passwords.py`, `email_service.py`, routes `/api/auth/password/*`):
  Argon2id (argon2-cffi defaults, NFKC, hashed off the event loop, rehash on sign-in); NIST rules (10 to 128 chars,
  no composition rules, common list, not the email). Sign-up / forgot / resend always answer "check your email" (no
  account enumeration) and are rate-limited per IP and per address (3 emails / hour). Unverified accounts can't sign
  in, and team invites refuse them (the accepting account's email must be verified). A sign-up's password waits on its verify link
  (`auth_tokens.pending_password_hash`) and is applied only when that link is opened on a still-unverified account;
  signing up again never touches it (the inbox gets a choose-a-password link instead), and Google sign-in on an
  unverified account takes it over and cancels pending links (pre-hijack defence). Email links: random 256-bit token, only its SHA-256 in `auth_tokens`, single
  use, verify 24 h / reset 30 min, a new link cancels older ones. 10 wrong passwords lock 15 min. A reset sets
  `users.password_changed_at` and `_get_active_user` rejects tokens issued before it (signed out everywhere).
  `EMAIL_PROVIDER`: "" hides sign-up / forgot and the password form until an account has a password; "console"
  (dev) logs the links; "ses" (prod) sends through Amazon SES `ap-southeast-2` (same AWS account as SnagStock,
  autoaccounting.ph verified with DKIM) as `EMAIL_FROM`, keys in `AA_AWS_ACCESS_KEY_ID` / `AA_AWS_SECRET_ACCESS_KEY`. Links open `/login?verify=` /
  `?reset=`, which strip the token from the URL. Password lockout also applies to addresses with no account (`unknown_login_limiter`), and the email allowance is per (client IP, address) with a separate inbox cap counted only on real sends (`email_address_limiter` in `_send_link`). Team add-member answers every non-addable target with one message (`team._NOT_ADDABLE`). Only `/login` may be framed, and only same-origin (middleware sets
  `frame-ancestors 'self'` + `X-Frame-Options: SAMEORIGIN` there, DENY elsewhere).
- **Tailwind `dark:`** follows the OS here; use the theme CSS vars instead.
- **Frontend token** lives in `sessionStorage` (`autoaccounting_token`). The axios interceptor attaches it, and on 401 it is cleared and AuthGate redirects.

## Open items carried over

Alphalist DAT export (BIR layout unverified), Gemini read of scanned payroll registers, 1604-E, 1702-RT balance sheet not yet defaulted from books, manual contribution remittances, WC010 vs WC011 manual, whether IEIRD landed cost feeds COGS (ask CPA).

## Conventions

- Python: type hints, `Mapped[...]`, `X | None`; routers raise `HTTPException`, services raise `ValueError`.
- Logging: structured key=value; auth events → `auth.audit`, Gemini → `gemini`.
- Frontend: strict TS, `@/*` → `src/*`, page-scoped `useState`; accounting UI lives under `components/accounting`.
- App background: every page shares `components/layout/AppFlow` (the homepage line ribbons in the right gutter + a slow emerald glow). AuthGate mounts it once inside `<main>`, so new signed-in pages get it automatically: give the page root `className="lp ..."` and no background of its own (nested `.lp` roots are transparent). Public pages outside the shell (login, pending) render `<AppFlow />` in their own `.lp` root. No grid or blob backdrops.

## Archive and deletion guards

- Companies/contacts use `archived_at`; assets/payroll use `deleted_at`. Keep identities, TIN uniqueness, source files and tax history (≥5 years); active loaders must exclude tombstones. Contact merges require both contacts restored first.
- Before deleting accounting sources, use `services/accounting/deletion.py` (`protect_document`, `protect_entry`, `protect_history`), backed by pure `compute/retention.py`. Refuse closed/filed history, including later returns affected by carry-forwards, depreciation and bank/reference dependencies. Take `assignment.lock_firm` before reading mutation facts; competing filing/closing/bank writes use the same lock. Rematch only the bank lines covered by the guard, retain rows with tombstones, audit before commit, and confirm destructive UI actions.
- Document edits, bulk exclusion and company moves use the same guard (`protect_document(..., doing=...)` for the refusal wording): only edits that take a document out of retained history (exclude, date, period, `paid_on`, `settles_document_id`) or a move are refused; ordinary corrections (parties, amounts, accounts) stay editable on filed / closed documents. Every rematch after a document change uses `deletion.safe_line_ids` (skips confirmed, closed/filed-dated and reconciled lines), never a full rematch.
- PDF children: `pdf_budget.BACKGROUND_CHILD_SLOTS` (2 of the 3) caps compression + background (`wait=True`) renders, and `render_pool.BACKGROUND_WORKERS` caps their pool threads, so the page viewer always has a thread and a child; the frontend retries a page 503 once. Viewer admission is also capped per firm (`render_pool.VIEWER_PER_FIRM`, 3 of the 6 pending slots); pass `firm=` on new viewer routes. Image decodes over 12 MP in the parent go one at a time (`compress.image_decode_slot`). The Casper attachment worker gets an env without secrets and at most `attachments.MAX_WAITING` turns queue for a parse slot.
