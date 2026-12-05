// Cloudflare Worker in front of both Cloud Run services (wrangler.toml routes the three hostnames here).
//
// Cloud Run picks the service by Host, and Cloudflare's Free plan can't rewrite Host (Origin Rules' host override is
// Enterprise-only), so the Worker fetches the run.app URL itself. That also means no certificate on our domain has to
// be issued or renewed by Google: Cloudflare holds the public one, run.app has Google's own.
//
// Every request gets the origin secret (X-AA-Origin), without which both services answer 403 once ORIGIN_SECRET is set
// on them, and the visitor's IP (X-AA-Client-IP), which the backend's rate limits key on (app/edge.py).

const ORIGINS = {
  "autoaccounting.ph": "aa-frontend-415242727441.asia-southeast1.run.app",
  "www.autoaccounting.ph": "aa-frontend-415242727441.asia-southeast1.run.app",
  "api.autoaccounting.ph": "aa-backend-415242727441.asia-southeast1.run.app",
};

// The backend answers every email it has decided about with 200 (drops included); only real failures are errors.
// Throwing from email() makes Email Routing report a temporary failure, so the sending server retries later.
const MAX_MAIL_BYTES = 25 * 1024 * 1024;
const API = "https://" + ORIGINS["api.autoaccounting.ph"];

export default {
  // Cloudflare Email Routing (catch-all *@autoaccounting.ph -> this Worker): hand the raw message to the backend.
  async email(message, env) {
    if (message.rawSize > MAX_MAIL_BYTES) return message.setReject("Message too large");
    // Buffered, not streamed: the size is capped above, so the copy is at most 25 MB, and the body then goes out
    // with a known length (a streamed body is sent chunked and needs duplex: "half"). Not run against a live
    // Worker here; see the deploy README's test-email step.
    const raw = await new Response(message.raw).arrayBuffer();
    const response = await fetch(API + "/api/inbound/email", {
      method: "POST",
      body: raw,
      headers: {
        authorization: "Inbound " + env.INBOUND_SECRET,
        "x-aa-origin": env.ORIGIN_SECRET,
        "x-aa-envelope-to": message.to,
        "x-aa-envelope-from": message.from,
        "user-agent": "aa-edge-mail/1",
        "content-type": "message/rfc822",
      },
    });
    if (response.status === 413) return message.setReject("Message too large");
    if (!response.ok) throw new Error("backend " + response.status);
  },

  // Cron Trigger (wrangler.toml, 0 0 * * * = 08:00 Manila): the daily billing-schedule run.
  async scheduled(event, env, ctx) {
    ctx.waitUntil(
      fetch(API + "/api/internal/billing-tick", {
        method: "POST",
        headers: {
          authorization: "Inbound " + env.INBOUND_SECRET,
          "x-aa-origin": env.ORIGIN_SECRET,
          "user-agent": "aa-edge-cron/1",
        },
      }).then((response) => {
        if (!response.ok) {
          console.error("billing-tick failed", response.status);
          throw new Error("backend " + response.status);
        }
      }),
    );
  },

  async fetch(request, env) {
    const url = new URL(request.url);
    const publicHost = url.hostname;
    const origin = ORIGINS[publicHost];
    if (!origin || !env.ORIGIN_SECRET) return new Response("Not found", { status: 404 });

    const isApi = publicHost.startsWith("api.");
    // The backend serves nothing outside /api/. Answering scanners (/.env, /.git/config...) here keeps them from
    // waking the backend, which bills a full instance for ~15 idle minutes after every wake-up.
    if (isApi && !url.pathname.startsWith("/api/")) return new Response("Not found", { status: 404 });

    url.protocol = "https:";
    url.hostname = origin;
    url.port = "";

    const headers = new Headers(request.headers);
    headers.set("x-aa-origin", env.ORIGIN_SECRET);
    headers.set("x-aa-client-ip", request.headers.get("cf-connecting-ip") ?? "");
    headers.set("x-forwarded-host", publicHost);

    const response = await fetch(url, {
      method: request.method,
      headers,
      body: request.body,
      redirect: "manual",
      // Firm data must never sit in Cloudflare's cache; the site's static assets may.
      cache: isApi ? "no-store" : undefined,
    });

    const out = new Response(response.body, response);
    // HTTPS only from here on, for every hostname (the backend sends this too; the frontend doesn't).
    out.headers.set("strict-transport-security", "max-age=31536000; includeSubDomains");
    // A redirect built from the run.app Host would send the browser around Cloudflare (and into the 403).
    const location = response.headers.get("location");
    if (location?.includes(origin)) out.headers.set("location", location.replaceAll(origin, publicHost));
    return out;
  },
};
