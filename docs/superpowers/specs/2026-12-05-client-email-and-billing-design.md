# Client email (with in-app replies) and scheduled billing statements

**Date:** 2026-12-05 · **Branch:** `client-email` (from `Dev`) · **Status:** draft for owner approval

## Why

Firms chase clients for missing pages, unreadable scans and wrong documents. Today that happens in Gmail / Viber,
outside AutoAccounting, so the request, the reply and the files the client sends back are scattered. The owner wants:

1. A quick **"Email client"** from the company Overview to ask about missing or wrong things.
2. Client **replies readable inside AutoAccounting**: no switching apps. Files attached to a reply go straight into
   that company's documents.
3. Every firm gets **its own address** (`mabuhay-cpas@autoaccounting.ph`), so with many firms a reply can only ever
   reach the firm it belongs to.
4. **Billing statements** the firm sends its own clients for its fees, scheduled (weekly, every 2 weeks, monthly,
   quarterly, yearly) until a date or a number of statements. Modelled on SnagStock's invoices (Invoices-Enhance
   branch: recurring sends, Pay Now page with QR codes, proof-of-payment screenshot), but **simpler to use**, and
   clearly marked **not an official invoice**.

**Success:** a staff member can ask a client for October's missing 2307 in under a minute, the client's reply with the
scan shows up in the company's Messages and the scan is read and filed, and a firm can set "bill Mabuhay ₱8,000
monthly on the 5th until Dec 2027" once and forget it.

## Goals / non-goals / anti-goals

**Goals:** send from the app; per-firm address; replies + attachments land in the right firm and company; a firm
Inbox and per-company Messages with unread counts; billing statements, one-off or on a schedule, emailed with a Pay
Now link; proof of payment comes back into the same thread.

**Non-goals (v1):** a general mail client (no composing to arbitrary non-client addresses beyond CC, no folders,
labels or search beyond the global search hook); rendering client HTML; SES bounce/complaint webhooks; posting the
firm's fee income to any books (the firm's own books aren't in the system); online payment gateways; partial
payments; Casper tools for mail/billing; a BIR-registered invoicing system.

**Anti-goals (failure even if it "works"):**
- A reply or attachment ever reaching a firm other than the one whose address it was sent to.
- A stranger able to push files into a firm's documents (page budget, junk in the books) by emailing a guessable
  address.
- Client-supplied HTML/script executing in the app.
- Anything that could be mistaken for a BIR official receipt / sales invoice.
- Double-billing a client because the scheduler ran twice or caught up badly.

## Constraints found in the project

- `aa_companies.email` already exists: the default "To". (`contact_number` too.)
- Outbound mail is SES (`services/email_service.py`, `ap-southeast-2`, autoaccounting.ph verified with DKIM), so any
  `@autoaccounting.ph` From works. It only sends plain text with `send_email`; we need `send_raw_email` (headers for
  threading, PDF attachment). **Prod SES must be out of the sandbox** to mail arbitrary clients (deploy step).
- autoaccounting.ph DNS is on Cloudflare Free with **no MX record**, so Cloudflare Email Routing (free) can take all
  inbound mail. The `aa-edge` Worker already exists (`deploy/cloudflare/`).
