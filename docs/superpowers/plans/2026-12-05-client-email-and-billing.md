# Client Email + Billing Statements Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Firms email clients from the app, read their replies (and get reply attachments filed) inside AutoAccounting through a per-firm `@autoaccounting.ph` address, and send scheduled "not an official receipt" billing statements with a Pay Now page.

**Architecture:** Outbound via SES raw send (`email_service.send_raw`). Inbound: Cloudflare Email Routing catch-all → `aa-edge` Worker `email()` → `POST /api/inbound/email` (secret) → pure parse + route → firm-scoped thread/message rows, attachments through the normal upload pipeline. Billing: pure schedule maths, statements rendered with PyMuPDF and emailed as mail threads; a daily Worker cron + lazy catch-up run schedules; public `/pay/<token>` page takes one payment proof.

**Tech Stack:** FastAPI, SQLAlchemy async, Postgres RLS, Python `email` package, boto3 SES, PyMuPDF (`fitz`), Pillow; Next.js App Router + strict TS; Cloudflare Workers (email + scheduled handlers).

**Spec:** `docs/superpowers/specs/2026-12-05-client-email-and-billing-design.md`

## Global Constraints

- All backend tests run inside the container: `docker compose exec backend python -m pytest -q`; lint `docker compose exec backend ruff check app --select F,E9`. Frontend: `cd frontend && npm run lint && npx tsc --noEmit && npm run build`.
- Tests are pure (no DB, no network, no SES), in `backend/tests/test_aa_<area>.py`, using `SimpleNamespace` fakes like `tests/test_aa_contacts_routes.py`.
- Every new `aa_*` table: model in `app/models/accounting.py`, name in `rls._FIRM_TABLES`; added columns on existing tables also in `services/accounting/schema.column_statements()` (`ADD COLUMN IF NOT EXISTS`).
- Every new `/api/accounting/...` route in `features.ROUTES` (or `ALWAYS_ON`); `tests/test_features.py` must stay green.
- Feature keys: `mail` ("Client email", group "Tools", "Emailing clients, the firm inbox and reply attachments") and `billing` ("Billing", group "Tools", "Billing statements, schedules and the Pay Now page") in `FEATURES`, `access.PERSONAL_KEYS`, `team._ACCESS_HELP`, frontend `FeatureKey`.
- Every mutating route calls `audit.record(...)` before commit; new entities `mail_thread`, `mail_message`, `billing_schedule`, `billing_statement`, `payment_method` go in `audit.ENTITIES`, `accounting_audit.ENTITY_AREA` (mail → `mail`, others → `billing`) and `ENTITY_LABELS`/`ACTION_LABELS` in `components/accounting/AuditTrail.tsx`.
- Logs carry ids and counts only: never addresses, subjects, bodies or tokens.
- Client-supplied mail content is stored and shown as **plain text only**; never `dangerouslySetInnerHTML`.
- Billing copy says "Billing statement", never "invoice"/"receipt" for the firm's own document, and carries verbatim: `This is not an official receipt or sales invoice. {firm} will issue its BIR official receipt / invoice separately.`
- Reserved mail handles (verbatim): `admin, support, help, info, noreply, no-reply, postmaster, abuse, hostmaster, webmaster, billing, hello, mail, security, root, api, www, team, sales, contact, privacy, legal, dmarc, bounce`.
- Manila dates (`zoneinfo.ZoneInfo("Asia/Manila")`) for "today" everywhere in billing.
- Money: `Decimal`, quantized to `0.01`, `NUMERIC(14,2)` columns; server recomputes every total.
- Untrusted spreadsheet cells (none expected) would go through `csv_safe`; PDF text through `books_pdf._fit`.
- New signed-in pages use `className="lp ..."` roots with no background; amounts get class `aa-amount`.
- Follow the existing UI copy rule: short, plain sentences; no subheads.

## Review Focus

1. **A client replies from a different address** (their bookkeeper, a personal Gmail) to a valid `handle+code`: the message shows in the thread marked "Sent from an address we don't know" and its files are held with "Add these files to documents", never dropped and never auto-read. Test: Task 5 `test_sender_unknown_still_routes_but_not_ok`, Task 6 `test_unknown_sender_attachments_held`.
2. **The firm's page budget is at ₱0 when a reply with scans arrives**: the message is stored, files held with reason `budget`, the inbound route still answers 200 (no bounce loop). Test: Task 6 `test_budget_refusal_holds_files`.
3. **An iPhone reply with HEIC photos and a signature logo**: HEIC listed as skipped ("send it as a photo/JPEG"), the 6 KB inline logo skipped silently, the JPEG read. Test: Task 4 `test_iphone_heic_and_inline_logo`.
4. **A monthly schedule anchored on the 31st** across February and a leap year: Jan 31 → Feb 28 (Feb 29 in 2028) → Mar 31. Test: Task 9 `test_month_end_clamp_from_anchor`.
5. **The cron and a page load run the same schedule at once**: exactly one statement per occurrence. Test: Task 11 `test_tick_is_idempotent_per_occurrence` (unique key + `SKIP LOCKED` path exercised with a fake that raises `IntegrityError` on the second insert).

---

## File Structure

**Backend (create)**
- `app/services/accounting/mail/__init__.py`
- `app/services/accounting/mail/handles.py`: slugify, validate, reserved, allocate.
- `app/services/accounting/mail/compose.py`: build outgoing MIME, reply code, templates' ref lines.
- `app/services/accounting/mail/parse.py`: raw bytes → `ParsedMail` (pure).
- `app/services/accounting/mail/routing.py`: `route()` + `sender_ok()` (pure).
- `app/services/accounting/mail/ingest.py`: DB glue for an inbound message (store eml, thread/message, attachments).
- `app/services/accounting/upload_ingest.py`: shared "files → AAUpload/AAFile → extraction" used by `create_upload` and mail.
- `app/services/accounting/billing/__init__.py`
- `app/services/accounting/compute/billing_schedule.py`: occurrences, period labels (pure).
- `app/services/accounting/billing/statements.py`: totals, numbering, create/send glue.
- `app/services/accounting/billing/pdf.py`: statement PDF.
- `app/services/accounting/billing/tick.py`: run due schedules.
- `app/routers/accounting_mail.py`, `app/routers/accounting_billing.py`, `app/routers/inbound.py` (inbound + internal tick), `app/routers/pay_public.py`.
- `scripts/mail_inbound_sample.py`, `scripts/mail_isolation_check.py`.
- Tests: `tests/test_aa_mail_handles.py`, `test_aa_mail_compose.py`, `test_aa_mail_parse.py` (+ `tests/fixtures/mail/*.eml`), `test_aa_mail_routing.py`, `test_aa_mail_ingest.py`, `test_aa_mail_routes.py`, `test_aa_billing_schedule.py`, `test_aa_billing_statements.py`, `test_aa_billing_tick.py`, `test_aa_pay_public.py`.

**Backend (modify)** `models/accounting.py`, `services/accounting/schema.py`, `services/accounting/rls.py`, `services/features.py`, `services/access.py`, `routers/team.py`, `services/accounting/audit.py`, `routers/accounting_audit.py`, `services/email_service.py`, `config.py`, `main.py`, `body_limit.py`, `routers/accounting.py` (use `upload_ingest`), `compute/notifications.py` + `routers/accounting_work.py`, `routers/accounting_search.py`, `.env.example`.

