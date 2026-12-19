"""
FastAPI application entry point.
"""

import logging
import time
import uuid as _uuid
from contextlib import asynccontextmanager

from fastapi import Depends, FastAPI, HTTPException, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse, RedirectResponse

from app import startup_migrations
from app.body_limit import BodySizeLimitMiddleware
from app.config import settings, validate_secrets_at_startup
from app.database import DB_POOLER, engine
from app.edge import client_ip, origin_allowed
from app.logging_config import setup_logging
from app.routers import accounting, admin, admin_plans, auth, billing, features, inbound, invites, pay_public, spaces, team
from app.services.accounting import pipeline
from app.services.accounting.extract import builder as extract_builder
from app.services.accounting.extract import runner as extract_runner
from app.services.features import feature_gate
from app.auth.security import global_ip_limiter, should_limit_ip

logger = logging.getLogger("app")


# ---------------------------------------------------------------------------
# Startup validation & logging
# ---------------------------------------------------------------------------
validate_secrets_at_startup()
setup_logging()


# ---------------------------------------------------------------------------
# Lifespan
# ---------------------------------------------------------------------------


@asynccontextmanager
async def lifespan(app: FastAPI):
    await startup_migrations.run_all(engine)
    await extract_builder.sweep_draft_folders()  # Extract samples nobody came back to (never raises)
    try:
        yield
    finally:
        await pipeline.release_running()
        await extract_runner.release_running()
        await engine.dispose()


# ---------------------------------------------------------------------------
# App
# ---------------------------------------------------------------------------

app = FastAPI(
    title="AutoAccounting API",
    description="BIR document intake, returns and books of accounts for accounting firms",
    version="1.0.0",
    lifespan=lifespan,
    # Hide docs in production
    docs_url="/docs" if settings.environment == "development" else None,
    redoc_url="/redoc" if settings.environment == "development" else None,
)

# ---------------------------------------------------------------------------
# Custom Middlewares
# ---------------------------------------------------------------------------

@app.middleware("http")
async def https_redirect_middleware(request: Request, call_next) -> Response:
    """Redirect HTTP to HTTPS in production (behind reverse proxy)."""
    if settings.environment != "development":
        proto = request.headers.get("x-forwarded-proto", "https")
        if proto == "http":
            url = request.url.replace(scheme="https")
            return RedirectResponse(url=str(url), status_code=301)
    return await call_next(request)


# Content-Security-Policy for API responses. API never serves HTML so default-src 'none'
# is safe; allow self for any error pages FastAPI may render.
_CSP_POLICY = (
    "default-src 'none'; "
    "frame-ancestors 'none'; "
    "base-uri 'none'; "
    "form-action 'none'"
)


_JSON_BODY_MAX_BYTES = 1024 * 1024
# Bound the whole batch as well as each file; reserve space for multipart headers/fields.
_MULTIPART_BODY_MAX_BYTES = min(
    settings.max_file_size_mb * settings.max_batch_size * 1024 * 1024, 256 * 1024 * 1024,
) + settings.max_batch_size * 64 * 1024 + 1024 * 1024