- The backend **scales to zero**; there is no scheduler (recurring JEs are a manual "Post due entries"). An
  in-process loop (SnagStock's approach) would never fire while idle.
- All `aa_*` tables are FORCE RLS keyed on the bound user → firm. Background work binds the firm owner
  (`pipeline._bind_job_firm`). New tables go in `rls._FIRM_TABLES`.
- Body caps: anonymous requests get 1 MiB (`main.py`), so the inbound and public proof routes need explicit
  allowances.
- New `/api/accounting` routes must be in `features.ROUTES` / `ALWAYS_ON` (`tests/test_features.py`). Per-person
  areas: `access.PERSONAL_KEYS`. Audits: `audit.record` + `audit.ENTITIES` + `AuditTrail.tsx` labels.
- Uploads go through `storage.stream_upload` → `AAUpload`/`AAFile` → `pipeline.start_extraction` (company known) and
  must respect `usage_service` budget checks and per-company sha256 duplicate drops.
- Every PDF button opens `PdfPreview` first.

## Approaches considered

**Inbound mail**
- **Cloudflare Email Routing → Email Worker → backend (chosen).** Catch-all `*@autoaccounting.ph` routed to an
  `email()` handler in `aa-edge`, which POSTs the raw MIME to the backend with a shared secret. Free, same vendor as
  DNS, one Worker we already deploy.
- SES receiving → S3 → SNS → backend: more pieces (bucket, topic, IAM, region support for receiving) for no gain.
- Gmail API polling (SnagStock's relay): needs a Google mailbox per firm; doesn't scale to many firms.

**Scheduling**
- **Cloudflare Worker cron trigger (chosen)**, once a day, calling an internal backend route with a secret. Plus a
  lazy catch-up when someone opens Billing (so dev and a missed cron still work).
- Cloud Scheduler → Cloud Run: works, another GCP piece to set up and secure.
- In-process loop: never runs while scaled to zero.

**Billing model**
- **One schedule per client company (chosen).** Clients are already in the databank (name, email, address, TIN).
- SnagStock's recipient bank + groups: a second client list to keep in sync; groups add a concept users don't need.

---

## Part 1: Client email

### Addresses

- Each firm has a **mail handle** in `aa_firm_settings.mail_handle` (unique, lowercase `[a-z0-9-]`, 3 to 40
  chars). It is made the first time it's needed from `users.organization_name` (slugified; `-2`, `-3` on clash), else
  from the owner's email local part. The owner can change it on Team → firm settings. Old handles are kept in
  `mail_handle_aliases` (JSONB list) so replies to old mail still route. Reserved handles are refused: `admin, support,
  help, info, noreply, no-reply, postmaster, abuse, hostmaster, webmaster, billing, hello, mail, security, root,
  api, www, team, sales, contact, privacy, legal, dmarc, bounce`.
- Outgoing mail: `From: "Mabuhay CPAs" <mabuhay-cpas@autoaccounting.ph>`,
  `Reply-To: mabuhay-cpas+<code>@autoaccounting.ph`, where `<code>` is the thread's random reply code (10 chars,
  lowercase base32, ~50 bits). `Message-ID: <msg-uuid@autoaccounting.ph>`; follow-ups in a thread set
  `In-Reply-To`/`References`.
- **Routing a reply** (pure function `mail_routing.route(local_part, headers, firm lookups)`):
  1. `handle+code`: find the thread by code **and** require its firm's handle (or an alias) to equal `handle`.
     Mismatch → treated as no code (never cross firms on the code alone).
  2. Else `In-Reply-To`/`References` contains one of our `Message-ID`s whose thread belongs to the handle's firm.
  3. Else bare `handle`: the sender's address equals exactly one live company's `email` in that firm → new thread on
     that company. Zero or several → the firm's **Unmatched** box.
  4. Unknown handle → dropped (logged without addresses). Mail to reserved handles is dropped too.

### Inbound pipeline

- Worker `email(message, env)`: refuse over 25 MiB (`message.setReject("Message too large")`), else POST
  `message.raw` to `https://<run.app backend>/api/inbound/email` with `X-AA-Origin` (existing secret) and
  `X-AA-Inbound: <INBOUND_SECRET>`, plus `X-AA-Envelope-To` (`message.to`) and `X-AA-Envelope-From`. On a non-2xx or
  network error, throw (Email Routing then sends a temporary failure, so the sending server retries). The cold start
  of the backend is fine within that.
- `POST /api/inbound/email` (outside `/api/accounting`, not user-authenticated, compare the secret with
  `hmac.compare_digest`, body cap 26 MiB for this route only when the secret header is present, else 1 MiB).
  Answers 200 for anything it has decided about (including drops), so only real failures cause retries.
- Parse with Python's `email` package (`policy.default`) in `asyncio.to_thread`. Idempotent on
  (`enterprise_id`, `Message-ID`); a missing Message-ID gets the SHA-256 of the raw bytes.
- The raw `.eml` is kept under `<ACCOUNTING_DIR>/mail/<firm>/<thread>/<message>.eml` (tax-record retention).
- **Body:** use `text/plain`; if only HTML, convert to text (strip tags, decode entities). Never store or render
  client HTML. Split off quoted history (`On … wrote:`, `>` lines, Outlook `From:` blocks) into `quoted_text`, shown
  behind "Show earlier messages". Body capped at 100 KB.
- **Sender check:** `sender_ok` is true when the From address equals the company's `email`, a CC we sent to in this
  thread, or a sender we already accepted in this thread; **and** the `Authentication-Results` header Cloudflare adds
  does not say `dmarc=fail`. `sender_ok=false` messages still show (marked "Sent from an address we don't know"), but
  their attachments are **held**.
- **Attachments:** each part with a filename or `Content-Disposition: attachment`. Accepted for reading: the types
  `stream_upload` accepts (`storage.ALLOWED_EXTS`: PDF, JPEG, PNG; an iPhone HEIC is skipped with "send it as a
  photo/JPEG"). Skipped and listed with a reason:
  other types ("Word files can't be read yet, ask for a PDF"), inline images referenced by `cid:` or under 20 KB
  (signature logos), encrypted PDFs `stream_upload` refuses.
  - If the thread has a company, the sender is OK, the company isn't archived and the firm's page budget allows
    (`upload_budget_refusal`): create one `AAUpload` (preselected company, `uploaded_by` = the staff member who
    started the thread, else the firm owner, `source="email"`), run each file through `stream_upload`, dedupe by
    sha256 like `create_upload`, then `pipeline.start_extraction`. The message stores `upload_id`.
  - Otherwise files are saved under the message's mail folder and the message shows **"Add these files to
    documents"** (staff action, re-runs the same path with the person as uploader, and a company pick if Unmatched).
- Audit: `mail_message` / `receive` (system event, label "Email from client"), plus the usual upload audit.
- Rate limit per firm: 200 inbound messages / hour (beyond that: keep the `.eml`, mark `held`, no auto-ingest).

### Sending

- `POST /api/accounting/companies/{id}/mail` `{to, cc[], subject, body, thread_id?, refs[]}` →
  new or existing thread, SES raw send in `to_thread`, store the outgoing message (`status sent|failed`, error code
  only). `to` defaults to the company email; it and `cc` are validated as addresses, max 5 CC. Per person 60
  sends/hour, per firm 500/day. 503 with "Email isn't set up" when `email_service.ready()` is false.
- `refs`: optional document links ({document_id, page}) added to the body as plain lines
  ("• Receipt from ABC Hardware, 12 Oct 2026, page 2"). **No firm files are attached to outgoing mail** in v1.
- Footer on every message: "Reply to this email to answer <firm name>. You can attach photos or PDFs to your reply."
- Console provider (dev): logged, stored as sent.
- Audit `mail_message` / `send`.

### Screens

- **Overview → "Email client"** button next to "Open on the work board". No company email → the button opens a
  small "Add the client's email" field first (saves to the company).
- **Compose dialog** (one screen): To, "Add CC", subject, body. Template chips fill subject + body, editable:
  - *Missing documents*: lists the periods the Overview shows as "No documents" (e.g. "1601-C · Oct 2026") plus a
    blank line for anything else.
  - *Please re-send*: "page N of <document> is cut off / blurry".
  - *Something looks wrong*: names the document and the field.
  The document panel gets **"Ask the client about this"**, opening the same dialog with that document as a ref and
  *Please re-send* / *Something looks wrong* preselected.
- **Company tree → "Messages"** leaf (unread badge): threads list → a thread as a chat (outgoing right, client left,
  attachment chips "3 files added → view" opening the upload's documents, held files with the add button, "Show
  earlier messages"). Reply box at the bottom (same send route with `thread_id`). Mark thread closed / reopen.
- **Sidebar → "Inbox"** (`/accounting/inbox`): all threads for the firm, newest first, filters All / Unread /
  Unmatched / Closed, company name on each row. Unmatched rows have "File under company…" (sets the thread's
  company; held files then offer to be added).
- **Notification bell**: kind `mail_reply` ("Mabuhay Builders replied: Re: Missing documents"), key carries the
  latest message id; target opens the thread (`data-focus` on it). Read state = `aa_mail_reads`.
- Global search: subject + counterpart address in a new "Messages" group (`GROUP_AREA` → `mail`).
- Team → firm settings: "Your email address: mabuhay-cpas@autoaccounting.ph" with Change.

### Data

```
aa_mail_threads   id, enterprise_id, company_id NULL (unmatched), subject, reply_code UNIQUE, status open|closed,
                  created_by NULL (system), last_message_at, last_direction in|out, created_at
aa_mail_messages  id, enterprise_id, thread_id, direction in|out, status sent|failed|received|held,
                  from_addr, to_addrs JSONB, cc_addrs JSONB, subject, body_text, quoted_text, message_id_hdr,
                  in_reply_to, sent_by NULL, sender_ok bool, attachments JSONB [{name, size, type, state
                  read|held|skipped|added, reason?, path?, file_id?}], upload_id NULL, eml_path, refs JSONB,
                  error_code, created_at;  UNIQUE (enterprise_id, message_id_hdr)
aa_mail_reads     user_id, thread_id, enterprise_id, last_read_at;  PK (user_id, thread_id)
aa_firm_settings  + mail_handle UNIQUE NULL, mail_handle_aliases JSONB, (billing columns below)
aa_uploads        + source TEXT default 'drop'  ('email' for reply attachments)
```

All new tables in `rls._FIRM_TABLES`; model + `schema.py` additive columns. Feature key **`mail`** (`FEATURES`,
`ROUTES`, `PERSONAL_KEYS`, `FeatureKey`, `_ACCESS_HELP`); any firm role may use it unless switched off for them.

---

## Part 2: Billing statements

### Wording

Every statement, email and the Pay Now page say **"Billing statement"** (never "invoice" or "receipt") and carry, in
the PDF header and email footer: **"This is not an official receipt or sales invoice. <Firm> will issue its BIR
official receipt / invoice separately."** Numbering `BS-0001` per firm (prefix editable).

### What the user does (kept to one form)

**Set up billing for a client** (Overview "Billing" card → "Set up billing", or Billing → New schedule):

```
Bill  [Mabuhay Builders Inc. ▾]
Amount  ₱ [ 8,000.00 ]   for  [ Accounting services – {period} ]     + Add another line
How often   (Weekly) (Every 2 weeks) (●Monthly) (Quarterly) (Yearly)
First statement on  [ Jan 5, 2027 ]      Due  [ 15 ] days after
Ends   (●Never)  ( ) On [date]   ( ) After [ 12 ] statements
[✓] Send automatically      (off = we prepare it and you click Send)
Next three: Jan 5 · Feb 5 · Mar 5, 2027                     [ Save ]
```

**One-off statement:** Billing → New statement: same top half (client, lines, due), Preview (PdfPreview), Send.

**First time only:** if the firm has no billing details, the form shows an inline "Your details" step: firm name on
statements (default `organization_name`), address, TIN (optional), and how clients pay (bank / GCash text + optional
QR image). Editable later under Billing → Settings.

### Schedule rules (pure `compute/billing_schedule.py`)

- Occurrences from the **first statement date** (anchor): weekly +7 d, every 2 weeks +14 d, monthly / quarterly /
  yearly = anchor day of month +1/+3/+12 months, clamped to the month's last day (anchor 31 → Feb 28/29, back to 31
  in March; computed from the anchor, never from the previous clamped date).
- Ends: never, on a date (inclusive), or after N statements (counts statements created by the schedule, voided ones
  included).
- `{period}` in a line description expands per frequency: monthly → "January 2027", quarterly → "Q1 2027"
  (calendar quarters by issue date), yearly → "2027", weekly / every 2 weeks → "Jan 5 to Jan 11, 2027" (the 7/14 days
  starting on the issue date). Editable text around it.
- `next_dates(schedule, n)` for the preview; `due(schedule, today)` returns the occurrence dates ≤ today not yet
  created.

### Running schedules

- Cloudflare cron on `aa-edge`: `0 0 * * *` (08:00 Manila) → `POST /api/internal/billing-tick` with origin +
  `X-AA-Inbound` secret. Also run for one firm (lazily, cheap) on `GET /api/accounting/billing/*` reads.
- Per due schedule, under its row lock (`FOR UPDATE SKIP LOCKED`), binding the firm owner: create one statement per
  due occurrence, `UNIQUE (schedule_id, issue_date)` makes a re-run harmless. Then advance `next_run_on`.
- **Catch-up rule:** an occurrence more than 7 days old when created is made as a draft even on auto-send, and a
  notification asks someone to send it. No client ever gets a burst of old statements unasked.
- Auto-send: send right away (below). A send failure leaves it `draft` with the error and a notification.
- Review mode: drafts + notification "3 billing statements ready to send" → Billing → Statements → "Send all ready".
- Paused / client archived / no client email: nothing created; the schedule row shows why.

### Sending a statement

- Rendered to PDF with PyMuPDF (`fitz`, already used by `books_pdf`): firm details, client name / address / TIN,
  number, issue and due dates, lines, total, payment instructions + QR, the "not an official receipt" line.
- Emailed through Part 1: a thread on the company, subject "Billing statement BS-0012 · January 2027", body with
  amount, due date and **Pay Now** link, PDF attached. Client replies land in that thread.
- VAT: none added by default. Optional "Add 12% VAT" per schedule / statement (shown as a separate line); the firm
  decides. No withholding computation.

### Pay Now page (from SnagStock, slimmed)

- `/pay/<token>` (public, outside AuthGate, `noindex`): the statement, the firm's payment methods (text + QR), and
  one "Upload proof of payment" box (one image or PDF, ≤ 10 MiB). Token = 256-bit random, per statement.
- Proof: re-encoded (images through PIL in `to_thread`, EXIF stripped; PDFs kept as-is after the `stream_upload`
  checks), stored under the firm's mail folder, status → `proof_received`, a message added to the statement's thread
  ("Payment proof uploaded"), notification. One proof per statement (unique); after it, the page says "We've got your
  proof, <firm> will confirm."
- Proofs are viewable only by firm staff with the `billing` area.
- Public routes `/api/pay/{token}` (GET) and `/api/pay/{token}/proof` (POST): per-IP limiter (10 / 10 min),
  abuse middleware allows browsers (it already blocks bot UAs), 10 MiB body allowance for the proof route only.
  Voided statements: the page says it was cancelled.

### Statuses

`draft → sent → proof_received → paid`, plus `void` (from draft or sent; keeps its number). **Overdue** is derived
on read (sent / proof_received and past due). "Mark paid" takes a date and optional note. Nothing posts to any books.

### Screens

- Sidebar **"Billing"** (`/accounting/billing`, owners and managers by default): tabs **Statements** (filter by
  status, client; Send all ready; totals for unpaid / overdue), **Schedules** (one row each: client, amount,
  frequency, next date, ends, auto/review, pause), **Settings** (firm details, payment methods + QR, number prefix,
  default due days).
- Company Overview **Billing card**: "₱8,000 monthly · next Jan 5 · 1 unpaid (₱8,000)" or "Set up billing".

### Data

```
aa_billing_schedules  id, enterprise_id, company_id, lines JSONB [{description, amount}], add_vat bool,
                      frequency weekly|biweekly|monthly|quarterly|yearly, anchor_date, end_kind never|date|count,
                      end_date NULL, end_count NULL, due_days, auto_send bool, active bool, next_run_on NULL,
                      created_count int, last_error, created_by, created_at, updated_at
aa_billing_statements id, enterprise_id, company_id, schedule_id NULL, number, status, issue_date, due_date,
                      period_label, lines JSONB, subtotal NUMERIC(14,2), vat NUMERIC(14,2), total NUMERIC(14,2),
                      pay_token UNIQUE, thread_id NULL, sent_at, paid_at, paid_note, proof_path, proof_at,
                      send_error, voided_at, created_by NULL, created_at;
                      UNIQUE (enterprise_id, number), UNIQUE (schedule_id, issue_date)
aa_payment_methods    id, enterprise_id, label, details, qr_path NULL, position, created_at
aa_firm_settings      + billing_name, billing_address, billing_tin, statement_prefix ('BS-'), next_statement_no,
                      default_due_days (15)
```

Amounts are server-computed `Decimal` (client math never trusted). Number allocation under the firm settings row
lock. Feature key **`billing`** (writes: owner/manager; employees only with the area granted, read-only). Audit
entities `billing_schedule`, `billing_statement`, `payment_method`.

---

## Security summary

- Inbound and cron routes: secret header compared in constant time, plus the existing origin lock. No user token,
  RLS bound to the routed firm's owner only after routing.
- Firm isolation: code + handle must agree; In-Reply-To only matches threads of the handle's firm; Unmatched never
  guesses; foreign ids answer 404.
- Files from unknown senders are held; per-firm inbound rate limit; budget checks before reading.
- Plain text only for client content; React escapes it. Attachment names sanitized for disk.
- Logs never carry addresses, subjects or bodies (counts and ids only), like `email_service`.
- Public pay routes expose one statement per 256-bit token; proofs never public.

## Testing

Pure tests (no DB / network): routing (code+handle agree, mismatch, alias, In-Reply-To, bare handle with 0/1/2
company matches, reserved, unknown), MIME parsing fixtures (Gmail, Outlook, iPhone; HTML-only; quoted-history split;
inline logos skipped; oversized body), sender check, handle slugify + reserved list, schedule occurrences (month-end
clamp, Feb, leap year, every 2 weeks, end by date / count, catch-up draft rule), `{period}` labels, statement totals,
feature `ROUTES` coverage. A dev script `python -m scripts.mail_inbound_sample <file.eml> --to handle+code` posts a
sample to the inbound route. `scripts.mail_isolation_check` in the style of the Extract one: two firms, a reply with
firm A's code to firm B's handle never lands in either thread.

## Deploy steps (not code)

Cloudflare: enable Email Routing on autoaccounting.ph (adds MX + SPF), catch-all → Worker `aa-edge`; add the cron
trigger; Worker secret `INBOUND_SECRET`; `INBOUND_SECRET` in Secret Manager (`AA_INBOUND_SECRET`) and cloudbuild.
SES: request production access in `ap-southeast-2`; add a DMARC record for the domain.

## Left to the builder

File / component names; exact template wording; how the quoted-history splitter is tuned; PDF layout; whether the
Messages chat polls (suggest 30 s while open) or refreshes on focus.