**Frontend (create)** `lib/mail-api.ts`, `types/mail.ts`, `lib/billing-api.ts`, `types/billing.ts`, `components/mail/{EmailClientButton,ComposeDialog,ThreadList,ThreadView,MailHandleCard}.tsx`, `app/accounting/inbox/page.tsx`, `components/billing/{StatementsTab,SchedulesTab,ScheduleForm,StatementForm,BillingSettings,BillingCard}.tsx`, `app/accounting/billing/page.tsx`, `app/pay/[token]/page.tsx`.

**Frontend (modify)** `components/accounting/CompanyOverviewPanel.tsx`, `components/accounting/FolderTree.tsx` (Messages leaf), the accounting page view switch, `components/accounting/DocumentPanel.tsx`, `components/layout/Sidebar.tsx`, `components/work/NotificationBell.tsx`, `components/work/FirmSettingsCard.tsx`, `lib/search-nav.ts`, `lib/roles.ts` (public `/pay` route in AuthGate), `middleware.ts` (CSP for `/pay`), `components/accounting/AuditTrail.tsx`, `types/index.ts` (`FeatureKey`).

**Edge/docs** `deploy/cloudflare/worker.js`, `deploy/cloudflare/wrangler.toml`, `deploy/README.md`, `cloudbuild.yaml`, `CLAUDE.md`.

---

### Task 1: Data model, RLS, feature keys, config

**Files:**
- Modify: `app/models/accounting.py`, `app/services/accounting/schema.py`, `app/services/accounting/rls.py`, `app/services/features.py`, `app/services/access.py`, `app/routers/team.py`, `app/services/accounting/audit.py`, `app/routers/accounting_audit.py`, `app/config.py`, `.env.example`
- Test: `tests/test_aa_mail_billing_schema.py`

**Interfaces:**
- Produces models: `AAMailThread`, `AAMailMessage`, `AAMailRead`, `AABillingSchedule`, `AABillingStatement`, `AAPaymentMethod`; new columns on `AAFirmSettings` (`mail_handle: str | None` unique, `mail_handle_aliases: list`, `billing_name: str`, `billing_address: str`, `billing_tin: str`, `statement_prefix: str = "BS-"`, `next_statement_no: int = 1`, `default_due_days: int = 15`) and `AAUpload.source: str = "drop"`.
- Columns exactly as the spec's two "Data" blocks. Extra: `AAMailThread.kind: str` (`"message"` | `"statement"`), `AAMailMessage.ingest_state: str` (`"none" | "read" | "held" | "added"`), `AAMailMessage.hold_reason: str` (`"" | "sender" | "budget" | "archived" | "unmatched" | "rate"`).
- Indexes: `aa_mail_threads (enterprise_id, last_message_at desc)`, `aa_mail_threads (company_id)`, `aa_mail_messages (thread_id, created_at)`, `aa_billing_schedules (active, next_run_on)`, `aa_billing_statements (enterprise_id, status)`.
- `settings.inbound_secret: str = ""` (`INBOUND_SECRET`); `validate_secrets_at_startup` requires ≥ 32 chars in production **only when set** (empty = inbound + tick routes answer 503).
- `settings.mail_domain: str = "autoaccounting.ph"` (`MAIL_DOMAIN`), `settings.public_app_url: str` = first of `frontend_url` (used for Pay Now links).

- [ ] **Step 1: Write the failing test**

```python
from app.services.accounting import rls, schema
from app.services import features, access
from app.services.accounting import audit

NEW = ("aa_mail_threads", "aa_mail_messages", "aa_mail_reads", "aa_billing_schedules",
       "aa_billing_statements", "aa_payment_methods")

def test_new_tables_are_firm_scoped():
    assert set(NEW) <= set(rls._FIRM_TABLES)

def test_feature_keys_registered():
    assert {"mail", "billing"} <= set(features.KEYS)
    assert {"mail", "billing"} <= set(access.PERSONAL_KEYS)

def test_additive_columns_present():
    sql = "\n".join(schema.column_statements())
    for col in ("mail_handle", "mail_handle_aliases", "billing_name", "statement_prefix",
                "next_statement_no", "default_due_days"):
        assert f"aa_firm_settings ADD COLUMN IF NOT EXISTS {col}" in sql
    assert "aa_uploads ADD COLUMN IF NOT EXISTS source" in sql

def test_audit_entities():
    assert {"mail_thread", "mail_message", "billing_schedule", "billing_statement", "payment_method"} <= audit.ENTITIES
```

- [ ] **Step 2: Run it, expect FAIL** — `docker compose exec backend python -m pytest tests/test_aa_mail_billing_schema.py -q` → assertion errors.
- [ ] **Step 3: Implement** the models, `column_statements` lines (plus a unique index statement `CREATE UNIQUE INDEX IF NOT EXISTS uq_aa_firm_mail_handle ON aa_firm_settings (mail_handle) WHERE mail_handle IS NOT NULL`), RLS list, feature/access/help entries, audit sets, `ENTITY_AREA`, config + `.env.example` (`INBOUND_SECRET=`, `MAIL_DOMAIN=autoaccounting.ph`).
- [ ] **Step 4: Run** the new test plus `tests/test_features.py` → PASS. Restart backend (`docker compose restart backend`) and check logs show startup migrations ran without error.
- [ ] **Step 5: Commit** — `git commit -m "feat(mail,billing): tables, RLS, feature keys, config"`

---

### Task 2: Firm mail handle

**Files:**
- Create: `app/services/accounting/mail/__init__.py`, `app/services/accounting/mail/handles.py`
- Modify: `app/routers/accounting_work.py` (firm settings GET/PUT live there; add handle fields) or the router that serves `FirmSettingsCard`
- Test: `tests/test_aa_mail_handles.py`

**Interfaces:**
- `RESERVED: frozenset[str]` (Global Constraints list).
- `slugify(name: str) -> str` — NFKD → ASCII, lowercase, non-alnum runs → `-`, trim `-`, cut to 40, `""` if < 3.
- `handle_problem(handle: str) -> str | None` — `None` when `^[a-z0-9](?:[a-z0-9-]{1,38})[a-z0-9]$`, no `--`, not reserved; else a user message (`"Use 3 to 40 letters, numbers or dashes."`, `"That address is reserved."`).
- `candidate_handles(base: str) -> Iterator[str]` — `base`, `base-2` … `base-99`.
- `async ensure_handle(db, ent: uuid.UUID) -> str` — returns the firm's handle, creating it from `organization_name` → owner email local part → `"firm"`; first candidate not used as a handle or alias by any firm (query `aa_firm_settings` under `lock_firm`; the unique index is the final guard, retry next candidate on `IntegrityError`).
- `async change_handle(db, ent, new: str) -> str` — validates, refuses one in use by another firm (`ValueError("That address is taken.")`), pushes old into `mail_handle_aliases` (max 5, oldest dropped), audits `firm_settings` / `mail_handle`.
- `address(handle: str, code: str | None = None) -> str` → `handle@MAIL_DOMAIN` / `handle+code@MAIL_DOMAIN`.
- Firm settings GET adds `mail_address: str | None` (via `ensure_handle` only when `email_service.ready()`); PUT accepts `mail_handle` (owner only).

- [ ] **Step 1: Failing tests**