# Exact method/path/media matches are evaluated before FastAPI parses any body. All other requests, including
# multipart on JSON endpoints, keep the 1 MiB default. Import sheets allow 5 MiB (books) / 10 MiB (payroll).
_BODY_ROUTE_LIMITS = (
    ("PUT", r"/api/auth/me/avatar", True, 5 * 1024 * 1024 + 64 * 1024),
    ("POST", r"/api/accounting/uploads", True, _MULTIPART_BODY_MAX_BYTES),
    # Extract: a format sample is one file; run drops share the batch upload cap.
    ("POST", r"/api/accounting/extract/drafts", True, settings.max_file_size_mb * 1024 * 1024 + 64 * 1024),
    ("POST", r"/api/accounting/extract/runs", True, _MULTIPART_BODY_MAX_BYTES),
    ("POST", r"/api/accounting/companies/[^/]+/imports/(opening-tb|open-items|journal-entries)(/preview)?",
     True, 6 * 1024 * 1024),
    ("POST", r"/api/accounting/companies/[^/]+/employees/[0-9]+/import(/preview)?", True, 11 * 1024 * 1024),
    # 60 history messages of up to 4000 characters, including JSON unicode escapes.
    # 5 MiB of transient files expands to ~6.7 MiB base64, plus bounded history and question.
    ("POST", r"/api/accounting/assistant/chat", False, 9 * 1024 * 1024),
    # Form previews/saves carry editable field maps; certificate zips carry up to 2000 such maps.
    ("POST", r"/api/accounting/outputs/[^/]+/(preview|edits|2307s/preview)", False, 4 * 1024 * 1024),
    ("POST", r"/api/accounting/companies/[^/]+/employees/[0-9]+/2316/preview", False, 4 * 1024 * 1024),
    ("POST", r"/api/accounting/outputs/[^/]+/2307s", False, 25 * 1024 * 1024),
    ("POST", r"/api/accounting/companies/[^/]+/employees/[0-9]+/2316\.zip", False, 25 * 1024 * 1024),
    # Billing payment methods carry an optional QR image (5 MiB).
    ("POST", r"/api/accounting/billing/payment-methods", True, 5 * 1024 * 1024 + 64 * 1024),
    ("PATCH", r"/api/accounting/billing/payment-methods/[^/]+", True, 5 * 1024 * 1024 + 64 * 1024),
    # A client's email reply (raw MIME, up to the Worker's 25 MiB): needs ``Authorization: Inbound <secret>``.
    ("POST", r"/api/inbound/email", False, 26 * 1024 * 1024),
    # Pay Now payment proof: an anonymous page (the statement's token is the credential), so no token is needed.
    ("POST", r"/api/pay/[^/]+/proof", True, 10 * 1024 * 1024 + 64 * 1024, True),
)


@app.middleware("http")
async def add_security_headers(request: Request, call_next) -> Response:
    response: Response = await call_next(request)
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["X-Frame-Options"] = "DENY"
    response.headers["X-XSS-Protection"] = "1; mode=block"
    response.headers["Referrer-Policy"] = "strict-origin-when-cross-origin"
    response.headers["Permissions-Policy"] = "camera=(), microphone=(), geolocation=()"
    response.headers["Content-Security-Policy"] = _CSP_POLICY
    response.headers["Cross-Origin-Opener-Policy"] = "same-origin"
    response.headers["Cross-Origin-Resource-Policy"] = "same-site"
    if settings.environment != "development":
        response.headers["Strict-Transport-Security"] = "max-age=63072000; includeSubDomains; preload"
    return response


def _extract_client_ip(request: Request) -> str:
    """The caller's IP: the Cloudflare Worker's X-AA-Client-IP when the origin secret proves it, else the last
    X-Forwarded-For entry (the one Cloud Run appends; earlier entries are client-supplied)."""
    return client_ip(request.headers, request.client.host if request.client else None, settings.origin_secret)


# User-Agent strings that indicate automated tooling / bots
_BLOCKED_UA_SUBSTRINGS = (
    "python-requests",
    "python-httpx",
    "curl/",
    "wget/",
    "scrapy",
    "httpclient",
    "go-http-client",
    "java/",
    "libwww-perl",
    "mechanize",
)
# The Cloudflare Worker posting client email replies and its daily cron (routers/inbound.py, secret-checked there).
_ALLOWED_UA_PREFIXES = ("aa-edge-mail/", "aa-edge-cron/")


_POLAR_WEBHOOK_HEADERS = ("webhook-id", "webhook-timestamp", "webhook-signature")


def _polar_webhook(method: str, path: str, headers) -> bool:
    """Polar's webhook delivery (its client UA may look automated): POST /api/polar/webhook carrying all three
    Standard Webhooks headers. Only the bot-UA check is skipped; the route verifies the signature."""
    return (method == "POST" and path == "/api/polar/webhook"
            and all(headers.get(h) for h in _POLAR_WEBHOOK_HEADERS))


