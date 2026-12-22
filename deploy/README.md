# Deploying AutoAccounting

Production runs the same way as SnagStock: both apps on **Cloud Run** in `asia-southeast1` (Singapore), the database
on **Supabase** (plain hosted Postgres behind its transaction pooler), client documents in a **Cloud Storage bucket**
mounted into the backend, and our own nightly `pg_dump` to Cloud Storage.

```
browser ──> aa-frontend (Cloud Run, Next.js)        scale to zero, ≤ 3 instances
   └──────> aa-backend  (Cloud Run, FastAPI)        scale to zero, 1 instance max
              ├─ /data  = gs://<project>-uploads    ACCOUNTING_DIR, versioned
              ├─ Supabase pooler :6543 as aa_app    NOBYPASSRLS, so FORCE RLS really filters
              ├─ Gemini API                         extraction
              └─ DashScope (hosted Qwen)            assistant, once a key is set
aa-db-backup (Cloud Run Job, 03:00 Manila) ── pg_dump as postgres ──> gs://<project>-db-backups
```

| File | What it does |
|---|---|
| `deploy/config.sh` | Project, region, names, public URLs, OAuth client ID (nothing secret) |
| `deploy/supabase-setup.sql` | Creates the `aa_app` role, pg_trgm, and locks out the Data API roles |
| `deploy/setup-gcp.sh` | One-time GCP setup: APIs, registry, buckets, service accounts, secrets, IAM, backup job + schedule |
| `deploy/deploy.sh` | Builds and deploys both services through `cloudbuild.yaml` |

Rough monthly cost at low traffic: Cloud Run ≈ $0–5, buckets + backups ≈ $1, Cloud Build within the free
120 min/day, Supabase free (or Pro $25), plus Gemini usage.

## 1. Google Cloud project

1. Edit `deploy/config.sh`: `PROJECT_ID` (globally unique), `GOOGLE_CLIENT_ID`, `BOOTSTRAP_ADMIN_EMAIL`.
2. `gcloud auth login`, then create the project and link billing (setup-gcp.sh stops and prints the commands if the
   project has no billing yet).

## 2. Supabase

1. New project, region **Southeast Asia (Singapore) `ap-southeast-1`**. Save the database (postgres) password.
2. **Integrations → Data API: turn it off** (no exposed schemas, "automatically expose new tables" off). We don't
   use Supabase Auth, Storage, Realtime or REST; it is plain Postgres here.
3. SQL editor: paste `deploy/supabase-setup.sql`, replace `CHANGE_ME` with `openssl rand -hex 24`, run it.
   Check `postgres` shows `rolbypassrls = true` and `aa_app` shows `false`.
4. **Connect → Connection pooler**: note the pooler host (`aws-0-ap-southeast-1.pooler.supabase.com` or similar) and
   the project ref. The two connection strings setup-gcp.sh asks for:

   ```
   AA_DATABASE_URL   postgresql+asyncpg://aa_app.<ref>:<aa_app password>@<pooler host>:6543/postgres
   AA_DB_BACKUP_URL  postgresql://postgres.<ref>:<postgres password>@<pooler host>:5432/postgres
   ```

   The backup job always connects with `sslmode=verify-full` against the Supabase CA (secret `AA_SUPABASE_CA`,
   created by setup-gcp.sh from `backend/certs/supabase-prod-ca-2021.crt`, mounted at `/certs/supabase-ca.crt`).
   Projects set up before 2026-11-06: re-run `bash deploy/setup-gcp.sh` to add the CA and update the job, then
   rotate the `postgres` password (the old job connected without verifying the server).

   The app URL must say `postgresql+asyncpg://` and carry no `?sslmode=` (asyncpg rejects it); SSL is forced by
   `start.sh` and verified with `backend/certs/supabase-prod-ca-2021.crt`. Port 6543 switches the app into
   transaction-pooler mode by itself (`database.py`).

Free tier: 500 MB database, no backups of its own (ours run nightly), pauses after 7 days without activity (the
nightly backup connects every night). Move to Pro before the firm's data outgrows it.

## 3. Google Cloud resources