```python
from app.services.accounting.mail.handles import slugify, handle_problem, candidate_handles, address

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

def test_candidates_and_address(monkeypatch):
    assert list(candidate_handles("acme"))[:3] == ["acme", "acme-2", "acme-3"]
    assert address("acme", "k7q2abcd23") == "acme+k7q2abcd23@autoaccounting.ph"
```

- [ ] **Step 2: Run, expect FAIL** (module missing).
- [ ] **Step 3: Implement** `handles.py` and the settings route fields.
- [ ] **Step 4: Run** → PASS.
- [ ] **Step 5: Commit** — `feat(mail): per-firm mail handle`

---

### Task 3: Outgoing mail (SES raw), threads and the mail router

**Files:**
- Modify: `app/services/email_service.py`
- Create: `app/services/accounting/mail/compose.py`, `app/routers/accounting_mail.py`
- Modify: `app/main.py` (include router under `/api/accounting` with `feature_gate`), `app/services/features.py` (ROUTES rows, `mail`)
- Test: `tests/test_aa_mail_compose.py`, `tests/test_aa_mail_routes.py`

**Interfaces:**
- `email_service.send_raw(raw: bytes, *, to: list[str]) -> None` (async; SES `send_raw_email` with `Destinations=to`, `Source` = the MIME From; same `EmailSendError` code-only wrapping; console provider logs `email_console_raw bytes=<n>` in dev only).
- `compose.new_reply_code() -> str` — 10 chars from `secrets.choice("abcdefghijklmnopqrstuvwxyz234567")`.
- `compose.build_message(*, firm_name: str, handle: str, code: str, to: str, cc: list[str], subject: str, body: str, message_id: str, in_reply_to: str | None, references: list[str], attachments: list[tuple[str, str, bytes]] = []) -> bytes` — `EmailMessage(policy=SMTP)`: `From: "<firm_name>" <handle@domain>`, `Reply-To: handle+code@domain`, `To`, `Cc`, `Subject`, `Message-ID: <message_id@domain>`, threading headers, text body + footer verbatim `Reply to this email to answer {firm_name}. You can attach photos or PDFs to your reply.`; header values reject CR/LF (raise `ValueError`).
- `compose.ref_lines(refs: list[dict]) -> str` — one `• {label}, page {n}` line per ref (label from the document: type + party + date, built by the router).
- `compose.valid_address(s: str) -> str | None` — `parseaddr` + one `@` + no whitespace + ≤ 254 chars → lowercase address or `None`.
- Router (all firm-scoped via `scope_for`, 404 for foreign ids):
  - `POST /companies/{company_id}/mail` body `MailSendIn {to: str | None, cc: list[str] = [] (≤5), subject: str (1..200), body: str (1..20000), thread_id: UUID | None, refs: list[{document_id, page}] (≤10)}` → `ThreadOut`. 503 `"Email isn't set up yet."` when `not email_service.ready()`; 400 when company has no email and `to` empty. Limiters: `mail_send_limiter` 60/hour per user, `mail_firm_limiter` 500/day per firm (in `auth/security.py` style `RateLimiter`).
  - `GET /mail/threads?company_id=&box=all|unread|unmatched|closed&offset=&limit<=50` → `{total, threads: [ThreadRow]}`; `ThreadRow {id, company_id, company_name, subject, status, kind, last_message_at, last_direction, unread: bool, preview: str (≤140)}`.
  - `GET /mail/threads/{id}` → `ThreadOut {…ThreadRow, messages: [MessageOut]}`; `MessageOut {id, direction, status, from_addr, to_addrs, cc_addrs, body_text, quoted_text, sender_ok, attachments, ingest_state, hold_reason, upload_id, created_at, sent_by_name}`. Marks read (upsert `aa_mail_reads`).
  - `POST /mail/threads/{id}/status {status: open|closed}`.
- Send flow: create thread (`reply_code`, `kind="message"`, `created_by`) when no `thread_id`; store message `status="sent"` after `send_raw` succeeds, `"failed"` + `error_code` on `EmailSendError` (still 200 with the failed message so the UI shows "Not sent, try again"). Audit `mail_message` / `send` with `after={"thread": id, "to_count": n}`.

- [ ] **Step 1: Failing tests**

```python
from email import message_from_bytes, policy
from app.services.accounting.mail import compose

def test_build_message_headers_and_footer():
    raw = compose.build_message(firm_name="Mabuhay CPAs", handle="mabuhay-cpas", code="abcde23456",
        to="owner@client.ph", cc=["bk@client.ph"], subject="Missing documents", body="Hi",
        message_id="m1", in_reply_to="<m0@autoaccounting.ph>", references=["<m0@autoaccounting.ph>"])
    m = message_from_bytes(raw, policy=policy.default)
    assert m["From"] == '"Mabuhay CPAs" <mabuhay-cpas@autoaccounting.ph>'
    assert m["Reply-To"] == "mabuhay-cpas+abcde23456@autoaccounting.ph"
    assert m["Message-ID"] == "<m1@autoaccounting.ph>" and m["In-Reply-To"] == "<m0@autoaccounting.ph>"
    assert "Reply to this email to answer Mabuhay CPAs." in m.get_content()

def test_header_injection_refused():
    import pytest
    with pytest.raises(ValueError):
        compose.build_message(firm_name="X", handle="x-firm", code="a"*10, to="a@b.ph", cc=[],
            subject="hi\r\nBcc: evil@x.com", body="b", message_id="m", in_reply_to=None, references=[])

def test_reply_code_shape():
    c = compose.new_reply_code()
    assert len(c) == 10 and set(c) <= set("abcdefghijklmnopqrstuvwxyz234567")

def test_valid_address():
    assert compose.valid_address("Owner <OWNER@Client.PH>") == "owner@client.ph"
    assert compose.valid_address("not an email") is None
```

`test_aa_mail_routes.py`: `test_mail_routes_in_feature_table` (each new path template resolves to `mail` in `features.ROUTES`), `test_send_503_when_email_off` (call the handler with `email_service.ready` monkeypatched False → `HTTPException.status_code == 503`, using a fake db).

- [ ] **Step 2: Run, expect FAIL.**
- [ ] **Step 3: Implement** `send_raw`, `compose.py`, router, main include, ROUTES.
- [ ] **Step 4: Run** → PASS; `tests/test_features.py` PASS.
- [ ] **Step 5: Commit** — `feat(mail): send client email and list threads`

---

### Task 4: Parse inbound MIME (pure)

**Files:**
- Create: `app/services/accounting/mail/parse.py`, `tests/fixtures/mail/{gmail_reply.eml, outlook_reply.eml, iphone_heic.eml, html_only.eml, no_message_id.eml}`
- Test: `tests/test_aa_mail_parse.py`

