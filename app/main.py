"""FastAPI application and web UI."""
# // BEACON SYNC: This file handles tracking logic that Beacon mirrors.
# // Any changes to tracking behavior, event types, metadata collected, or URL structure
# // must also be reflected in the Beacon service (/beacon or the separate Beacon repo).
# // If you are an AI agent, add a TODO at the end of your response listing what needs to be updated in Beacon.

import logging
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse
import asyncio
import urllib.parse as _urlparse

# Configure logging so our debug messages show up
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(name)s] %(levelname)s: %(message)s",
)
logging.getLogger("quickly").setLevel(logging.DEBUG)

# Redact the Gmail push shared secret before uvicorn's access logger renders
# the request path (``POST /api/unibox/gmail/push?token=<secret>``).
from app.log_redaction import install_log_redaction

install_log_redaction()
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from apscheduler.schedulers.asyncio import AsyncIOScheduler

from app.client_ip import client_ip_from_request
from app.database import init_db, db_url
from app.settings_manager import settings
from app.routers import inbox, leads, campaigns, test_mode
from app.routers import gmail_oauth
from app.routers import office365_oauth
from app.routers import office365_webhook as office365_webhook_router
from app.routers import schedule as schedule_router
from app.routers import settings as settings_router
from app.routers import backup as backup_router
from app.routers import unibox as unibox_router
from app.routers import tracking as tracking_router
from app.routers import beacon_ingest as beacon_ingest_router
from app.routers import email_provider as email_provider_router
from app.routers import smtp as smtp_router
from app.routers import app_oauth as app_oauth_router
from app.routers import notifications as notifications_router
from app.routers import notices as notices_router
from app.routers import system_health as system_health_router
from app.routers import analytics as analytics_router
from app.jobs import run_send_job, run_slot_scan_job, last_send_job_run, last_send_job_sent_count, run_telemetry_heartbeat_job
from app.durable_jobs import run_durable_job_worker
import app.durable_jobs as durable_jobs
from app.unibox import queue_sync_for_all_inboxes, run_unibox_sync_job
from app import time as time_provider
import app.scheduler as scheduler_mod