```bash
bash deploy/setup-gcp.sh
```

It prompts for the two Supabase URLs, the Gemini key and the DashScope key (secrets it already has are
skipped), and generates `AA_JWT_SECRET`. Re-running it is safe.

## 4. Deploy

```bash
bash deploy/deploy.sh
```

The first deploy takes ~10 minutes. On boot the backend creates the `aa_*` tables, columns and RLS policies
(`startup_migrations`), then `alembic upgrade head`.

Then in the **Google Cloud console → APIs & Services → Credentials → the OAuth web client**, add the frontend URL
(printed by deploy.sh, `https://aa-frontend-<number>.asia-southeast1.run.app`) to *Authorized JavaScript origins*.
Sign in with `BOOTSTRAP_ADMIN_EMAIL`; that account becomes the platform admin.

**Before deploying the spaces branch (required).** The memberships backfill turns staff accounts with `is_active = false`
and no `platform_disabled_at` back on (their deactivation moves to the membership), which erases the signal
`platform_disabled_backfill` uses to tell a legacy individual platform disable from a firm deactivation. So, first, against
prod: `python -m app.services.platform_disabled_backfill --dry-run`, and if it would restrict anyone, run it for real (no
`--dry-run`). Only then deploy. (The code does not guard this: the backfill keeps no record that it ran, so the step is manual.)
Deploy at a quiet time: during the swap the old revision may still serve requests and attach people through old routes
without a membership. On start the new backend logs `spaces.unmembered count=<n> ids=<first 20>` for anyone with a role
but no live membership and repairs those with no membership row at all (never someone whose memberships were removed).
After deploy, run the count check below; if it differs from `users`, look for that log line, and for any remaining
person add the membership by hand (or re-save their role on Platform admin).
The other way round matters more: a removal, demotion or access change the old revision made during the swap lands on
`users` only, and the live membership keeps the old access. Don't change teams while the deploy runs. On every start
the backend logs `spaces.mirror_mismatch count=<n> ids=<first 20>` (error level, ids only) for people whose `users` row
contradicts a live membership with nothing matching it; for each id, remove or downgrade the membership on the Team
page (or by hand), since memberships are what grant access. The log never changes anything itself. If the new
revision fails readiness or is rolled back after its first start, the old one keeps serving with memberships already
filled: check the log again after the next good start.

**Spaces and invites (first deploy of this branch).** On first start the backend backfills `memberships` from the existing
`users.role` / `enterprise_id` (one-time, idempotent): afterwards check that every firm owner, manager and employee has one
live row (`select role, count(*) from memberships where removed_at is null group by 1`) and that the counts match `users`.
Before the first deploy, run the isolation check once against a NOBYPASSRLS role on a development database, since it proves
the new `app.current_firm_id` policies: create a throwaway role (`CREATE ROLE aa_iso NOLOGIN NOBYPASSRLS`, `GRANT USAGE ON
SCHEMA public`, `GRANT SELECT ON ALL TABLES IN SCHEMA public`), then `docker compose exec -e ISOLATION_DB_ROLE=aa_iso backend
python -m scripts.spaces_isolation_check` and expect every line `OK` (it refuses non-development environments); drop the role after.

## 5. Check it

```bash
source deploy/config.sh
gcloud run services logs read aa-backend --project $PROJECT_ID --region $REGION --limit 50
#   look for: db_config pooler=transaction ssl=require verify=True
gcloud run jobs execute aa-db-backup --project $PROJECT_ID --region $REGION --wait
gcloud storage ls -l gs://$BACKUPS_BUCKET/nightly/
```

Then upload a receipt and confirm it is extracted and filed.

**Restore test** (a backup you've never restored doesn't count):

```bash
LATEST=$(gcloud storage ls gs://$BACKUPS_BUCKET/nightly/ | sort | tail -1)
gcloud storage cp "$LATEST" /tmp/aa.dump
docker run -d --name aa-restore -e POSTGRES_PASSWORD=x postgres:17 && sleep 5
docker cp /tmp/aa.dump aa-restore:/tmp/aa.dump
docker exec aa-restore psql -U postgres -c "CREATE ROLE aa_app"
docker exec aa-restore pg_restore -U postgres -d postgres --no-owner /tmp/aa.dump
docker exec aa-restore psql -U postgres -c "select count(*) from aa_documents"
docker rm -f aa-restore
```