**Interfaces:**
- `@dataclass ParsedPart: filename: str; content_type: str; data: bytes; inline: bool; cid: str | None`
- `@dataclass ParsedMail: from_addr: str; from_name: str; to: list[str]; cc: list[str]; subject: str; message_id: str; in_reply_to: str; references: list[str]; body_text: str; quoted_text: str; parts: list[ParsedPart]; dmarc: str  # "pass"|"fail"|"none"|""`
- `parse(raw: bytes) -> ParsedMail` — `BytesParser(policy=policy.default)`; message_id falls back to `"sha256:" + hexdigest(raw)`; body = `get_body(("plain",))`, else HTML → text (`html.parser` tag strip, `<br>`/`</p>` → newline, entities unescaped); body capped at 100_000 chars; `dmarc` from `Authentication-Results` (`dmarc=pass|fail|none`).
- `split_quoted(text: str) -> tuple[str, str]` — cut at the first of: a line matching `^On .+ wrote:$` (may wrap across 2 lines), `^-----Original Message-----`, an Outlook block starting `^From: ` followed within 4 lines by `^Sent: ` / `^Date: `, or the first run of lines starting with `>`; trailing whitespace trimmed.
- `classify_part(p: ParsedPart) -> tuple[str, str]` → (`"read"`, `""`) for PDF/JPEG/PNG by extension or content type; (`"skip_silent"`, `""`) for inline/cid images or images < 20_480 bytes; (`"skip"`, reason) otherwise, reasons verbatim: HEIC/HEIF → `"iPhone photo format. Ask the client to send it as a photo/JPEG."`, Word/Excel → `"Word and Excel files can't be read yet. Ask for a PDF."`, other → `"This file type can't be read."`.
- `safe_filename(name: str) -> str` — basename only, strip control chars and `/\\:`, ≤ 120 chars, `"attachment"` if empty.

- [ ] **Step 1: Failing tests** (fixtures written by hand: small real-shaped emails; the iPhone one carries a 6 KB inline PNG with a `Content-ID`, a `.heic` attachment and a `.jpg` attachment ≥ 20 KB)

```python
from pathlib import Path
from app.services.accounting.mail.parse import parse, split_quoted, classify_part
F = Path(__file__).parent / "fixtures" / "mail"

def test_gmail_reply_threading_and_quote():
    m = parse((F / "gmail_reply.eml").read_bytes())
    assert m.to == ["mabuhay-cpas+abcde23456@autoaccounting.ph"]
    assert m.in_reply_to == "<m1@autoaccounting.ph>"
    assert m.body_text.startswith("Here is the October 2307")
    assert "wrote:" in m.quoted_text and "wrote:" not in m.body_text

def test_outlook_quote_split():
    body, quoted = split_quoted("Attached.\n\nFrom: Juan\nSent: Monday\nTo: x\nSubject: y\n\nold")
    assert body == "Attached." and quoted.startswith("From: Juan")

def test_html_only_becomes_text():
    m = parse((F / "html_only.eml").read_bytes())
    assert "<" not in m.body_text and "Thanks & regards" in m.body_text

def test_iphone_heic_and_inline_logo():
    m = parse((F / "iphone_heic.eml").read_bytes())
    states = {p.filename: classify_part(p)[0] for p in m.parts}
    assert states["IMG_0001.HEIC"] == "skip"
    assert states["receipt.jpg"] == "read"
    assert [s for n, s in states.items() if n not in ("IMG_0001.HEIC", "receipt.jpg")] == ["skip_silent"]

def test_missing_message_id_uses_hash():
    assert parse((F / "no_message_id.eml").read_bytes()).message_id.startswith("sha256:")
```

- [ ] **Step 2: Run, expect FAIL.**
- [ ] **Step 3: Implement** `parse.py`.
- [ ] **Step 4: Run** → PASS.
- [ ] **Step 5: Commit** — `feat(mail): parse inbound replies`

---

### Task 5: Routing and sender check (pure)

**Files:**
- Create: `app/services/accounting/mail/routing.py`
- Test: `tests/test_aa_mail_routing.py`

**Interfaces:**
- `@dataclass Route: firm_id: UUID | None; thread_id: UUID | None; company_id: UUID | None; outcome: str  # "thread"|"new_thread"|"unmatched"|"drop"`
- `split_local(address: str, domain: str) -> tuple[str, str | None] | None` — `"h+code@domain"` → `("h", "code")`; other domains → `None`; lowercase.
- `route(*, envelope_to: str, parsed: ParsedMail, firm_by_handle: Callable[[str], UUID | None], thread_by_code: Callable[[str], tuple[UUID, UUID, UUID | None] | None], thread_by_message_id: Callable[[str], tuple[UUID, UUID, UUID | None] | None], companies_by_email: Callable[[UUID, str], list[UUID]]) -> Route` — lookups return `(thread_id, firm_id, company_id)`. Order exactly as spec §Addresses 1–4; a code whose thread's firm ≠ handle's firm falls through to step 2; In-Reply-To/References matches only within the handle's firm; reserved or unknown handle → `drop`. Our Message-IDs are `<uuid@domain>`; only those are looked up.
- `sender_ok(*, from_addr: str, dmarc: str, company_email: str, known_senders: set[str]) -> bool` — false on `dmarc == "fail"`; true if `from_addr` equals `company_email` (case-insensitive, non-empty) or is in `known_senders` (CCs we sent to + senders already accepted in the thread).