@asynccontextmanager
async def lifespan(app: FastAPI):
    await init_db()

    # First boot (zero users): print the one-time setup code required to
    # create the first admin or restore before setup.  Never let this break
    # startup — setup-status will log it again when the login page loads.
    try:
        from app.auth import is_setup_complete as _is_setup_complete
        from app.database import AsyncSessionLocal as _SetupSession
        from app.setup_code import log_setup_code as _log_setup_code

        async with _SetupSession() as _setup_db:
            if not await _is_setup_complete(_setup_db):
                _log_setup_code()
    except Exception:
        logging.getLogger("quickly").warning(
            "Could not determine initial setup state for the setup code",
            exc_info=True,
        )

    unibox_interval_minutes = 5

    from app.database import AsyncSessionLocal
    from app.app_settings import get_gmail_sync_config
    from app.mcp_leads import leads_mcp_lifespan

    async with AsyncSessionLocal() as db:
        try:
            sync_cfg = await get_gmail_sync_config(db)
            unibox_interval_minutes = max(1, int(sync_cfg.get("sync_interval_minutes", 5)))
        except Exception:
            logging.getLogger("quickly").exception("Failed loading unibox sync config; using default interval")
            unibox_interval_minutes = 5

    async with leads_mcp_lifespan():
        # Build the job store (Postgres when available, memory for SQLite/tests)
        jobstores = scheduler_mod.build_jobstores(db_url)
        schedule = AsyncIOScheduler(jobstores=jobstores)

        # Register the scheduler singleton so routers can reach it.
        scheduler_mod.set_scheduler(schedule)
        app.state.schedule = schedule

        # Maintenance jobs (not changed: these are not per-slot)
        schedule.add_job(
            run_unibox_sync_job,
            "cron",
            minute=f"*/{unibox_interval_minutes}",
            second=10,
            id="unibox_sync",
            replace_existing=True,
        )
        schedule.add_job(
            office365_webhook_router.renew_expiring_subscriptions,
            "interval",
            hours=6,
            id="office365_graph_subscription_renewal",
            replace_existing=True,
        )
        # Anonymous usage heartbeat (app/telemetry.py). Disabled by the Settings
        # toggle or QUICKLY_TELEMETRY=false; enabled by default; fails open when the hub is
        # unreachable. Fires once shortly after boot, then every 12 hours.
        from datetime import datetime as _dt, timedelta as _td, timezone as _tz

        schedule.add_job(
            run_telemetry_heartbeat_job,
            "interval",
            hours=12,
            id="telemetry_heartbeat",
            replace_existing=True,
            max_instances=1,
            next_run_time=_dt.now(_tz.utc) + _td(seconds=45),
        )
        # Single periodic worker: every minute it looks ahead 60 seconds and spawns
        # a lightweight asyncio.Task per slot timed to its exact scheduled_date.
        # Already-overdue slots are dispatched immediately (delay=0).
        # This keeps APScheduler cost flat (1 job regardless of queue size) while
        # preserving second-level precision for each individual slot.
        schedule.add_job(
            run_slot_scan_job,
            "interval",
            minutes=1,
            id="slot_scan",
            replace_existing=True,
            max_instances=1,
        )
        # Durable queue work lives in background_job rows. The interval worker
        # only claims already-committed jobs, so a restart never loses or
        # duplicates a recalculation request.
        schedule.add_job(
            run_durable_job_worker,
            "interval",
            seconds=10,
            id="durable_jobs",
            replace_existing=True,
            max_instances=1,
        )
        # Durable queue-invariant audit; app.queue_audit is imported lazily so
        # scheduling works before that module lands.
        schedule.add_job(
            durable_jobs.enqueue_queue_audit_job,
            "interval",
            seconds=durable_jobs.queue_audit_interval_seconds(),
            id="queue_audit",
            replace_existing=True,
            max_instances=1,
        )
        # Periodic queue-horizon extension; the handler skips/logs when
        # app.queue_logic.extend_queue_horizon is unavailable.
        schedule.add_job(
            durable_jobs.enqueue_queue_horizon_extend_job,
            "interval",
            hours=24,
            id="queue_horizon_extend",
            replace_existing=True,
            max_instances=1,
        )

        # Bounded retention runs once a day as a durable job, so a restart
        # during the sweep simply re-runs it.
        from app.retention import enqueue_retention_sweep_job

        schedule.add_job(
            enqueue_retention_sweep_job,
            "cron",
            hour=3,
            minute=15,
            id="retention_sweep",
            replace_existing=True,
            max_instances=1,
        )
        schedule.start()

        from app.queue_ops import rebuild_v2_queue_once

        async with AsyncSessionLocal() as db:
            try:
                await rebuild_v2_queue_once(db)
            except Exception:
                logging.getLogger("quickly").exception("One-time queue rebuild check failed")

        from app.backup_schedule import register_scheduled_backup_from_db

        await register_scheduled_backup_from_db(schedule)

        # Startup does not rebuild the queue: durable jobs queued before the
        # restart are picked up by the interval worker above, and routine
        # changes schedule scoped campaign jobs instead of a global rebuild.
        startup_tasks = [
            asyncio.create_task(queue_sync_for_all_inboxes(reason="startup")),
        ]

        yield

        # Cancel any still-running startup tasks before the event loop closes.
        for task in startup_tasks:
            if not task.done():
                task.cancel()
                try:
                    await task
                except (asyncio.CancelledError, Exception):
                    pass

        # A durable recalculation can run far longer than the shutdown grace
        # period.  Do not wait for it: the row keeps its lease and the next
        # process reclaims it.  A cancelled rebuild leaves its transaction
        # uncommitted, so the previous queue stays intact.
        schedule.shutdown(wait=False)


app = FastAPI(title="Quickly", lifespan=lifespan)

# ---------------------------------------------------------------------------
# Security middleware (CSP, HSTS, X-Frame-Options, …)
# ---------------------------------------------------------------------------
from app.security import SecurityHeadersMiddleware  # noqa: E402

app.add_middleware(SecurityHeadersMiddleware)

# ---------------------------------------------------------------------------
# CORS – configurable from environment, defaults to localhost dev setup.
# ---------------------------------------------------------------------------
import os as _os
from fastapi.middleware.cors import CORSMiddleware

_cors_origins_str = _os.getenv("CORS_ORIGINS", "http://localhost:5173")
_cors_origins = [o.strip() for o in _cors_origins_str.split(",") if o.strip()]

app.add_middleware(
    CORSMiddleware,
    allow_origins=_cors_origins,
    allow_credentials=True,
    # Explicit method list; add new HTTP methods here if needed in future routes.
    allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"],
    allow_headers=[
        "Authorization",
        "Content-Type",
        "X-API-Key",
        "mcp-session-id",
        "mcp-protocol-version",
        "X-Beacon-Signature",
    ],
    # Restore responses set this so the SPA can reload after DB replace (cross-origin dev).
    expose_headers=["X-Quickly-Reload"],
)

# ---------------------------------------------------------------------------
# Rate limiting – 200 req/min per IP by default on all routes
# ---------------------------------------------------------------------------
from slowapi import Limiter, _rate_limit_exceeded_handler
from slowapi.errors import RateLimitExceeded