def _bot_ua(ua: str) -> bool:
    ua_lower = ua.lower()
    if ua_lower.startswith(_ALLOWED_UA_PREFIXES):
        return False
    return any(sub in ua_lower for sub in _BLOCKED_UA_SUBSTRINGS)


@app.middleware("http")
async def abuse_protection_middleware(request: Request, call_next) -> Response:
    # Skip health check and OPTIONS (CORS preflight)
    if request.url.path == "/api/health" or request.method == "OPTIONS":
        return await call_next(request)

    ip = _extract_client_ip(request)
    request_id = str(_uuid.uuid4())[:8]

    # --- Origin lock: with ORIGIN_LOCK on, only traffic through Cloudflare reaches the API ---
    if settings.origin_lock and not origin_allowed(request.url.path, request.headers, settings.origin_secret):
        logger.warning("blocked reason=bypassed_edge ip=%s path=%s rid=%s", ip, request.url.path, request_id)
        return JSONResponse(status_code=403, content={"detail": "Forbidden"})

    # --- Bot detection: block requests with no User-Agent ---
    ua = request.headers.get("user-agent", "")
    if not ua:
        logger.warning("blocked reason=no_user_agent ip=%s path=%s rid=%s", ip, request.url.path, request_id)
        return JSONResponse(
            status_code=403,
            content={"detail": "Forbidden"},
        )

    # --- Bot detection: block known automated tooling in production ---
    if settings.environment != "development":
        if _bot_ua(ua) and not _polar_webhook(request.method, request.url.path, request.headers):
            logger.warning("blocked reason=bot_ua ip=%s ua=%s path=%s rid=%s", ip, ua[:80], request.url.path, request_id)
            return JSONResponse(
                status_code=403,
                content={"detail": "Automated access is not permitted"},
            )

    # --- Global per-IP rate limit (unauthenticated traffic only) ---
    # Authenticated requests are already gated per-user inside get_current_user
    # via global_user_limiter. Counting them per-IP penalises distinct accounts
    # that share an egress IP (corporate NAT, mobile carriers, ISP CGNAT), and a
    # stress test with many real accounts behind one IP would otherwise trip
    # 429s that aren't actually abuse. The IP cap still applies to anonymous
    # endpoints (login, OAuth callback, public assets) where it does block
    # credential-stuffing / scraping.
    if should_limit_ip(request.url.path, request.headers.get("authorization", "")):
        if not global_ip_limiter.check_and_record(ip):
            logger.warning("rate_limited scope=global_ip ip=%s path=%s rid=%s", ip, request.url.path, request_id)
            return JSONResponse(
                status_code=429,
                content={"detail": "Too many requests. Please slow down."},
                headers={"Retry-After": "60"},
            )

    # --- Request logging ---
    start = time.monotonic()
    response: Response = await call_next(request)
    elapsed_ms = round((time.monotonic() - start) * 1000)

    logger.info(
        "request method=%s path=%s status=%d ms=%d ip=%s rid=%s",
        request.method, request.url.path, response.status_code, elapsed_ms, ip, request_id,
    )

    return response


# ---------------------------------------------------------------------------
# Count bytes outside the HTTP middleware stack, including multipart parser reads.
def _bearer_ok(authorization: str) -> bool:
    """A signature-valid, unexpired, unscoped access token (no DB work): enough to earn a route's bulk allowance."""
    from app.auth.jwt import verify_token
    scheme, _, token = authorization.partition(" ")
    payload = verify_token(token) if scheme.lower() == "bearer" and token else None
    return payload is not None and payload.get("scope") is None


def _bulk_ok(authorization: str) -> bool:
    """A bearer token as above, or the Worker's inbound mail secret."""
    return inbound.secret_ok(authorization) or _bearer_ok(authorization)


app.add_middleware(BodySizeLimitMiddleware, max_bytes=_JSON_BODY_MAX_BYTES,
                   multipart_max_bytes=_JSON_BODY_MAX_BYTES, route_limits=_BODY_ROUTE_LIMITS,
                   authorized=_bulk_ok)