- [ ] **Step 1: Failing tests** — `test_code_and_handle_agree`, `test_code_from_other_firm_falls_through` (code belongs to firm B, handle is firm A, no headers → `unmatched` for A, never B's thread), `test_alias_handle_routes` (`firm_by_handle` resolves alias), `test_in_reply_to_same_firm_only`, `test_bare_handle_one_company` → `new_thread` with that company, `test_bare_handle_two_companies` → `unmatched`, `test_unknown_or_reserved_handle_drops`, `test_other_domain_drops`, `test_sender_unknown_still_routes_but_not_ok` (route `thread`, `sender_ok` False), `test_dmarc_fail_not_ok` (company email but `dmarc="fail"` → False).
- [ ] **Step 2: Run, expect FAIL.**
- [ ] **Step 3: Implement** `routing.py`.
- [ ] **Step 4: Run** → PASS.
- [ ] **Step 5: Commit** — `feat(mail): route replies to firm, company and thread`

---

### Task 6: Inbound route and ingest

**Files:**
- Create: `app/services/accounting/upload_ingest.py`, `app/services/accounting/mail/ingest.py`, `app/routers/inbound.py`, `scripts/mail_inbound_sample.py`
- Modify: `app/routers/accounting.py` (`create_upload` delegates to `upload_ingest`), `app/main.py` (include `inbound.router` at `/api/inbound` without `feature_gate`; body-limit row), `app/body_limit.py`, abuse middleware (allow the Worker's UA `aa-edge-mail/1`)
- Test: `tests/test_aa_mail_ingest.py`

**Interfaces:**
- `async upload_ingest.ingest_files(db, *, ent: UUID, company: AACompany, uploaded_by: UUID, files: list[UploadFile], shrunk: list[bool], source: str) -> tuple[UUID, int]` returns `(upload_id, fresh)`; caller commits then calls `pipeline.start_extraction` when `fresh`. Extracted from the body of `create_upload` (the company-known branch: stream, lock firm, re-check archive, dedupe with `filed_hashes`, add rows, `_assert_budget` equivalent `usage_service.assert_pending_page_budget`, audit `upload`/`create`). `create_upload` keeps its behaviour for both branches (existing upload tests stay green).
- `body_limit.BodySizeLimitMiddleware` route tuples gain an optional 5th element `public: bool = False`; when true the allowance applies without `authorized`. `authorized` also accepts `Inbound <secret>` (constant-time compare with `settings.inbound_secret`, non-empty).
- Body rows: `("POST", r"/api/inbound/email", False, 26 * 1024 * 1024)` (needs `Authorization: Inbound …`), `("POST", r"/api/pay/[^/]+/proof", True, 10 * 1024 * 1024 + 64 * 1024, True)` (public; used in Task 12).
- `POST /api/inbound/email`: headers `Authorization: Inbound <secret>`, `X-AA-Envelope-To`, `X-AA-Envelope-From`; body = raw MIME. 503 when `inbound_secret` empty; 401 on wrong secret; else `parse` in `to_thread` and `await mail_ingest.receive(raw, parsed, envelope_to)`; always `{"ok": true, "outcome": route.outcome}` once decided. Per-firm limiter `inbound_firm_limiter` 200/hour (over → `hold_reason="rate"`).
- `mail_ingest.receive(raw: bytes, parsed: ParsedMail, envelope_to: str) -> Route` — own `async_session`; resolve the firm before any user is bound (RLS hides `aa_firm_settings` until then) through a SQL function `aa_firm_by_mail_handle(text) RETURNS uuid`, created in `rls.py` as `SECURITY DEFINER` with `search_path` pinned, matching `mail_handle` or an alias and returning only the enterprise id; thread-by-code and thread-by-Message-ID lookups run after binding that firm, which is what keeps them firm-local; then `pipeline._bind_job_firm(db, firm_id)` and do everything else under RLS. Idempotent on `(enterprise_id, message_id_hdr)` (existing → return early). Writes `.eml` to `<root>/mail/<firm>/<thread>/<message>.eml` via `storage` root helper. Creates thread for `new_thread` (subject from mail, `kind="message"`) and an Unmatched thread (`company_id=None`) for `unmatched`. Attachments: `classify_part`; `read` parts go to `ingest_files` (each wrapped as `starlette.datastructures.UploadFile(file=BytesIO(data), filename=safe_filename(name))`, `shrunk=False`) when thread has a company, `sender_ok`, company not archived, and `usage_service.upload_budget_refusal` is `None`; otherwise saved under the message folder and `ingest_state="held"` with `hold_reason` (`sender|budget|archived|unmatched|rate`). Updates thread `last_message_at`, `last_direction="in"`, reopens a closed thread. Audits `mail_message` / `receive` as a system event (`user=None`, label `"Email from client"`).
- `scripts/mail_inbound_sample.py <file.eml> --to handle+code@autoaccounting.ph` posts to `http://localhost:8001/api/inbound/email` with the secret from env; refuses outside development.

- [ ] **Step 1: Failing tests** (fake session + monkeypatched `ingest_files`, `upload_budget_refusal`, `send`-free): `test_wrong_secret_401`, `test_secret_unset_503`, `test_duplicate_message_id_is_noop`, `test_unknown_sender_attachments_held` (`hold_reason == "sender"`, `ingest_files` not called), `test_budget_refusal_holds_files` (`hold_reason == "budget"`, route returns `ok`), `test_verified_reply_reads_files` (`ingest_files` called with only the `read` parts, `source="email"`, `ingest_state == "read"`), `test_closed_thread_reopens`, `test_body_limit_public_row` (middleware allows 9 MiB on `/api/pay/x/proof` without auth and 2 MiB elsewhere is refused).
- [ ] **Step 2: Run, expect FAIL.**
- [ ] **Step 3: Implement** in order: `upload_ingest` (rerun `tests/` upload-related suites after the refactor), body-limit change, `aa_firm_by_mail_handle` function, `mail/ingest.py`, `inbound.py`, script.
- [ ] **Step 4: Run** full backend suite → PASS. Manual: set `INBOUND_SECRET` in `.env`, recreate backend, send a sample to a thread created in Task 3 via the script, open `GET /mail/threads/{id}` → reply shown, PDF extracted into the company.
- [ ] **Step 5: Commit** — `feat(mail): receive replies and file their attachments`

---

### Task 7: Held files and Unmatched filing

**Files:**
- Modify: `app/routers/accounting_mail.py`, `app/services/accounting/mail/ingest.py`
- Test: `tests/test_aa_mail_routes.py`

**Interfaces:**
- `POST /mail/messages/{id}/add-files` → runs the held `read` parts (from the message folder) through `ingest_files` with the caller as `uploaded_by`; 409 when the thread has no company (`"File this conversation under a company first."`), company archived, or `ingest_state != "held"`; budget refusal → 402-style 409 with the usage message. Sets `ingest_state="added"`, attachment states `added`, `upload_id`. Audit `mail_message` / `add_files`.
- `POST /mail/threads/{id}/company {company_id}` → only for threads with `company_id IS NULL`; sets it, audit `mail_thread` / `file`. Response says how many held files can now be added.
- Both in ROUTES under `mail`; `upload` area also required for `add-files` (check `features.require_area(user, "upload")` in the handler).

- [ ] **Step 1: Failing tests** — `test_add_files_requires_company`, `test_add_files_only_when_held`, `test_file_unmatched_thread_once` (second call 409).
- [ ] **Step 2: Run, expect FAIL.** — [ ] **Step 3: Implement.** — [ ] **Step 4: Run → PASS.**
- [ ] **Step 5: Commit** — `feat(mail): add held reply files and file unmatched mail`

---

### Task 8: Notifications and search for mail

**Files:**
- Modify: `app/services/accounting/compute/notifications.py`, `app/routers/accounting_work.py`, `app/routers/accounting_search.py`, `app/services/accounting/schema.py` (`search_index_statements` trigram on `aa_mail_threads.subject`)
- Test: `tests/test_aa_notifications.py` (extend), `tests/test_aa_mail_routes.py`

**Interfaces:**
- `notifications.build(..., mail: list[dict] | None = None)` — each dict `{thread_id, company_id, company_name, subject, last_message_id}` for threads whose last message is inbound and newer than the person's `aa_mail_reads.last_read_at`; emits `Notification(key=f"mail:{thread_id}:{last_message_id}", kind="mail_reply", title=f"{company_name or 'Unmatched email'} replied", detail=subject, company_id=..., due_date=None, severity="normal")`. Only for people with the `mail` area (router passes `None` otherwise).
- Search group `"messages"` (`GROUP_AREA["messages"] = "mail"`): subject ILIKE / trigram, returns `{id, label: subject, sub: company_name, target: {view: "messages", company, thread}}`.

- [ ] **Step 1: Failing test** — `test_mail_reply_notification_key_changes_with_new_message` (two builds with different `last_message_id` give different keys; `mail=None` yields none).
- [ ] **Step 2–4: Run FAIL → implement → PASS.**
- [ ] **Step 5: Commit** — `feat(mail): reply notifications and search`

---

### Task 9: Billing schedule maths (pure)

**Files:**
- Create: `app/services/accounting/compute/billing_schedule.py`
- Test: `tests/test_aa_billing_schedule.py`

**Interfaces:**
- `FREQUENCIES = ("weekly", "biweekly", "monthly", "quarterly", "yearly")`
- `@dataclass(frozen=True) Rule: frequency: str; anchor: date; end_kind: str; end_date: date | None; end_count: int | None`
- `occurrence(rule: Rule, n: int) -> date` — n ≥ 0; weekly/biweekly add `7n`/`14n` days; monthly/quarterly/yearly add `n`/`3n`/`12n` months to the **anchor**, day clamped to month end.
- `occurrences(rule: Rule, *, start_index: int, until: date, limit: int = 400) -> list[tuple[int, date]]` — respects `end_date` (inclusive) and `end_count` (index < count).
- `next_dates(rule: Rule, created_count: int, today: date, n: int = 3) -> list[date]` — the next `n` occurrences with index ≥ `created_count` (preview).
- `due(rule: Rule, created_count: int, today: date) -> list[tuple[int, date]]` — indexes ≥ `created_count` with date ≤ today.
- `period_label(frequency: str, issue: date) -> str` — monthly `"January 2027"`, quarterly `"Q1 2027"`, yearly `"2027"`, weekly `"Jan 5 to Jan 11, 2027"`, biweekly `"Jan 5 to Jan 18, 2027"` (cross-year: `"Dec 29, 2026 to Jan 4, 2027"`).
- `expand(text: str, label: str) -> str` — replaces `{period}`.
- `rule_problem(rule: Rule) -> str | None` — bad frequency, end date before anchor, count < 1 or > 600.

- [ ] **Step 1: Failing tests**

```python
from datetime import date
from app.services.accounting.compute.billing_schedule import Rule, occurrence, due, next_dates, period_label

def r(freq, anchor, **kw):
    return Rule(freq, anchor, kw.get("end_kind", "never"), kw.get("end_date"), kw.get("end_count"))

def test_month_end_clamp_from_anchor():
    rule = r("monthly", date(2027, 1, 31))
    assert [occurrence(rule, i) for i in range(3)] == [date(2027, 1, 31), date(2027, 2, 28), date(2027, 3, 31)]
    assert occurrence(r("monthly", date(2028, 1, 31)), 1) == date(2028, 2, 29)

def test_biweekly_and_quarterly():
    assert occurrence(r("biweekly", date(2027, 1, 5)), 2) == date(2027, 2, 2)
    assert occurrence(r("quarterly", date(2026, 11, 30)), 1) == date(2027, 2, 28)

def test_end_by_date_inclusive_and_count():
    rule = r("monthly", date(2027, 1, 5), end_kind="date", end_date=date(2027, 3, 5))
    assert [d for _, d in due(rule, 0, date(2027, 12, 31))] == [date(2027, 1, 5), date(2027, 2, 5), date(2027, 3, 5)]
    assert len(due(r("weekly", date(2027, 1, 1), end_kind="count", end_count=2), 0, date(2027, 6, 1))) == 2

def test_due_skips_created():
    rule = r("monthly", date(2027, 1, 5))
    assert due(rule, 2, date(2027, 3, 10)) == [(2, date(2027, 3, 5))]
    assert next_dates(rule, 3, date(2027, 3, 10)) == [date(2027, 4, 5), date(2027, 5, 5), date(2027, 6, 5)]

def test_period_labels():
    assert period_label("monthly", date(2027, 1, 5)) == "January 2027"
    assert period_label("quarterly", date(2027, 5, 1)) == "Q2 2027"
    assert period_label("weekly", date(2026, 12, 29)) == "Dec 29, 2026 to Jan 4, 2027"
```

- [ ] **Step 2–4: Run FAIL → implement → PASS.**
- [ ] **Step 5: Commit** — `feat(billing): schedule maths`

---

### Task 10: Statements: totals, numbering, PDF, send, routes

**Files:**
- Create: `app/services/accounting/billing/__init__.py`, `billing/statements.py`, `billing/pdf.py`, `app/routers/accounting_billing.py`
- Modify: `app/main.py`, `app/services/features.py` (ROUTES → `billing`; writes guarded to `MANAGER_ROLES` in handlers)
- Test: `tests/test_aa_billing_statements.py`

**Interfaces:**
- `statements.clean_lines(lines: list[dict]) -> list[dict]` — 1..20 lines, `description` 1..200 chars (stripped), `amount` → `Decimal` ≥ 0.01 ≤ 99,999,999.99 quantized; `ValueError` with a user message otherwise.
- `statements.totals(lines: list[dict], add_vat: bool) -> tuple[Decimal, Decimal, Decimal]` — `(subtotal, vat, total)`, `vat = (subtotal * Decimal("0.12")).quantize(Decimal("0.01"), ROUND_HALF_UP)` when `add_vat`.
- `async statements.next_number(db, ent) -> str` — under `aa_firm_settings` row lock: `f"{prefix}{n:04d}"`, increments `next_statement_no`.
- `async statements.create(db, *, ent, company, lines, add_vat, issue_date, due_date, period_label, schedule_id=None, created_by=None) -> AABillingStatement` — status `draft`, `pay_token = secrets.token_urlsafe(32)`, lines stored after `expand(…, period_label)`.
- `async statements.send(db, stmt, *, user) -> None` — renders PDF, creates a mail thread (`kind="statement"`, subject `f"Billing statement {number} · {period_label}"`) on the company, body: amount, due date, `Pay Now: {public_app_url}/pay/{token}`, the not-official line; attaches `"{number}.pdf"`; sets `status="sent"`, `sent_at`, `thread_id`; on `EmailSendError` leaves `draft` and sets `send_error`. Refuses (ValueError) when company email is empty or archived, or status not `draft`.
- `pdf.render_statement(stmt, firm: dict, company: dict, methods: list[dict]) -> bytes` — PyMuPDF A4 using `books_pdf` fonts; header "BILLING STATEMENT", the not-official line under it and in the footer; QR images from `qr_path` scaled to 110 pt.
- Routes (`/api/accounting/billing/...`):
  - `GET /statements?status=&company_id=&offset=&limit<=50` → `{total, unpaid_total, overdue_total, statements: [StatementRow]}`; `StatementRow` includes derived `overdue: bool` (`status in (sent, proof_received)` and `due_date < today`).
  - `POST /statements` `{company_id, lines, add_vat, issue_date?, due_days?}` → draft; `GET /statements/{id}`; `GET /statements/{id}/pdf?preview=1`; `POST /statements/{id}/send`; `POST /statements/send-ready` (all drafts; returns `{sent, failed}`); `POST /statements/{id}/paid {paid_on, note}`; `POST /statements/{id}/void`; `GET /statements/{id}/proof` (file, staff only).
  - `GET/POST /schedules`, `PATCH /schedules/{id}` (lines, add_vat, frequency, anchor, end, due_days, auto_send, active), `DELETE /schedules/{id}` (only when `created_count == 0`, else 409 "Pause it instead"); each row returns `next_dates` and a `blocked: str | None` (`"No client email"`, `"Client archived"`, `"Paused"`).
  - `GET/PUT /settings` (billing_name, billing_address, billing_tin, statement_prefix ≤ 10 chars `[A-Z0-9-]`, default_due_days 0..120); `GET/POST /payment-methods` (multipart: label ≤ 80, details ≤ 500, optional QR image ≤ 5 MiB re-encoded to PNG via Pillow in `to_thread`), `PATCH`, `DELETE`, `GET /payment-methods/{id}/qr`.
  - Writes: owner/manager only (`require_manager` style guard), reads need the `billing` area. All audited.
- Body-limit row: `("POST", r"/api/accounting/billing/payment-methods", True, 5 * 1024 * 1024 + 64 * 1024)`.

- [ ] **Step 1: Failing tests** — `test_totals_with_and_without_vat` (`8000` → `(8000.00, 0.00, 8000.00)`; with VAT `(8000.00, 960.00, 8960.00)`), `test_clean_lines_rejects` (empty list, 21 lines, amount 0, blank description), `test_pdf_has_not_official_line` (render with fakes, `fitz.open(stream=…).get_page_text(0)` contains `This is not an official receipt or sales invoice.` and `BILLING STATEMENT`), `test_send_refuses_without_email`, `test_billing_routes_in_feature_table`.
- [ ] **Step 2–4: Run FAIL → implement → PASS.**
- [ ] **Step 5: Commit** — `feat(billing): statements, PDF, payment methods`

---

### Task 11: Running schedules (tick)

**Files:**
- Create: `app/services/accounting/billing/tick.py`
- Modify: `app/routers/inbound.py` (add `POST /api/internal/billing-tick`, same secret check; mount path `/api/internal`), `app/routers/accounting_billing.py` (lazy `run_firm` on GET statements/schedules, at most once per firm per 10 min per instance)
- Test: `tests/test_aa_billing_tick.py`

**Interfaces:**
- `CATCH_UP_DAYS = 7`
- `plan_runs(rule: Rule, created_count: int, today: date, auto_send: bool) -> list[tuple[int, date, bool]]` (pure) — `(index, issue_date, send_now)` for each `due(...)`; `send_now = auto_send and (today - issue_date).days <= CATCH_UP_DAYS`.
- `async run_firm(db, ent) -> dict` — selects active schedules with `next_run_on <= today` `FOR UPDATE SKIP LOCKED`; skips (records `last_error`) when blocked; per planned run creates the statement (`IntegrityError` on `(schedule_id, issue_date)` → savepoint rollback, count as already done), increments `created_count`, sends when `send_now`; sets `next_run_on` = next occurrence or `None` when ended. Returns `{created, sent, held}`.
- `async run_all() -> dict` — distinct firms with due schedules (`aa_billing_due_firms()` SECURITY DEFINER function returning enterprise ids with `active AND next_run_on <= current_date`), each in its own session bound via `_bind_job_firm`.
- Notifications: `notifications.build(..., billing: dict | None)` adds `billing_ready` (`key=f"billing:ready:{n}"`, "N billing statements ready to send") and `billing_failed`.

- [ ] **Step 1: Failing tests** — `test_catch_up_holds_old_occurrences` (auto_send, created 0, anchor 2027-01-05, today 2027-03-10 → Jan and Feb `send_now=False`, Mar `True`), `test_review_mode_never_sends`, `test_tick_is_idempotent_per_occurrence` (fake db whose second insert for the same `(schedule_id, issue_date)` raises `IntegrityError`; `run_firm` returns `created == 1` across two calls and `created_count` == 1), `test_ended_schedule_clears_next_run`.
- [ ] **Step 2–4: Run FAIL → implement → PASS.**
- [ ] **Step 5: Commit** — `feat(billing): daily schedule runner with catch-up rule`

---

### Task 12: Public Pay Now routes

**Files:**
- Create: `app/routers/pay_public.py`
- Modify: `app/main.py` (include at `/api/pay`, no auth, no feature gate but answers 404 when the firm's `billing` switch is off), abuse middleware unchanged (browsers pass)
- Test: `tests/test_aa_pay_public.py`

**Interfaces:**
- `GET /api/pay/{token}` → `{number, status: "open"|"proof_received"|"paid"|"void", firm: {name, address, tin}, client: {name, address}, issue_date, due_date, period_label, lines, subtotal, vat, total, methods: [{label, details, qr_url}], proof_submitted: bool, not_official: str}`; unknown token → 404 `"This link isn't valid."`. Token lookup through `aa_statement_by_token(text)` SECURITY DEFINER function returning `(id, enterprise_id)`; then bind the firm owner.
- `GET /api/pay/{token}/qr/{method_id}` → PNG (only methods of that firm).
- `POST /api/pay/{token}/proof` multipart one `file` (JPEG/PNG/PDF, ≤ 10 MiB): images re-encoded through Pillow (EXIF dropped) in `to_thread`, PDFs through `storage` checks; stored under `<root>/billing/<firm>/<statement>/proof.<ext>`; unique (`proof_path IS NULL` checked under row lock) else 409 `"We already have your proof of payment."`; void/paid → 409; sets `status="proof_received"`, `proof_at`; adds an inbound message to the statement's thread (`body_text="Payment proof uploaded on the Pay Now page."`, `sender_ok=True`, no ingest); audit `billing_statement` / `proof` as system event.
- Limiter `pay_ip_limiter` 10 requests / 10 min per `edge.client_ip` on POST, 60 on GET.

- [ ] **Step 1: Failing tests** — `test_unknown_token_404`, `test_second_proof_409`, `test_void_statement_refuses_proof`, `test_payload_has_not_official_line`.
- [ ] **Step 2–4: Run FAIL → implement → PASS.**
- [ ] **Step 5: Commit** — `feat(billing): public Pay Now page API`

---

### Task 13: Frontend: compose from Overview and documents

**Files:**
- Create: `frontend/src/types/mail.ts`, `frontend/src/lib/mail-api.ts`, `frontend/src/components/mail/EmailClientButton.tsx`, `frontend/src/components/mail/ComposeDialog.tsx`
- Modify: `CompanyOverviewPanel.tsx` (button beside "Open on the work board"), `DocumentPanel.tsx` ("Ask the client about this"), `types/index.ts` (`FeatureKey` += `"mail" | "billing"`)

**Interfaces:**
- `mailApi.send(companyId, body: MailSendIn): Promise<ThreadOut>`, `mailApi.threads(params)`, `mailApi.thread(id)`, `mailApi.setStatus(id, status)`, `mailApi.addFiles(messageId)`, `mailApi.fileThread(id, companyId)`. Types mirror Task 3/7 response shapes exactly.
- `<ComposeDialog company={CompanyLite} preset?: "missing" | "resend" | "wrong" refs?: Ref[] threadId?: string onSent(thread) />` — native `<dialog>`; template chips fill subject/body (*Missing documents* lists the Overview rows whose badge is "No documents" as `"{form} · {period}"`, passed in as `missing: string[]`); no company email → inline "Add the client's email" field that PATCHes the company first. Shows the server error text; "Not sent, try again" for a failed message.
- Hidden when `useFeatures()` has `mail` off; disabled with title "Email isn't set up yet." when the firm settings `mail_address` is null.

- [ ] **Step 1:** Implement types + API + dialog + buttons.
- [ ] **Step 2:** Run `npm run lint && npx tsc --noEmit` → no errors.
- [ ] **Step 3:** Manual (dev, `EMAIL_PROVIDER=console`): open Mabuhay Builders Overview → Email client → *Missing documents* lists the No-documents rows → Send → backend log shows `email_console_raw`.
- [ ] **Step 4: Commit** — `feat(mail): compose dialog on Overview and documents`

---

### Task 14: Frontend: Messages, Inbox, bell, firm address

**Files:**
- Create: `components/mail/ThreadList.tsx`, `components/mail/ThreadView.tsx`, `components/mail/MailHandleCard.tsx`, `app/accounting/inbox/page.tsx`
- Modify: `FolderTree.tsx` (leaf `view: "messages"` after Overview, unread badge from `GET /mail/threads?company_id=&box=unread` total), the accounting page view switch (render `ThreadList`+`ThreadView` for `view === "messages"`), `Sidebar.tsx` (`{ id: "inbox", label: "Inbox", icon: Envelope, href: "/accounting/inbox", roles: FIRM, feature: "mail" }`), `NotificationBell.tsx` (`target` for `mail_reply` → `/accounting?company=&view=messages&thread=`, `data-focus` on the thread), `lib/search-nav.ts` (`thread` param via `safeId`), `FirmSettingsCard.tsx` (embed `MailHandleCard`, owner edits), `tours/spots.ts` only if a stop is added (none required)

**Interfaces:**
- `ThreadView`: messages as chat bubbles (out right, in left), `whitespace-pre-wrap` text, "Show earlier messages" toggles `quoted_text`, "Sent from an address we don't know" badge when `!sender_ok`, attachment chips by state (`read`/`added` → "N files added → view" linking to the upload's documents; `held` → reason text + "Add these files to documents"; `skipped` → name + reason), reply box at bottom (calls `mailApi.send` with `threadId`), Close/Reopen. Polls the open thread every 30 s while the tab is visible.
- Inbox page: `className="lp ..."`, filters All / Unread / Unmatched / Closed, rows with company name; Unmatched rows have "File under company…" (`CompanyPicker`).

- [ ] **Step 1:** Implement.
- [ ] **Step 2:** `npm run lint && npx tsc --noEmit && npm run build` → success.
- [ ] **Step 3:** Manual: send from Task 13, post a reply with `scripts/mail_inbound_sample.py`, see bell → click → thread rings, reply visible, files added link works; unknown-sender sample shows held files, add them; bare-handle sample from an unknown sender appears in Unmatched, file it.
- [ ] **Step 4: Commit** — `feat(mail): messages, inbox, notifications, firm address`

---

### Task 15: Frontend: Billing page, schedule form, Overview card

**Files:**
- Create: `types/billing.ts`, `lib/billing-api.ts`, `components/billing/{StatementsTab,SchedulesTab,ScheduleForm,StatementForm,BillingSettings,BillingCard}.tsx`, `app/accounting/billing/page.tsx`
- Modify: `Sidebar.tsx` (`{ id: "billing", label: "Billing", icon: Receipt, href: "/accounting/billing", roles: ["admin","enterprise","manager"], feature: "billing" }`), `CompanyOverviewPanel.tsx` (`BillingCard`), `AuditTrail.tsx` labels

**Interfaces:**
- `ScheduleForm` matches the spec sketch: client picker, amount + description (default `"Accounting services – {period}"`), "+ Add another line", frequency chips (Weekly / Every 2 weeks / Monthly / Quarterly / Yearly), first statement date (default the next 5th), due days (default firm `default_due_days`), Ends (Never / On date / After N statements), "Send automatically" checkbox (default on), live "Next three:" from the server's `next_dates` after save and a client-side mirror before save (same clamp rule). First use with empty `billing_name` shows the "Your details" step inline (`BillingSettings` compact mode).
- `StatementsTab`: status filter, client filter, totals (`aa-amount`), "Send all ready", per row: PDF (opens `PdfPreview`), Send, Mark paid (date + note), Void, View proof (`useFilePreview`).
- `BillingCard`: `"₱8,000 monthly · next Jan 5 · 1 unpaid (₱8,000)"` or "Set up billing" (opens `ScheduleForm` prefilled with the company).

- [ ] **Step 1:** Implement.
- [ ] **Step 2:** `npm run lint && npx tsc --noEmit && npm run build` → success.
- [ ] **Step 3:** Manual: set up monthly billing anchored today with auto-send → open Billing (lazy tick) → one statement sent (console log), PDF preview shows the not-official line; anchor 40 days ago → past ones appear as drafts, notification "N billing statements ready to send".
- [ ] **Step 4: Commit** — `feat(billing): billing page, schedules and overview card`

---

### Task 16: Frontend: public Pay Now page

**Files:**
- Create: `frontend/src/app/pay/[token]/page.tsx`
- Modify: `lib/roles.ts` / `providers.tsx` AuthGate (treat `/pay/` as public like `/login`), `middleware.ts` (normal nonce CSP; `X-Robots-Tag: noindex`), `next.config.ts` only if needed

**Interfaces:**
- Page renders `GET /api/pay/{token}` without the auth token (plain `fetch`, not the axios instance), `.lp` root with `<AppFlow />`, statement summary, methods with QR images, one file input + Submit (`POST …/proof`), states: open / already submitted / paid / void / invalid link. The not-official line is shown under the total.

- [ ] **Step 1:** Implement. — [ ] **Step 2:** lint/tsc/build → success.
- [ ] **Step 3:** Manual: open the Pay Now link from the console email in a private window, upload a screenshot → statement shows "Proof received" in Billing, thread gets "Payment proof uploaded…", second upload refused.
- [ ] **Step 4: Commit** — `feat(billing): public Pay Now page`

---

### Task 17: Edge Worker, deploy and docs

**Files:**
- Modify: `deploy/cloudflare/worker.js`, `deploy/cloudflare/wrangler.toml`, `deploy/README.md`, `cloudbuild.yaml`, `CLAUDE.md`, `.env.example`
- Create: `scripts/mail_isolation_check.py`

**Interfaces:**
- Worker `email(message, env, ctx)`: `if (message.rawSize > 25 * 1024 * 1024) return message.setReject("Message too large")`; `fetch("https://" + ORIGINS["api.autoaccounting.ph"] + "/api/inbound/email", { method: "POST", body: message.raw, headers: { "authorization": "Inbound " + env.INBOUND_SECRET, "x-aa-origin": env.ORIGIN_SECRET, "x-aa-envelope-to": message.to, "x-aa-envelope-from": message.from, "user-agent": "aa-edge-mail/1", "content-type": "message/rfc822" } })`; non-2xx → `throw new Error("backend " + status)` (temporary failure, sender retries).
- Worker `scheduled(event, env, ctx)`: `ctx.waitUntil(fetch(…"/api/internal/billing-tick", { method: "POST", headers: { authorization, x-aa-origin, user-agent } }))`.
- `wrangler.toml`: `[triggers] crons = ["0 0 * * *"]` (08:00 Manila) and the `INBOUND_SECRET` secret note.
- `cloudbuild.yaml`: backend env `INBOUND_SECRET` from Secret Manager `AA_INBOUND_SECRET`.
- `deploy/README.md`: Email Routing (enable, catch-all → Worker `aa-edge`), DMARC record `v=DMARC1; p=none; rua=…` (owner fills), SES production access in `ap-southeast-2`, secret creation commands.
- `CLAUDE.md`: a **Client email** and a **Billing statements** gotcha paragraph (address scheme, routing order, held files, plain text only, tick + catch-up rule, Pay Now token, not-official wording) and the new env vars in the env list.
- `scripts/mail_isolation_check.py` (development only, like `extract_isolation_check`): two throwaway firms; posts a reply with firm A's thread code to firm B's handle; asserts it lands in B's Unmatched and A's thread is untouched; a Pay Now token from A can't read B's QR; cleans up in `finally`.

- [ ] **Step 1:** Implement Worker + config + docs + script.
- [ ] **Step 2:** `cd deploy/cloudflare && npx wrangler deploy --dry-run` → bundles without error; `docker compose exec backend python -m scripts.mail_isolation_check` → all checks pass.
- [ ] **Step 3:** Full verification: backend pytest + ruff, frontend lint/tsc/build all green.
- [ ] **Step 4: Commit** — `feat(mail,billing): edge email + cron handlers, deploy notes, docs`