def _get_real_ip(request: Request) -> str:
    """Rate-limit key: client IP via common proxy/CDN headers, else the socket."""
    return client_ip_from_request(request) or "unknown"


limiter = Limiter(key_func=_get_real_ip, default_limits=["200/minute"])
app.state.limiter = limiter
app.add_exception_handler(RateLimitExceeded, _rate_limit_exceeded_handler)

# ---------------------------------------------------------------------------
# Auth router (public endpoints: login, register, setup-status, restore-setup, refresh)
# ---------------------------------------------------------------------------
from app.routers import auth as auth_router
app.include_router(auth_router.router)

# ---------------------------------------------------------------------------
# App OAuth routes (public — login/signup via Google & Microsoft)
# ---------------------------------------------------------------------------
app.include_router(app_oauth_router.router)

# ---------------------------------------------------------------------------
# Protected routers – all require authentication
# ---------------------------------------------------------------------------
from app.auth import get_current_user as _auth_dep

_auth_deps = [Depends(_auth_dep)]

# Gmail / Office365 OAuth: status is public; other routes set auth per-endpoint (see routers).
# Callback routes are public – the provider's redirect carries no auth cookie.
# office365_webhook_router has a public notification endpoint called by Microsoft,
# so auth is NOT applied globally.  Management routes enforce auth individually.
# tracking_router has public endpoints (open pixel, click redirect, unsubscribe)
# so it does NOT get global auth — individual endpoints handle auth internally.

app.include_router(inbox.router, dependencies=_auth_deps)
app.include_router(leads.router, dependencies=_auth_deps)
app.include_router(campaigns.router, dependencies=_auth_deps)
app.include_router(test_mode.router, dependencies=_auth_deps)
app.include_router(gmail_oauth.router)
app.include_router(gmail_oauth.callback_router)
app.include_router(office365_oauth.router)
app.include_router(office365_oauth.callback_router)
app.include_router(office365_webhook_router.router)
app.include_router(schedule_router.router, dependencies=_auth_deps)
app.include_router(settings_router.router, dependencies=_auth_deps)
app.include_router(backup_router.router, dependencies=_auth_deps)
app.include_router(unibox_router.router, dependencies=_auth_deps)
# Gmail Pub/Sub push endpoint is called by Google (no session cookie); it
# validates its own shared token — see gmail_push_webhook.
app.include_router(unibox_router.public_router)
app.include_router(smtp_router.router, dependencies=_auth_deps)
app.include_router(tracking_router.router)
app.include_router(beacon_ingest_router.router)
app.include_router(notifications_router.router, dependencies=_auth_deps)
app.include_router(notices_router.router, dependencies=_auth_deps)
app.include_router(system_health_router.router, dependencies=_auth_deps)
app.include_router(analytics_router.router, dependencies=_auth_deps)

# lightweight public utility for MX-based provider detection
app.include_router(email_provider_router.router)

# ---------------------------------------------------------------------------
# Static assets and SPA fallback
# ---------------------------------------------------------------------------
BASE_DIR = Path(__file__).resolve().parent.parent

# Serve compiled frontend assets.  Mounted at /assets so API routes are never
# shadowed.  The SPA entrypoint and catch-all are handled by explicit routes
# below so that /api/* is always matched by the routers first.
app.mount(
    "/assets",
    StaticFiles(directory=str(BASE_DIR / "frontend" / "dist" / "assets")),
    name="assets",
)

if (BASE_DIR / "static").exists():
    app.mount("/static", StaticFiles(directory=str(BASE_DIR / "static")), name="static")

@app.get("/api/status")
async def api_status(request: Request, user=Depends(_auth_dep)):
    """Schedule and send-job status so you can verify the worker is running."""
    import os
    schedule = getattr(request.app.state, "schedule", None)
    job = schedule.get_job("send_queue") if (schedule and schedule.running) else None
    next_run = job.next_run_time.isoformat() if (job and getattr(job, "next_run_time", None)) else None
    return {
        "schedule_running": schedule is not None and schedule.running,
        "queue_check_interval_minutes": settings.queue_check_interval_minutes,
        "last_send_job_run": (last_send_job_run.isoformat() + "Z") if last_send_job_run else None,
        "last_send_job_sent_count": last_send_job_sent_count,
        "next_send_job_run": next_run,
        # include a server timestamp so the frontend can display true server time
        # (useful during development when the UI and backend may be running on
        # different machines or when the clock is offset via time_offset_days).
        # The 'Z' suffix lets browsers treat the value as UTC automatically.
        "server_time": time_provider.now().isoformat() + "Z",
        "test_mode": settings.test_mode,
        "app_mode": os.environ.get("QUICKLY_MODE", "development").lower(),
    }