# CORS: must be added LAST to be the outermost middleware (processed first for requests)
# ---------------------------------------------------------------------------
app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.allowed_origins,
    allow_credentials=True,
    allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"],
    allow_headers=["Authorization", "Content-Type", "X-Requested-With", "Accept", "Origin", "Idempotency-Key"],
    expose_headers=["Content-Disposition", "Content-Length"],
    max_age=600,
)
logger.info("cors_allowed_origins=%s", settings.allowed_origins)
logger.info(
    "db_config pooler=%s ssl=%s verify=%s",
    DB_POOLER, settings.database_ssl_mode, bool(settings.database_ssl_root_cert),
)


# ---------------------------------------------------------------------------
# Exception handlers: generic detail for 5xx, full trace in the logs
# ---------------------------------------------------------------------------

GENERIC_SERVER_ERROR = "An unexpected error occurred. Please try again later."


@app.exception_handler(HTTPException)
async def _http_exception_handler(request: Request, exc: HTTPException) -> Response:
    if exc.status_code >= 500:
        logger.warning("http_error status=%d path=%s detail=%s", exc.status_code, request.url.path, exc.detail)
    return JSONResponse(
        status_code=exc.status_code,
        content={"detail": exc.detail},
        headers=getattr(exc, "headers", None),
    )


@app.exception_handler(RequestValidationError)
async def _validation_exception_handler(request: Request, exc: RequestValidationError) -> Response:
    # Only where and why: the submitted value (``input``) and ``ctx`` can hold passwords, reset tokens or
    # client data, and logs are read far more widely than the database.
    errors = [{"loc": e.get("loc"), "type": e.get("type")} for e in exc.errors()]
    logger.info("validation_error path=%s errors=%r", request.url.path, errors)
    return JSONResponse(
        status_code=422,
        content={"detail": "Invalid request. Please check your input and try again."},
    )


@app.exception_handler(Exception)
async def _unhandled_exception_handler(request: Request, exc: Exception) -> Response:
    logger.exception("unhandled_exception path=%s method=%s", request.url.path, request.method)
    return JSONResponse(status_code=500, content={"detail": GENERIC_SERVER_ERROR})


# ---------------------------------------------------------------------------
# Routers
# ---------------------------------------------------------------------------

app.include_router(auth.router, prefix="/api/auth", tags=["auth"])
app.include_router(spaces.router, prefix="/api/auth", tags=["spaces"])
# Maintenance switches (services/features.py): a feature the platform admin turned off answers 503.
app.include_router(team.router, prefix="/api/team", tags=["team"], dependencies=[Depends(feature_gate)])
app.include_router(admin_plans.router, prefix="/api/admin", tags=["admin"])  # before admin: /firms/plans
app.include_router(admin.router, prefix="/api/admin", tags=["admin"])
# The firm's own plan (trials; Polar later): signed in, any role, outside the accounting feature gate.
app.include_router(billing.router, prefix="/api/billing", tags=["billing"])
# Polar's webhook: Standard Webhooks signature checked in the route; no user, no feature gate, default 1 MiB body.
app.include_router(billing.webhook_router, prefix="/api/polar", tags=["billing"])
# Invitee side of team invites: no firm context yet, so no feature gate (the team side lives under /api/team).
app.include_router(invites.router, prefix="/api/invites", tags=["invites"])
app.include_router(features.router, prefix="/api/features", tags=["features"])
# Client email replies from the Cloudflare Worker: secret-authenticated, no feature gate (routing decides the firm).
app.include_router(inbound.router, prefix="/api/inbound", tags=["inbound"])
app.include_router(pay_public.router, prefix="/api/pay", tags=["pay"])
app.include_router(inbound.internal_router, prefix="/api/internal", tags=["internal"])
app.include_router(accounting.router, prefix="/api/accounting", tags=["accounting"],
                   dependencies=[Depends(feature_gate)])


@app.get("/api/health")
async def health_check():
    return {"status": "ok"}