## Domain and Cloudflare

autoaccounting.ph is registered at Porkbun with Cloudflare's nameservers (zone on the Free plan). DNS: `@`, `www` →
`aa-frontend-<number>.asia-southeast1.run.app`, `api` → `aa-backend-…run.app`, all proxied, plus the Search Console
TXT. Cloud Run picks the service by Host and Cloudflare Free can't rewrite it (Origin Rules' host override is
Enterprise-only), so the Worker `aa-edge` (`deploy/cloudflare/`) fetches the run.app URL itself and adds:

- `X-AA-Origin`: the shared secret (`AA_ORIGIN_SECRET`; the Worker's `ORIGIN_SECRET` secret). The backend has it as
  `ORIGIN_SECRET` (cloudbuild.yaml). The lock that closes the run.app URLs (403 without the header; `/api/health`
  stays open for probes) is `ORIGIN_LOCK=true` on the backend plus `ORIGIN_SECRET` on the frontend
  (`src/middleware.ts`), both set in cloudbuild.yaml.
- `X-AA-Client-IP`: the visitor's IP, trusted by the backend only alongside the secret (`app/edge.py`).
- HSTS on every response.

No certificate on our domain comes from Google (Cloudflare's edge certificate in front, run.app's own behind), so
nothing needs renewing. Zone settings: Always Use HTTPS, minimum TLS 1.2, rate limit 20 requests / 10 s per IP on
`/api/auth/` (block 10 s). Bot Fight Mode is off: on Free it can't be skipped for the API and blocks XHR calls.
Cloudflare Free refuses request bodies over 100 MB, so a drop is capped at 95 MB (`MAX_DROP_MB`).

```bash
cd deploy/cloudflare && npx wrangler deploy                      # after editing worker.js
gcloud secrets versions access latest --secret AA_ORIGIN_SECRET --project $PROJECT_ID \
  | npx wrangler secret put ORIGIN_SECRET                         # after rotating the secret (then redeploy Cloud Run)
```

Workers Free allows 100k requests a day; if the dashboard shows traffic near it, move to Workers Paid ($5/month).
To bypass Cloudflare in an emergency: unset the services' `ORIGIN_SECRET` (redeploy without it), then put Porkbun's
nameservers back and recreate Cloud Run domain mappings.

## Client email and billing (Email Routing, cron, SES)

Inbound client replies and the daily billing run both come through the `aa-edge` Worker (`email()` and `scheduled()`
in `deploy/cloudflare/worker.js`), authenticated to the backend by one shared secret, `INBOUND_SECRET`
(`Authorization: Inbound <secret>`, on top of `X-AA-Origin`). Nothing here was deployed by the code change. **Create
`AA_INBOUND_SECRET` before pushing to prod; the deploy fails without it** (`setup-gcp.sh` now creates it, or use
step 1). Do these once, in order:

1. **Secret.** Create it in Secret Manager and give the Worker the same value (`cloudbuild.yaml` already maps
   `AA_INBOUND_SECRET` to the backend's `INBOUND_SECRET`; without the secret both routes answer 503):
   ```bash
   openssl rand -base64 36 | tr -d '\n' | gcloud secrets create AA_INBOUND_SECRET --project $PROJECT_ID \
     --replication-policy automatic --data-file=-
   gcloud secrets add-iam-policy-binding AA_INBOUND_SECRET --project $PROJECT_ID \
     --member "serviceAccount:aa-backend@$PROJECT_ID.iam.gserviceaccount.com" --role roles/secretmanager.secretAccessor
   gcloud secrets versions access latest --secret AA_INBOUND_SECRET --project $PROJECT_ID \
     | (cd deploy/cloudflare && npx wrangler secret put INBOUND_SECRET)
   ```
2. **Deploy the backend** (push to `prod`), **then the Worker**: `cd deploy/cloudflare && npx wrangler deploy`. The
   `[triggers] crons = ["0 0 * * *"]` entry in `wrangler.toml` registers the daily tick (00:00 UTC = 08:00 Manila).
3. **Email Routing.** Cloudflare dashboard → autoaccounting.ph → Email → Email Routing → Enable (it adds the MX and SPF
   records itself). Routing rules → **Catch-all address → Send to a Worker → `aa-edge`**, action enabled. Keep the
   existing SES DKIM records; if SPF is edited by hand it must include both `_spf.mx.cloudflare.net` and
   `amazonses.com`.
4. **DMARC.** Add a TXT record `_dmarc.autoaccounting.ph` = `v=DMARC1; p=none; rua=mailto:<owner fills in>`. The
   backend holds a reply's attachments when the receiving side's `Authentication-Results` doesn't say `dmarc=pass`,
   so senders without DMARC alignment are shown but their files wait for a staff click.
5. **SES production access** in `ap-southeast-2` (SES console → Account dashboard → Request production access).
   Until it is granted SES only mails verified addresses, so "Email client" and statement sends to real clients
   fail (the message is stored as failed and the statement stays a draft).
6. **Check the authserv-id.** The backend trusts only the `Authentication-Results` header whose authserv-id equals
   `MAIL_AUTHSERV_ID` (default `mx.cloudflare.net`, not verified against Cloudflare's documentation). Send a test
   email from a Gmail address to `<a firm handle>@autoaccounting.ph`, open the stored `.eml` under
   `/data/mail/<firm id>/<thread id>/` and read the top `Authentication-Results:` line. If its first token differs from
   `mx.cloudflare.net`, set `MAIL_AUTHSERV_ID` on the backend to it (`deploy/config.sh` / cloudbuild env) and redeploy;
   the same test shows whether `dmarc=pass` appears, which decides whether first replies from a client get their
   attachments filed automatically or held.
7. **Smoke test.** Send the test email to `<handle>+<code>@autoaccounting.ph` of a real thread: it should appear in the
   thread within seconds (a cold backend adds a few; Email Routing retries on a 5xx). Tail the Worker with
   `npx wrangler tail`. The cron can be run by hand from the Worker's page (Triggers → Cron → Test).

Pay Now links use the first `FRONTEND_URL` origin as their host.

## Polar plans (subscriptions)

The firm plans (Pro, Max, Company, page packs) are sold through Polar. The code is inert until a token is set: an empty
`POLAR_ACCESS_TOKEN` makes the Plans page say "Billing isn't set up yet" (trials still work) and an empty
`POLAR_WEBHOOK_SECRET` makes `POST /api/polar/webhook` answer 503. **Create both secrets before pushing to prod; the
deploy fails without them** (`setup-gcp.sh` creates them and prompts for the values). Secret Manager can't hold an empty
value, so until Polar is ready store the literal `unset` in both; the backend reads `unset` (or an empty value) as not
set, so billing stays inert:

```bash
printf 'unset' | gcloud secrets create AA_POLAR_ACCESS_TOKEN  --project $PROJECT_ID --replication-policy automatic --data-file=-
printf 'unset' | gcloud secrets create AA_POLAR_WEBHOOK_SECRET --project $PROJECT_ID --replication-policy automatic --data-file=-
```

**Sandbox in production** hands out nothing real: with `POLAR_SERVER="sandbox"` on the production backend, only the
firms in `POLAR_SANDBOX_FIRMS` (`deploy/config.sh`, comma-separated firm ids; set it to your own test firm while the
sandbox runs in prod) can use billing. A push to `prod` deploys through the `aa-prod-deploy` trigger, whose
substitutions come from the trigger, not `config.sh`: set `_POLAR_SANDBOX_FIRMS` on the trigger too, or a push
deploy clears the list (fails safe: nobody can use billing until it is set again). Every other firm sees "Billing isn't set up yet", and the webhook records their
events as `sandbox_not_allowed` without applying them. For go-live, clear `POLAR_SANDBOX_FIRMS` and switch to
production (step 6).

Do sandbox first, in order:

1. **Sandbox.** `POLAR_SERVER="sandbox"` in `deploy/config.sh` (the default; `sandbox-api.polar.sh`). In the Polar
   sandbox dashboard create an **Organization Access Token** and a **webhook endpoint** at
   `https://api.autoaccounting.ph/api/polar/webhook` (the api host: the Worker routes `/api` only there; format:
   Standard Webhooks) with the events `subscription.created`,
   `subscription.active`, `subscription.updated`, `subscription.canceled`, `subscription.uncanceled`,
   `subscription.revoked`, `order.paid` and `order.refunded` (without it a refunded customer keeps the plan and is
   billed again: Polar doesn't end a subscription on a refund, we do). API version `2026-10`. Token scopes:
   `products:write`, `checkouts:write`, `customer_sessions:write`, `subscriptions:read`, `subscriptions:write`,
   `discounts:write` (the credit for unused days on an upgrade). Polar shows the endpoint's secret once.
   Two settings: **preview access** on (sandbox: Settings → Billing; production: a paid Polar plan), since upgrades use
   the `reset` proration, which is in preview, and without it upgrades fail; and **Allow plan changes** off (Settings →
   Customer Portal), since a change made there skips the charge today.
2. **Secrets.** Store them in Secret Manager (use `versions add` if the secret already exists):
   ```bash
   printf '%s' '<token>'  | gcloud secrets create AA_POLAR_ACCESS_TOKEN  --project $PROJECT_ID --replication-policy automatic --data-file=-
   printf '%s' '<secret>' | gcloud secrets create AA_POLAR_WEBHOOK_SECRET --project $PROJECT_ID --replication-policy automatic --data-file=-
   gcloud secrets add-iam-policy-binding AA_POLAR_ACCESS_TOKEN  --project $PROJECT_ID \
     --member "serviceAccount:aa-backend@$PROJECT_ID.iam.gserviceaccount.com" --role roles/secretmanager.secretAccessor
   gcloud secrets add-iam-policy-binding AA_POLAR_WEBHOOK_SECRET --project $PROJECT_ID \
     --member "serviceAccount:aa-backend@$PROJECT_ID.iam.gserviceaccount.com" --role roles/secretmanager.secretAccessor
   ```
   `cloudbuild.yaml` maps them to `POLAR_ACCESS_TOKEN` / `POLAR_WEBHOOK_SECRET` and passes `POLAR_SERVER`. Redeploy.
3. **Products.** Inside the backend container (or any shell with the same env and the DB URL):
   `python -m scripts.polar_setup --server sandbox --dry-run` prints the nine product bodies; then without
   `--dry-run` creates them and writes their ids to `plans.polar_product_ids`. It refuses to run twice.
4. **Webhook path.** The webhook must reach the backend through the public domain (the `aa-edge` Worker adds
   `X-AA-Origin`); `ORIGIN_LOCK` refuses direct hits on the Cloud Run URL. Polar's "Send test event" should answer 200.
5. **Test checkout** (from a firm listed in `POLAR_SANDBOX_FIRMS` when this runs on prod) in the sandbox with Polar's test card (`4242 4242 4242 4242`, any future expiry and CVC): start a
   trial, open Plans, subscribe, and check the plan and page meter change; try a seat add and a page pack.
6. **Production.** Repeat 1-4 with a production-organisation token and endpoint (new secret versions), set
   `POLAR_SERVER="production"` and `POLAR_SANDBOX_FIRMS=""`, redeploy, then run `python -m scripts.polar_setup --server production` once. The
   sandbox product ids in `plans` must be cleared first (`UPDATE plans SET polar_product_ids = '{}'`), since the script
   refuses plans that already have ids.
7. **Flip `SELF_SERVE_SPACES="true"` last** (`deploy/config.sh`, redeploy). It opens trials and "Start your own space"
   to everyone; until then the homepage's "Start free trial" signs people in but `/pending` has nothing to start.

Pre-deploy order from the spaces branch still applies. Existing firms become `custom` (no end date) on the first start
after deploy; review them on Platform admin → Plans. **Set each Custom firm's seats on Platform admin → Plans** (seats
= current members, so invites need more): a Custom firm with no free seat is refused "No free seat. Ask AutoAccounting
to add a seat." and can't buy one itself.

**Webhook retries.** Only retryable failures answer 503 so Polar sends the event again: Polar unavailable (transport,
5xx, 429, 401), database connection trouble, deadlocks / serialization failures, a repeat another delivery is still
applying (unprocessed, under 10 minutes old) and a failed outcome write. Everything else is recorded and answers 200:
Polar refusing the request (`polar_404`, …), integrity errors and bugs (`failed:<Class>`), unappliable events. A
retryable failure on the 5th attempt is recorded `gave_up:<reason>` (200), so one bad event can't get the endpoint
disabled by Polar. Platform admin → Plans lists "Billing events with errors" with a **Replay** button (re-applies the
stored event once). Polar subscriptions an event leaves behind (an old plan replaced by a new one) are stored on the
firm's row with the apply and cancelled at their period end after the response; a failed cancel is retried on the
owner's next Plans page visit or the firm's next event (at most every 10 minutes), and the Plans page says "An old
Polar plan is still billing. Manage billing to cancel it." until Polar reports it cancelled.

## Assistant (hosted Qwen)

On DashScope (`ASSISTANT_LLM_BASE_URL` / `ASSISTANT_LLM_MODEL` in `deploy/config.sh`, key in
`AA_ASSISTANT_LLM_API_KEY`). Rotate the key with
`printf '%s' '<key>' | gcloud secrets versions add AA_ASSISTANT_LLM_API_KEY --project $PROJECT_ID --data-file=-`
and redeploy. An empty base URL turns it off ("not configured"); the `assistant` switch on Platform admin hides it.

## Operating notes

- **Background jobs.** Extraction runs as an in-process task after the upload request returns, so the backend
  keeps its CPU between requests (`--no-cpu-throttling`, instance-based billing while an instance is up; it still
  scales to zero). With request-based CPU the job only advanced during the 2 s polls and a one-page receipt took
  minutes. A job killed by scale-in or a deploy is resumed on the next read of that upload
  (`jobs.stale_action`: no progress for 30 min → resume; older than 24 h → failed, re-drop). On shutdown the
  backend dates its unfinished uploads back so they resume at once (`pipeline.release_running`).
- **Idle cost.** Every wake-up bills the backend's 2 vCPU + 4 GiB for ~15 idle minutes before scale-in, so only
  people should wake it: the frontend doesn't ping it on boot (bots on the homepage start frontend instances), and
  the edge Worker answers non-`/api/` paths on `api.` itself (scanners). `/login` and the app call it as they open.
- **Upload compression.** Up to 3 PDFs compress at once (`compress.PDF_WORKERS`, 768 MB cap each), which is
  why the backend has 4 GiB. Lower the workers before lowering `--memory`.
- **One backend instance.** Rate limiters and per-firm job slots are in memory. Raising `--max-instances` multiplies
  them; move them to Postgres/Redis first.
- **Uploads bucket.** Versioned with 30-day noncurrent retention + 30-day soft delete. No retention lock: the app
  deletes duplicates and renames compressed copies, which a locked bucket refuses. Tax records stay because the app
  keeps them, not because the bucket forces it.
- **Backups.** `nightly/` kept 30 days; the 1st of each month also goes to `monthly/` (Coldline after 30 days,
  kept 6 years).
- **Taking the API offline:** `gcloud run services update aa-backend --ingress internal` (`--ingress all` to reopen).
- **Rollback:** `gcloud run services update-traffic aa-backend --to-revisions <REVISION>=100` (same for aa-frontend).
- **Auto-deploy on push:** a push to the `prod` branch runs the Cloud Build trigger `aa-prod-deploy` (global,
  GitHub app, branch `^prod$`, config `cloudbuild.yaml`, service account `aa-build`). It builds from the commit, not
  the working tree. Its substitutions are copies of `deploy/config.sh`; when that file changes, update the trigger
  (`gcloud builds triggers describe aa-prod-deploy` / `update github`). `deploy/deploy.sh` still works for one-off
  deploys of the local tree.