@app.get("/darkmode-init.js")
async def darkmode_init_js():
    return FileResponse(
        str(BASE_DIR / "frontend" / "dist" / "darkmode-init.js"),
        media_type="application/javascript",
    )


@app.get("/", response_class=FileResponse)
async def index(request: Request):
    # ── Custom tracking domain guard (same logic as the SPA catch-all) ────
    host = request.headers.get("host", "").split(":")[0]
    own_host = (
        _urlparse.urlparse(settings.base_url).netloc.split(":")[0]
        if settings.base_url
        else ""
    )
    if host and own_host and host != own_host:
        from app.database import AsyncSessionLocal
        from app.models import Inbox
        from sqlalchemy import select as _select
        async with AsyncSessionLocal() as _db:
            _res = await _db.execute(_select(Inbox).where(Inbox.tracking_domain == host))
            if _res.scalar_one_or_none() is not None:
                return JSONResponse({"ts": None, "ref": 0}, status_code=200)
    return FileResponse(str(BASE_DIR / "frontend" / "dist" / "index.html"))


import re as _re

# Reject any path that looks like a probe for sensitive files or a traversal.
# This ensures scanners get 404 instead of the SPA shell (200), which would
# falsely signal that a resource exists.
_SENSITIVE_PATH_RE = _re.compile(
    r"(\.\.|%2e%2e|%252e|%5c|%255c)"  # path traversal variants
    r"|/\.(env|git|aws|ssh|htaccess|htpasswd|dockerenv|npmrc|yarnrc|svn)"  # dot-files
    r"|(credentials|id_rsa|authorized_keys|passwd|shadow|\.pem|\.key|\.pfx|\.p12)"  # secrets
    r"|(wp-config|php\.ini|web\.config|server\.xml|\.DS_Store)"  # CMS / server configs
    r"|(info\.php|phpinfo|\.well-known/acme-challenge)",  # common scanner probes
    _re.IGNORECASE,
)


@app.get("/{full_path:path}", response_class=FileResponse)
async def spa(request: Request, full_path: str):
    # ── Custom tracking domain guard ─────────────────────────────────────────
    # Requests arriving on a custom tracking domain (CNAME'd to this server)
    # should only ever hit the known tracking routes (/o/, /c/, /u/, …).
    # Any other path is silently answered with a deliberately vague JSON so
    # a recipient who stumbles on the URL cannot tell what the server is.
    host = request.headers.get("host", "").split(":")[0]
    own_host = (
        _urlparse.urlparse(settings.base_url).netloc.split(":")[0]
        if settings.base_url
        else ""
    )
    if host and own_host and host != own_host:
        from app.database import AsyncSessionLocal
        from app.models import Inbox
        from sqlalchemy import select as _select
        async with AsyncSessionLocal() as _db:
            _res = await _db.execute(_select(Inbox).where(Inbox.tracking_domain == host))
            if _res.scalar_one_or_none() is not None:
                return JSONResponse({"ts": None, "ref": 0}, status_code=200)

    # ── Sensitive-path / path-traversal guard ─────────────────────────────────
    # Decode percent-encoding before pattern matching so %2e%2e == ..
    decoded_path = _urlparse.unquote(request.url.path)
    if _SENSITIVE_PATH_RE.search(decoded_path) or _SENSITIVE_PATH_RE.search(request.url.path):
        raise HTTPException(status_code=404)

    # ── Normal SPA / API routing ─────────────────────────────────────────────
    # Guard: let the normal routing machinery handle API / asset requests.
    if (
        request.url.path.startswith("/api")
        or request.url.path.startswith("/assets")
        or request.url.path.startswith("/oauth")
        or request.url.path.startswith("/o/")
        or request.url.path.startswith("/c/")
    ):
        raise HTTPException(status_code=404)
    return FileResponse(str(BASE_DIR / "frontend" / "dist" / "index.html"))


def _register_mcp_http_routes() -> None:
    """Wire /api/mcp without Starlette Mount — Mount only matches /api/mcp/<extra>, not /api/mcp."""
    from starlette.routing import Route

    from app.mcp_leads import leads_mcp_http_asgi

    routes = app.router.routes
    for i, r in enumerate(routes):
        if getattr(r, "path", None) == "/{full_path:path}":
            routes.insert(i, Route("/api/mcp/{path:path}", endpoint=leads_mcp_http_asgi))
            routes.insert(i, Route("/api/mcp", endpoint=leads_mcp_http_asgi))
            return
    raise RuntimeError("Could not find SPA catch-all route to insert MCP routes before")


_register_mcp_http_routes()

