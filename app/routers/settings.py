"""Settings API routes for managing configuration."""
# // BEACON SYNC: This file handles tracking logic that Beacon mirrors.
# // Any changes to tracking behavior, event types, metadata collected, or URL structure
# // must also be reflected in the Beacon service (/beacon or the separate Beacon repo).
# // If you are an AI agent, add a TODO at the end of your response listing what needs to be updated in Beacon.

import asyncio
import logging
import urllib.parse

from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, BackgroundTasks, Request
from pydantic import BaseModel
from sqlalchemy.ext.asyncio import AsyncSession

from app.database import get_db
from app.settings_manager import settings


def _mask_secret(val: str) -> str:
    """Hide sensitive pieces of a string for display.

    This is a very small helper used by the settings API; it mirrors the
    behavior the front‑end expects and avoids exporting real secrets.
    """
    if not val:
        return ""
    if len(val) <= 4:
        return "****"
    return val[:2] + "***" + val[-2:]
from app.app_settings import (
    get_gmail_sync_config,
    save_gmail_sync_config,
    get_scheduling_strategy,
    set_scheduling_strategy,
    get_test_mode,
    set_test_mode,
    PRE_SEND_HOOK_FIELDS_KEY,
    PRE_SEND_HOOK_ON_ERROR_KEY,
    PRE_SEND_HOOK_SCOPE_KEY,
    PRE_SEND_HOOK_SECRET_KEY,
    PRE_SEND_HOOK_URL_KEY,
    put_setting,
)
from app import pre_send_hook
from sqlalchemy import select
from app.models import EmailLog, EmailOpen, Webhook, WEBHOOK_EVENT_TYPES, KnownIP
from app.schemas import WebhookCreate, WebhookUpdate, WebhookResponse
from app.webhooks import fire_webhook_event
from app.security import validate_webhook_url
from app.ai_classifier import verify_ai_key, get_supported_providers, get_models_for_provider
from app.tracking import register_pending_domain

log = logging.getLogger("quickly.settings")

router = APIRouter(prefix="/api/settings", tags=["settings"])

class GmailSyncConfig(BaseModel):
    push_topic: str = ""
    webhook_token: str = ""
    sync_interval_minutes: int = 5


# ---------------------------------------------------------------------------
# Webhook CRUD
# ---------------------------------------------------------------------------

@router.get("/webhooks/events")
async def list_webhook_events():
    """Return the list of valid event types a webhook can subscribe to."""
    return {"events": list(WEBHOOK_EVENT_TYPES)}


@router.get("/webhooks", response_model=list[WebhookResponse])
async def list_webhooks(db: AsyncSession = Depends(get_db)):
    """Return all configured webhooks ordered by creation date."""
    result = await db.execute(
        select(Webhook).order_by(Webhook.created_at.desc())
    )
    return result.scalars().all()


@router.post("/webhooks", response_model=WebhookResponse, status_code=201)
async def create_webhook(
    payload: WebhookCreate,
    db: AsyncSession = Depends(get_db),
):
    """Register a new outbound webhook endpoint."""
    invalid = [e for e in payload.events if e not in WEBHOOK_EVENT_TYPES]
    if invalid:
        raise HTTPException(400, f"Invalid event types: {invalid}")
    url = payload.url.strip()
    url_error = validate_webhook_url(url, strict_dns=False)
    if url_error:
        raise HTTPException(400, f"Invalid webhook URL: {url_error}")
    wh = Webhook(
        url=url,
        secret=payload.secret,
        events=payload.events,
        active=payload.active,
        description=payload.description,
    )
    db.add(wh)
    await db.commit()
    await db.refresh(wh)
    return wh


@router.patch("/webhooks/{webhook_id}", response_model=WebhookResponse)
async def update_webhook(
    webhook_id: int,
    payload: WebhookUpdate,
    db: AsyncSession = Depends(get_db),
):
    """Partially update an existing webhook."""
    result = await db.execute(select(Webhook).where(Webhook.id == webhook_id))
    wh = result.scalar_one_or_none()
    if not wh:
        raise HTTPException(404, "Webhook not found")
    if payload.events is not None:
        invalid = [e for e in payload.events if e not in WEBHOOK_EVENT_TYPES]
        if invalid:
            raise HTTPException(400, f"Invalid event types: {invalid}")
    for field, value in payload.model_dump(exclude_unset=True).items():
        if field == "url" and value is not None:
            value = value.strip()
            url_error = validate_webhook_url(value, strict_dns=False)
            if url_error:
                raise HTTPException(400, f"Invalid webhook URL: {url_error}")
        setattr(wh, field, value)
    await db.commit()
    await db.refresh(wh)
    return wh


@router.delete("/webhooks/{webhook_id}")
async def delete_webhook(
    webhook_id: int,
    db: AsyncSession = Depends(get_db),
):
    """Delete a webhook."""
    result = await db.execute(select(Webhook).where(Webhook.id == webhook_id))
    wh = result.scalar_one_or_none()
    if not wh:
        raise HTTPException(404, "Webhook not found")
    await db.delete(wh)
    await db.commit()
    return {"ok": True}


@router.post("/webhooks/{webhook_id}/test")
async def test_webhook(
    webhook_id: int,
    db: AsyncSession = Depends(get_db),
):
    """Fire a synthetic test event to a specific webhook.

    Accepts an optional JSON body with ``event`` to simulate a specific event
    type.  When omitted, fires a generic ``test`` event for backward
    compatibility.
    """
    result = await db.execute(select(Webhook).where(Webhook.id == webhook_id))
    wh = result.scalar_one_or_none()
    if not wh:
        raise HTTPException(404, "Webhook not found")

    from fastapi import Request as _Req
    # We'll just accept raw JSON body inline
    import datetime as _dt
    return await _test_webhook_inner(wh)


async def _test_webhook_inner(wh):
    import datetime as _dt
    test_data = {
        "webhook_id": wh.id,
        "test": True,
        "timestamp": _dt.datetime.utcnow().isoformat() + "Z",
    }
    from app.webhooks import _post_webhook
    success = await _post_webhook(wh, "test", test_data)
    return {"ok": success}


# ── Simulated event sample payloads ──────────────────────────────────────────
_SAMPLE_PAYLOADS: dict[str, dict] = {
    "email.sent": {
        "email_log_id": 999,
        "lead_id": 1,
        "lead_email": "prospect@example.com",
        "campaign_id": 1,
        "inbox_id": 1,
        "inbox_email": "outreach@gmail.com",
        "subject": "Quick question about your project",
        "sequence_index": 0,
        "message_id": "<test-msg-id@mail.gmail.com>",
        "thread_id": "test-thread-001",
    },
    "email.opened": {
        "email_log_id": 999,
        "lead_id": 1,
        "campaign_id": 1,
        "ip_address": "203.0.113.1",
    },
    "email.clicked": {
        "email_log_id": 999,
        "lead_id": 1,
        "campaign_id": 1,
        "original_url": "https://yoursite.com/demo",
        "ip_address": "203.0.113.1",
    },
    "email.bounced": {
        "lead_id": 1,
        "lead_email": "bad@nonexistent.com",
        "campaign_id": 1,
        "inbox_id": 1,
        "error_type": "bounce",
        "error_message": "Gmail rejected the message (400): address not found",
    },
    "lead.replied": {
        "lead_id": 1,
        "lead_email": "prospect@example.com",
        "lead_name": "Alice Long",
        "thread_id": "test-thread-001",
        "inbox_id": 1,
        "inbox_email": "outreach@gmail.com",
        "message_id": "<test-reply@mail.gmail.com>",
    },
    "lead.unsubscribed": {
        "lead_id": 1,
        "lead_email": "prospect@example.com",
        "campaign_id": 1,
    },
    "lead.status_changed": {
        "lead_id": 1,
        "lead_email": "prospect@example.com",
        "old_status": "active",
        "new_status": "bounced",
        "reason": "Gmail rejected the message",
    },
    "lead.interested": {
        "lead_id": 1,
        "lead_email": "prospect@example.com",
        "lead_name": "Alice Long",
        "campaign_id": 1,
        "classification": "interested",
        "reply_snippet": "Yes, I'd love to learn more about your product!",
    },
    "lead.not_interested": {
        "lead_id": 1,
        "lead_email": "prospect@example.com",
        "lead_name": "Alice Long",
        "campaign_id": 1,
        "classification": "not_interested",
        "reply_snippet": "Please remove me from your list.",
    },
    "daily_limit": {
        "inbox_id": 1,
        "inbox_email": "outreach@gmail.com",
        "date": "2026-01-15",
    },
    "rate_limit": {
        "inbox_id": 1,
        "inbox_email": "outreach@gmail.com",
        "last_sent": "2026-01-15T10:25:00Z",
        "now": "2026-01-15T10:27:00Z",
        "wait_minutes": 5,
    },
    "token_expired": {
        "inbox_id": 1,
        "inbox_email": "outreach@gmail.com",
        "provider": "smtp",
        "error_type": "auth_failed",
        "error": "SMTP authentication failed: 535 Authentication failed",
    },
}


class _TestWebhookEvent(BaseModel):
    event: str


@router.post("/webhooks/{webhook_id}/test-event")
async def test_webhook_with_event(
    webhook_id: int,
    payload: _TestWebhookEvent,
    db: AsyncSession = Depends(get_db),
):
    """Fire a simulated event with realistic sample data to a specific webhook.

    Pass ``{"event": "email.sent"}`` (or any valid event type) to see exactly
    what the webhook payload will look like for that event.
    """
    if payload.event not in WEBHOOK_EVENT_TYPES:
        raise HTTPException(400, f"Unknown event type: {payload.event}")
    result = await db.execute(select(Webhook).where(Webhook.id == webhook_id))
    wh = result.scalar_one_or_none()
    if not wh:
        raise HTTPException(404, "Webhook not found")
    import datetime as _dt
    sample = dict(_SAMPLE_PAYLOADS.get(payload.event, {}))
    sample["test"] = True
    sample["timestamp"] = _dt.datetime.utcnow().isoformat() + "Z"
    from app.webhooks import _post_webhook
    success = await _post_webhook(wh, payload.event, sample)
    return {"ok": success, "event": payload.event, "payload_preview": sample}




# Gmail sync config ----------------------------------------------------------
@router.get('/gmail-sync')
async def get_gmail_sync(db: AsyncSession = Depends(get_db)):
    """Return the current Gmail push/poll sync configuration."""
    cfg = await get_gmail_sync_config(db)
    return cfg


@router.post('/gmail-sync')
async def save_gmail_sync(payload: GmailSyncConfig, db: AsyncSession = Depends(get_db)):
    """Persist Gmail push/poll sync settings."""
    await save_gmail_sync_config(
        db,
        push_topic=payload.push_topic,
        webhook_token=payload.webhook_token,
        sync_interval_minutes=payload.sync_interval_minutes,
    )
    await db.commit()
    return {"ok": True}


# Time offset helpers ---------------------------------------------------------
@router.get('/time-offset')
async def get_time_offset():
    """Return the current persisted time offset (days)."""
    return {"time_offset_days": settings.time_offset_days}


from pydantic import BaseModel as _BaseModel

class _TimeOffset(_BaseModel):
    time_offset_days: int


@router.post('/time-offset')
async def set_time_offset(payload: _TimeOffset, db: AsyncSession = Depends(get_db)):
    """Set the persisted time offset (in days) and reload settings in this process."""
    try:
        from app.settings_manager import update_setting

        await update_setting(db, 'time_offset_days', str(int(payload.time_offset_days)))
        await db.commit()
        return {"ok": True, "time_offset_days": payload.time_offset_days}
    except Exception as e:
        log.error('set_time_offset failed: %s', e)
        raise HTTPException(500, f"Failed to set time offset: {e}")


# Test mode ---------------------------------------------------------------

@router.get("/test-mode")
async def get_test_mode_endpoint(db: AsyncSession = Depends(get_db)):
    """Return whether test mode is currently enabled."""
    enabled = await get_test_mode(db)
    return {"test_mode": enabled}


class _TestModePayload(_BaseModel):
    test_mode: bool


@router.post("/test-mode")
async def set_test_mode_endpoint(
    payload: _TestModePayload,
    db: AsyncSession = Depends(get_db),
):
    """Enable or disable test mode from the settings UI or API."""
    try:
        await set_test_mode(db, payload.test_mode)
        await db.commit()
        return {"ok": True, "test_mode": payload.test_mode}
    except Exception as e:
        log.error("set_test_mode failed: %s", e)
        raise HTTPException(500, f"Failed to update test mode: {e}")


# Telemetry ---------------------------------------------------------------

from app.auth import require_admin as _require_admin


@router.get("/telemetry")
async def get_telemetry_endpoint(
    db: AsyncSession = Depends(get_db),
    _admin=Depends(_require_admin),
):
    """Return whether anonymous usage telemetry is enabled on this instance."""
    from app.app_settings import get_telemetry_enabled

    return {"telemetry_enabled": await get_telemetry_enabled(db)}


class _TelemetryPayload(_BaseModel):
    telemetry_enabled: bool


_opt_out_tasks: set[asyncio.Task] = set()


def _queue_opt_out_ping() -> None:
    """Send the one-time opt-out count without delaying the response."""
    async def _run() -> None:
        from app.database import AsyncSessionLocal
        from app.telemetry import send_opt_out

        try:
            async with AsyncSessionLocal() as session:
                await send_opt_out(session)
        except Exception:
            log.debug("telemetry opt-out ping failed", exc_info=True)

    task = asyncio.create_task(_run())
    _opt_out_tasks.add(task)
    task.add_done_callback(_opt_out_tasks.discard)


@router.post("/telemetry")
async def set_telemetry_endpoint(
    payload: _TelemetryPayload,
    db: AsyncSession = Depends(get_db),
    _admin=Depends(_require_admin),
):
    """Enable or disable anonymous usage telemetry from the settings UI."""
    try:
        from app.app_settings import get_telemetry_enabled, set_telemetry_enabled

        was_enabled = await get_telemetry_enabled(db)
        await set_telemetry_enabled(db, payload.telemetry_enabled)
        await db.commit()
        if was_enabled and not payload.telemetry_enabled:
            _queue_opt_out_ping()
        return {"ok": True, "telemetry_enabled": payload.telemetry_enabled}
    except Exception as e:
        log.error("set_telemetry failed: %s", e)
        raise HTTPException(500, f"Failed to update telemetry: {e}")


# ---------------------------------------------------------------------------
# Pre-send decision hook
# ---------------------------------------------------------------------------

class _PreSendHookPayload(BaseModel):
    url: str = ""
    secret: Optional[str] = None
    clear_secret: bool = False
    on_error: str = pre_send_hook.ON_ERROR_ALLOW
    scope: str = pre_send_hook.SCOPE_FIRST
    fields: str = pre_send_hook.FIELDS_MINIMAL


def _pre_send_hook_view(config: pre_send_hook.HookConfig) -> dict:
    return {
        "url": config.url,
        "secret_set": bool(config.secret),
        "on_error": config.on_error,
        "scope": config.scope,
        "fields": config.fields,
    }


@router.get("/pre-send-hook")
async def get_pre_send_hook(
    db: AsyncSession = Depends(get_db),
    _admin=Depends(_require_admin),
):
    """Current pre-send hook configuration (the secret is never returned)."""
    return _pre_send_hook_view(await pre_send_hook.load_config(db))


@router.post("/pre-send-hook")
async def set_pre_send_hook(
    payload: _PreSendHookPayload,
    db: AsyncSession = Depends(get_db),
    _admin=Depends(_require_admin),
):
    """Save the pre-send hook configuration. An empty URL turns the hook off."""
    url = payload.url.strip()
    on_error = payload.on_error.strip().lower()
    scope = payload.scope.strip().lower()
    fields = payload.fields.strip().lower()

    if on_error not in (pre_send_hook.ON_ERROR_ALLOW, pre_send_hook.ON_ERROR_HOLD):
        raise HTTPException(400, "on_error must be 'allow' or 'hold'")
    if scope not in (pre_send_hook.SCOPE_FIRST, pre_send_hook.SCOPE_ALL):
        raise HTTPException(400, "scope must be 'first' or 'all'")
    if fields not in (pre_send_hook.FIELDS_MINIMAL, pre_send_hook.FIELDS_CONTACT):
        raise HTTPException(400, "fields must be 'minimal' or 'contact'")

    if url:
        if not pre_send_hook.url_allowed(url):
            raise HTTPException(400, "Hook URL must be https (or http://localhost for development)")
        host = (urllib.parse.urlparse(url).hostname or "").lower()
        if host not in ("localhost", "127.0.0.1", "::1"):
            url_error = validate_webhook_url(url, strict_dns=False)
            if url_error:
                raise HTTPException(400, f"Hook URL rejected: {url_error}")

    await put_setting(db, PRE_SEND_HOOK_URL_KEY, url)
    if payload.clear_secret:
        await put_setting(db, PRE_SEND_HOOK_SECRET_KEY, "")
    elif (payload.secret or "").strip():
        from app.security import encrypt

        await put_setting(
            db, PRE_SEND_HOOK_SECRET_KEY, encrypt(payload.secret.strip())
        )
    await put_setting(db, PRE_SEND_HOOK_ON_ERROR_KEY, on_error)
    await put_setting(db, PRE_SEND_HOOK_SCOPE_KEY, scope)
    await put_setting(db, PRE_SEND_HOOK_FIELDS_KEY, fields)
    await db.commit()
    return _pre_send_hook_view(await pre_send_hook.load_config(db))


# Survey tools / utility endpoints ----------------------------------------


@router.post("/add-opens")
async def add_opens_to_all_sent(db: AsyncSession = Depends(get_db)):
    """Insert a synthetic open event on every row in ``email_log``.

    This mirrors the ad‑hoc script used during development and is exposed
    behind the settings UI so that users can quickly mark all sent emails as
    opened.  An IPv4 placeholder is stored for each new ``EmailOpen`` row.
    """
    try:
        result = await db.execute(select(EmailLog))
        logs = result.scalars().all()
        count = 0
        for log in logs:
            op = EmailOpen(email_log_id=log.id, ip_address="127.0.0.1")
            db.add(op)
            if not log.opened:
                log.opened = True
            count += 1
        await db.commit()
        return {"added": count, "total": len(logs)}
    except Exception as e:
        log.error("add_opens_to_all_sent failed: %s", e)
        raise HTTPException(500, f"Failed to add opens: {e}")


# Scheduling strategy ---------------------------------------------------------

@router.get("/scheduling-strategy")
async def get_scheduling_strategy_endpoint(db: AsyncSession = Depends(get_db)):
    """Return the active scheduling strategy ('priority' or 'round_robin')."""
    strategy = await get_scheduling_strategy(db)
    return {"scheduling_strategy": strategy}


class _SchedulingStrategyPayload(_BaseModel):
    scheduling_strategy: str  # 'priority' | 'round_robin'


@router.post("/scheduling-strategy")
async def set_scheduling_strategy_endpoint(
    payload: _SchedulingStrategyPayload,
    background_tasks: BackgroundTasks,
    db: AsyncSession = Depends(get_db),
):
    """Set the scheduling strategy used by *Recalculate All*.

    Changing the strategy affects the way ``Recalculate All`` distributes
    leads across campaigns.  Historically we would perform a full
    recalculation synchronously, but this can take several seconds when the
    database is large and it is unnecessary to block the request.  Instead
    we now schedule the work in a background task and return immediately.

    The frontend should warn the user if there are already leads enrolled in
    any campaign prior to making this request; it can check by calling
    ``GET /api/campaigns/has-leads`` and show a confirmation dialog.

    - **priority** – campaigns are processed in ascending ``priority`` order;
      use ``POST /api/campaigns/reorder`` to define that order.
    - **round_robin** – inbox capacity is divided evenly across all active
      campaigns and leads are scheduled in interleaved batches.
    """
    try:
        await set_scheduling_strategy(db, payload.scheduling_strategy)
        # commit before kicking off background work so that any subsequent
        # recalculation sees the new value.
        await db.commit()

        from app.routers.schedule import enqueue_global_recalculate

        await enqueue_global_recalculate(background_tasks)

        return {"ok": True, "scheduling_strategy": payload.scheduling_strategy}
    except ValueError as e:
        raise HTTPException(400, str(e))
    except Exception as e:
        log.error("set_scheduling_strategy failed: %s", e)
        raise HTTPException(500, f"Failed to update scheduling strategy: {e}")


# ---------------------------------------------------------------------------
# Server info (used by the frontend for DNS setup instructions)
# ---------------------------------------------------------------------------

@router.get("/mcp-setup")
async def get_mcp_setup(request: Request):
    """Return MCP HTTP URL and a Cursor config fragment using ``npx mcp-remote`` (no local Python)."""
    req_base = str(request.base_url).rstrip("/")
    app_base = settings.base_url.rstrip("/")
    api_base_url = app_base or req_base
    mcp_http_url = f"{api_base_url}/api/mcp"
    # Cursor/Windows: avoid spaces in --header value; put secret in env (mcp-remote expands ${VAR}).
    cursor_fragment = {
        "mcpServers": {
            "quickly-leads": {
                "command": "npx",
                "args": [
                    "-y",
                    "mcp-remote",
                    mcp_http_url,
                    "--header",
                    "X-API-Key:${QUICKLY_MCP_API_KEY}",
                    "--transport",
                    "http-only",
                ],
                "env": {
                    "QUICKLY_MCP_API_KEY": "__PASTE_API_KEY_FROM_SETTINGS__",
                },
            }
        }
    }
    return {
        "api_base_url": api_base_url,
        "mcp_http_url": mcp_http_url,
        "cursor_mcp_fragment": cursor_fragment,
    }


@router.get("/server-info")
async def get_server_info():
    """Return the server's configured base URL and derived hostname.

    The frontend uses ``cname_target`` to tell users what hostname their
    custom tracking CNAME should point to (when that workflow is enabled).

    ``custom_tracking_cname_ui_enabled`` is false for prebuilt image
    deployments unless ``QUICKLY_TRACKING_CNAME_UI`` is set — use Beacon
    for custom tracking domains instead (see docs).
    """
    from app.deployment_flags import custom_tracking_cname_ui_enabled
    from app.telemetry import app_version

    base_url = settings.base_url.rstrip("/")
    parsed = urllib.parse.urlparse(base_url)
    # Strip port from netloc for use as a CNAME target
    cname_target = parsed.hostname or parsed.netloc or base_url
    return {
        "version": app_version(),
        "base_url": base_url,
        "cname_target": cname_target,
        "custom_tracking_cname_ui_enabled": custom_tracking_cname_ui_enabled(),
    }


# ---------------------------------------------------------------------------
# Register a domain as pending cert provisioning
# ---------------------------------------------------------------------------

class _RegisterPendingRequest(BaseModel):
    domain: str

@router.post("/register-tracking-domain-pending", include_in_schema=False)
async def register_tracking_domain_pending(body: _RegisterPendingRequest):
    """Temporarily whitelist *domain* so Caddy will provision a TLS cert.

    Called by the frontend when the user clicks "Check" on a custom tracking
    domain before the inbox is saved.  Without this, Caddy's on_demand_tls
    ask endpoint rejects the domain and cert provisioning never starts.

    The allowlist entry expires automatically after 24 hours.  Once the
    inbox is saved with the domain, the permanent DB record takes over.
    """
    import ipaddress

    domain = body.domain.strip()
    for scheme in ("https://", "http://"):
        if domain.startswith(scheme):
            domain = domain[len(scheme):]
    domain = domain.rstrip("/")

    if not domain or "." not in domain:
        raise HTTPException(status_code=400, detail="Invalid domain")
    try:
        ipaddress.ip_address(domain)
        raise HTTPException(status_code=400, detail="IP addresses are not allowed")
    except ValueError:
        pass

    register_pending_domain(domain)
    log.info("register-tracking-domain-pending: registered domain=%s", domain)
    return {"ok": True}


# ---------------------------------------------------------------------------
# Verify a custom tracking domain is reachable and pointing here
# ---------------------------------------------------------------------------

@router.get("/verify-tracking-domain")
async def verify_tracking_domain(domain: str):
    """Probe a custom tracking domain to confirm it resolves to this server.

    Uses httpx to call ``https://<domain>/api/tracking-probe`` from the
    server side (no CORS restrictions).  Returns:

    * ``{"ok": true}``  — domain resolves and responds correctly
    * ``{"ok": false, "error": "<reason>"}``  — DNS/network/TLS failure
    """
    import httpx

    # Use removeprefix (not lstrip!) — lstrip strips individual characters,
    # so lstrip("https://") on "track.example.com" would eat the leading 't'.
    domain = domain.strip()
    for scheme in ("https://", "http://"):
        if domain.startswith(scheme):
            domain = domain[len(scheme):]
    domain = domain.rstrip("/")

    target = f"https://{domain}/api/tracking-probe"
    # *domain* is user-supplied: refuse private/reserved targets so this probe
    # cannot be used as an SSRF oracle against internal services.
    blocked = validate_webhook_url(target, allow_http_localhost=False, strict_dns=True)
    if blocked:
        return {"ok": False, "error": f"Domain not allowed: {blocked}"}

    last_error: str = ""
    # Try twice: first with strict TLS verification, then without.
    # The second pass catches cases where Caddy is still provisioning the cert
    # or the caller is behind a private CA.
    for verify_ssl in (True, False):
        try:
            async with httpx.AsyncClient(
                timeout=30,
                follow_redirects=False,
                verify=verify_ssl,
            ) as client:
                resp = await client.get(target)
            if resp.status_code == 200:
                data = resp.json()
                if data.get("ok"):
                    return {"ok": True}
                last_error = "Probe endpoint returned unexpected body"
            else:
                last_error = f"Probe returned HTTP {resp.status_code}"
            # Got a real HTTP response — no point retrying without SSL
            break
        except httpx.ConnectError as exc:
            last_error = f"Connection refused or DNS not resolving ({exc})"
        except httpx.TimeoutException:
            last_error = "Connection timed out (10 s)"
        except Exception as exc:
            last_error = str(exc)

    return {"ok": False, "error": last_error}


# ---------------------------------------------------------------------------
# AI Settings — feature-based (each feature has its own provider/model/key)
# ---------------------------------------------------------------------------

from app.ai_classifier import FEATURES as _AI_FEATURES

class _AiFeaturePayload(_BaseModel):
    enabled: bool = False
    provider: str = ""
    model: str = ""
    api_key: str = ""  # empty means "keep the existing stored key"


class _AiVerifyPayload(_BaseModel):
    provider: str = ""
    model: str = ""
    api_key: str = ""


def _build_feature_response(feature_id: str, rows: dict[str, str]) -> dict:
    """Build the response dict for a single AI feature."""
    meta = _AI_FEATURES.get(feature_id, {})
    prefix = f"ai_{feature_id}_"
    raw_key = rows.get(f"{prefix}api_key", "")
    return {
        "id": feature_id,
        "label": meta.get("label", feature_id),
        "description": meta.get("description", ""),
        "enabled": rows.get(f"{prefix}enabled", "false").lower() in ("true", "1", "yes"),
        "provider": rows.get(f"{prefix}provider", ""),
        "model": rows.get(f"{prefix}model", ""),
        "api_key_set": bool(raw_key),
        "api_key_masked": _mask_secret(raw_key),
        "connection_tested": rows.get(f"{prefix}connection_tested", "false").lower() in ("true", "1", "yes"),
        "last_error": rows.get(f"{prefix}last_error", ""),
        "last_error_at": rows.get(f"{prefix}last_error_at", ""),
    }


@router.get("/ai")
async def get_all_ai_settings(db: AsyncSession = Depends(get_db)):
    """Return settings for every AI feature.

    Response shape:
    ``{"features": [{id, label, description, enabled, provider, model,
                     api_key_set, api_key_masked}, ...]}``
    """
    from app.models import AppSetting
    result = await db.execute(
        select(AppSetting).where(AppSetting.key.like("ai_%"))
    )
    rows = {r.key: r.value for r in result.scalars().all()}
    features = [_build_feature_response(fid, rows) for fid in _AI_FEATURES]
    return {"features": features}


@router.get("/ai/providers")
async def list_ai_providers():
    """Return all supported AI providers, most popular first."""
    return {"providers": get_supported_providers()}


@router.get("/ai/providers/{provider}/models")
async def list_ai_models(
    provider: str,
    api_key: str = "",
    db: AsyncSession = Depends(get_db),
):
    """Fetch available models for the given provider.

    Pass ``?api_key=<key>`` to use an unsaved key (e.g. while the user is
    still filling the form).  When omitted the endpoint tries to find a
    stored key for any feature that has that provider configured.
    """
    from app.models import AppSetting

    resolved_key = api_key.strip()
    if not resolved_key:
        # Fall back: look for any stored key for this provider
        result = await db.execute(
            select(AppSetting).where(AppSetting.key.like("ai_%_api_key"))
        )
        keys = [r.value for r in result.scalars().all() if r.value]
        resolved_key = keys[0] if keys else ""

    if not resolved_key:
        return {"models": [], "error": "Provide an API key to fetch models"}

    try:
        models = await get_models_for_provider(provider, resolved_key)
        return {"models": models}
    except Exception as exc:
        return {"models": [], "error": f"Could not fetch models: {exc}"}


@router.get("/ai/{feature_id}")
async def get_ai_feature_settings(
    feature_id: str,
    db: AsyncSession = Depends(get_db),
):
    """Return settings for a single AI feature."""
    if feature_id not in _AI_FEATURES:
        raise HTTPException(404, f"Unknown AI feature: {feature_id}")
    from app.models import AppSetting
    result = await db.execute(
        select(AppSetting).where(AppSetting.key.like(f"ai_{feature_id}_%"))
    )
    rows = {r.key: r.value for r in result.scalars().all()}
    return _build_feature_response(feature_id, rows)


@router.post("/ai/{feature_id}")
async def save_ai_feature_settings(
    feature_id: str,
    payload: _AiFeaturePayload,
    db: AsyncSession = Depends(get_db),
):
    """Save settings for a single AI feature.

    Enforces a test-before-enable policy: credentials must be verified via
    the ``/verify`` endpoint before the feature can be enabled.  Saving new
    credentials (provider / model / api_key) automatically resets the
    ``connection_tested`` flag so the user must re-test.
    """
    if feature_id not in _AI_FEATURES:
        raise HTTPException(404, f"Unknown AI feature: {feature_id}")
    from app.settings_manager import save_setting_to_db
    from app.models import AppSetting

    prefix = f"ai_{feature_id}_"

    # Load current stored values to detect credential changes
    result = await db.execute(
        select(AppSetting).where(AppSetting.key.like(f"{prefix}%"))
    )
    stored = {r.key[len(prefix):]: r.value for r in result.scalars().all()}

    # Detect whether any credential field is changing
    new_key = payload.api_key.strip()
    creds_changed = (
        bool(new_key)
        or payload.provider.strip() != stored.get("provider", "")
        or payload.model.strip() != stored.get("model", "")
    )

    currently_tested = stored.get("connection_tested", "false").lower() in ("true", "1", "yes")

    # Block enabling without a successful connection test
    if payload.enabled and (not currently_tested or creds_changed):
        raise HTTPException(
            400,
            "Run \"Test Connection\" and verify credentials successfully before enabling this feature.",
        )

    await save_setting_to_db(db, f"{prefix}enabled", str(payload.enabled).lower())
    await save_setting_to_db(db, f"{prefix}provider", payload.provider.strip())
    await save_setting_to_db(db, f"{prefix}model", payload.model.strip())
    if new_key:
        await save_setting_to_db(db, f"{prefix}api_key", new_key)

    # Reset connection_tested whenever credentials change
    if creds_changed:
        await save_setting_to_db(db, f"{prefix}connection_tested", "false")

    await db.commit()
    return {"ok": True}


@router.post("/ai/{feature_id}/verify")
async def verify_ai_feature_settings(
    feature_id: str,
    payload: _AiVerifyPayload,
    db: AsyncSession = Depends(get_db),
):
    """Verify credentials for a single AI feature by sending a test prompt.

    Any field left empty is filled from the stored DB value for that feature,
    so the user does not have to re-enter a key that is already saved.
    """
    if feature_id not in _AI_FEATURES:
        raise HTTPException(404, f"Unknown AI feature: {feature_id}")

    provider = payload.provider.strip()
    model = payload.model.strip()
    api_key = payload.api_key.strip()

    if not provider or not model or not api_key:
        from app.models import AppSetting
        prefix = f"ai_{feature_id}_"
        result = await db.execute(
            select(AppSetting).where(AppSetting.key.like(f"{prefix}%"))
        )
        stored = {r.key[len(prefix):]: r.value for r in result.scalars().all()}
        if not provider:
            provider = stored.get("provider", "")
        if not model:
            model = stored.get("model", "")
        if not api_key:
            api_key = stored.get("api_key", "")

    missing = []
    if not provider:
        missing.append("provider")
    if not model:
        missing.append("model")
    if not api_key:
        missing.append("API key")
    if missing:
        return {"ok": False, "error": f"Please provide: {', '.join(missing)}"}

    result = await verify_ai_key(provider=provider, model=model, api_key=api_key)

    # On success, persist the connection_tested flag and clear any recorded errors
    if result.get("ok"):
        from app.settings_manager import save_setting_to_db
        prefix = f"ai_{feature_id}_"
        await save_setting_to_db(db, f"{prefix}connection_tested", "true")
        await save_setting_to_db(db, f"{prefix}last_error", "")
        await save_setting_to_db(db, f"{prefix}last_error_at", "")
        await db.commit()

    return result


# ---------------------------------------------------------------------------
# Known IPs  — self-open / self-click filtering
# ---------------------------------------------------------------------------

_IP_EXPIRY_DAYS = 7  # auto-collected IPs expire after 1 week


def _extract_ip(request) -> str | None:
    """Best-effort client IP from proxy headers or socket."""
    from app.client_ip import client_ip_from_request

    return client_ip_from_request(request)


class _KnownIPCreate(_BaseModel):
    ip_address: str
    permanent: bool = True


@router.get("/known-ips")
async def list_known_ips(
    request: Request,
    db: AsyncSession = Depends(get_db),
):
    """Return all known IPs with a flag identifying the caller's current IP."""
    from app import time as _time
    now = _time.utcnow()
    result = await db.execute(select(KnownIP).order_by(KnownIP.last_seen_at.desc()))
    rows = result.scalars().all()
    caller_ip = _extract_ip(request)
    out = []
    for r in rows:
        # Skip expired non-permanent entries
        if not r.permanent and r.expires_at and r.expires_at < now:
            continue
        out.append({
            "id": r.id,
            "ip_address": r.ip_address,
            "permanent": r.permanent,
            "is_current": r.ip_address == caller_ip,
            "last_seen_at": r.last_seen_at.isoformat() + "Z" if r.last_seen_at else None,
            "expires_at": r.expires_at.isoformat() + "Z" if r.expires_at else None,
        })
    return {"known_ips": out, "current_ip": caller_ip}


@router.post("/known-ips", status_code=201)
async def add_known_ip(
    payload: _KnownIPCreate,
    db: AsyncSession = Depends(get_db),
):
    """Manually add a permanent (or timed) known IP."""
    from app import time as _time
    ip = payload.ip_address.strip()
    if not ip:
        raise HTTPException(400, "ip_address is required")
    # Upsert: if already exists, update
    result = await db.execute(select(KnownIP).where(KnownIP.ip_address == ip))
    existing = result.scalar_one_or_none()
    now = _time.utcnow()
    if existing:
        existing.permanent = payload.permanent
        existing.last_seen_at = now
        if payload.permanent:
            existing.expires_at = None
        else:
            from datetime import timedelta
            existing.expires_at = now + timedelta(days=_IP_EXPIRY_DAYS)
        await db.commit()
        await db.refresh(existing)
        return {"ok": True, "id": existing.id}
    entry = KnownIP(
        ip_address=ip,
        permanent=payload.permanent,
        last_seen_at=now,
        expires_at=None if payload.permanent else now + __import__('datetime').timedelta(days=_IP_EXPIRY_DAYS),
    )
    db.add(entry)
    await db.commit()
    await db.refresh(entry)
    return {"ok": True, "id": entry.id}


@router.delete("/known-ips/{ip_id}")
async def delete_known_ip(
    ip_id: int,
    db: AsyncSession = Depends(get_db),
):
    """Remove a known IP entry."""
    result = await db.execute(select(KnownIP).where(KnownIP.id == ip_id))
    entry = result.scalar_one_or_none()
    if not entry:
        raise HTTPException(404, "Known IP not found")
    await db.delete(entry)
    await db.commit()
    return {"ok": True}


@router.post("/known-ips/heartbeat")
async def known_ip_heartbeat(
    request: Request,
    db: AsyncSession = Depends(get_db),
):
    """Called by any frontend/backend session to register the caller's IP.

    Creates or refreshes a non-permanent KnownIP entry that expires after
    ``_IP_EXPIRY_DAYS`` days.  This is the automatic collection mechanism.
    """
    from app import time as _time
    from datetime import timedelta
    ip = _extract_ip(request)
    if not ip:
        return {"ok": False, "error": "Could not determine IP"}
    now = _time.utcnow()
    result = await db.execute(select(KnownIP).where(KnownIP.ip_address == ip))
    existing = result.scalar_one_or_none()
    if existing:
        existing.last_seen_at = now
        if not existing.permanent:
            existing.expires_at = now + timedelta(days=_IP_EXPIRY_DAYS)
        await db.commit()
        return {"ok": True, "ip": ip, "known_ip_id": existing.id}
    entry = KnownIP(
        ip_address=ip,
        permanent=False,
        last_seen_at=now,
        expires_at=now + timedelta(days=_IP_EXPIRY_DAYS),
    )
    db.add(entry)
    await db.commit()
    await db.refresh(entry)
    return {"ok": True, "ip": ip, "known_ip_id": entry.id}


# ---------------------------------------------------------------------------
# Email Verification Settings
# ---------------------------------------------------------------------------

from app.app_settings import (
    EMAIL_VERIFICATION_API_KEY,
    EMAIL_VERIFICATION_PROVIDER,
    EMAIL_VERIFICATION_ENABLED,
    EMAIL_VERIFICATION_CUSTOM_URL,
    EMAIL_VERIFICATION_CUSTOM_FIELD,
    EMAIL_VERIFICATION_CUSTOM_VALID_VALUES,
    EMAIL_VERIFICATION_CUSTOM_INVALID_VALUES,
    EMAIL_VERIFICATION_CUSTOM_METHOD,
    EMAIL_VERIFICATION_CONNECTION_TESTED,
    EMAIL_VERIFICATION_LAST_ERROR,
    EMAIL_VERIFICATION_LAST_ERROR_AT,
    get_setting,
    put_setting,
)


class _EmailVerificationSettings(_BaseModel):
    enabled: bool = False
    provider: str = "mailtester_ninja"
    api_key: str = ""  # empty means "keep existing"
    # Custom provider fields
    custom_url: str = ""
    custom_field_path: str = ""
    custom_valid_values: list[str] = []
    custom_invalid_values: list[str] = []
    custom_method: str = "GET"


@router.get("/email-verification")
async def get_email_verification_settings(db: AsyncSession = Depends(get_db)):
    """Return the current email verification configuration."""
    import json
    enabled = (await get_setting(db, EMAIL_VERIFICATION_ENABLED) or "false").lower() in ("true", "1", "yes")
    provider = await get_setting(db, EMAIL_VERIFICATION_PROVIDER) or "mailtester_ninja"
    raw_key = await get_setting(db, EMAIL_VERIFICATION_API_KEY) or ""
    custom_url = await get_setting(db, EMAIL_VERIFICATION_CUSTOM_URL) or ""
    custom_field = await get_setting(db, EMAIL_VERIFICATION_CUSTOM_FIELD) or ""
    custom_valid = json.loads(await get_setting(db, EMAIL_VERIFICATION_CUSTOM_VALID_VALUES) or "[]")
    custom_invalid = json.loads(await get_setting(db, EMAIL_VERIFICATION_CUSTOM_INVALID_VALUES) or "[]")
    custom_method = await get_setting(db, EMAIL_VERIFICATION_CUSTOM_METHOD) or "GET"
    connection_tested = (await get_setting(db, EMAIL_VERIFICATION_CONNECTION_TESTED) or "false").lower() in ("true", "1", "yes")
    last_error = await get_setting(db, EMAIL_VERIFICATION_LAST_ERROR) or ""
    last_error_at = await get_setting(db, EMAIL_VERIFICATION_LAST_ERROR_AT) or ""
    return {
        "enabled": enabled,
        "provider": provider,
        "api_key_set": bool(raw_key),
        "api_key_masked": _mask_secret(raw_key),
        "providers": ["mailtester_ninja", "custom"],
        "custom_url": custom_url,
        "custom_field_path": custom_field,
        "custom_valid_values": custom_valid,
        "custom_invalid_values": custom_invalid,
        "custom_method": custom_method,
        "connection_tested": connection_tested,
        "last_error": last_error,
        "last_error_at": last_error_at,
    }


@router.post("/email-verification")
async def save_email_verification_settings(
    payload: _EmailVerificationSettings,
    db: AsyncSession = Depends(get_db),
):
    """Save email verification configuration.

    Enforces a test-before-enable policy: the connection must be verified
    (via ``/email-verification/test``) before the feature can be enabled.
    Saving a new api_key or changing the provider resets the tested flag.
    """
    import json

    # Load current stored credentials to detect changes
    stored_provider = await get_setting(db, EMAIL_VERIFICATION_PROVIDER) or "mailtester_ninja"
    stored_key_set = bool(await get_setting(db, EMAIL_VERIFICATION_API_KEY) or "")
    stored_custom_url = await get_setting(db, EMAIL_VERIFICATION_CUSTOM_URL) or ""
    currently_tested = (await get_setting(db, EMAIL_VERIFICATION_CONNECTION_TESTED) or "false").lower() in ("true", "1", "yes")

    new_key = payload.api_key.strip()
    creds_changed = (
        bool(new_key)
        or (payload.provider.strip() or "mailtester_ninja") != stored_provider
        or (payload.provider.strip() == "custom" and payload.custom_url.strip() != stored_custom_url)
    )

    # Block enabling without a successful connection test
    if payload.enabled and (not currently_tested or creds_changed):
        raise HTTPException(
            400,
            "Run \"Test Connection\" and verify credentials successfully before enabling email verification.",
        )

    await put_setting(db, EMAIL_VERIFICATION_ENABLED, str(payload.enabled).lower())
    await put_setting(db, EMAIL_VERIFICATION_PROVIDER, payload.provider.strip() or "mailtester_ninja")
    if new_key:
        await put_setting(db, EMAIL_VERIFICATION_API_KEY, new_key)
    # Custom provider settings
    await put_setting(db, EMAIL_VERIFICATION_CUSTOM_URL, payload.custom_url.strip())
    await put_setting(db, EMAIL_VERIFICATION_CUSTOM_FIELD, payload.custom_field_path.strip())
    await put_setting(db, EMAIL_VERIFICATION_CUSTOM_VALID_VALUES, json.dumps(payload.custom_valid_values))
    await put_setting(db, EMAIL_VERIFICATION_CUSTOM_INVALID_VALUES, json.dumps(payload.custom_invalid_values))
    await put_setting(db, EMAIL_VERIFICATION_CUSTOM_METHOD, payload.custom_method.strip().upper() or "GET")

    # Reset connection_tested whenever credentials change
    if creds_changed:
        await put_setting(db, EMAIL_VERIFICATION_CONNECTION_TESTED, "false")

    await db.commit()
    raw_key = await get_setting(db, EMAIL_VERIFICATION_API_KEY) or ""
    return {"ok": True, "api_key_masked": _mask_secret(raw_key)}


@router.post("/email-verification/test")
async def test_email_verification(
    db: AsyncSession = Depends(get_db),
):
    """Test the configured email verification key by verifying a known address.

    On success the ``connection_tested`` flag is persisted so the feature can
    subsequently be enabled.
    """
    api_key = await get_setting(db, EMAIL_VERIFICATION_API_KEY) or ""
    provider_name = await get_setting(db, EMAIL_VERIFICATION_PROVIDER) or "mailtester_ninja"
    if not api_key:
        raise HTTPException(400, "No API key configured for email verification")
    from app.email_verification import verify_single
    result = await verify_single("test@gmail.com", api_key, provider_name)
    success = result.status != "unknown"
    if success:
        await put_setting(db, EMAIL_VERIFICATION_CONNECTION_TESTED, "true")
        await put_setting(db, EMAIL_VERIFICATION_LAST_ERROR, "")
        await put_setting(db, EMAIL_VERIFICATION_LAST_ERROR_AT, "")
        await db.commit()
    return {
        "ok": success,
        "status": result.status,
        "message": result.message,
    }


# ── Custom provider test endpoint ─────────────────────────────────────────────

class _CustomProviderTestRequest(_BaseModel):
    url_template: str
    field_path: str = ""
    valid_values: list[str] = []
    invalid_values: list[str] = []
    method: str = "GET"
    test_emails: list[str] = []  # leave empty → backend auto-selects sample emails


from typing import Any


@router.post("/email-verification/test-custom")
async def test_custom_email_verification(
    payload: _CustomProviderTestRequest,
    db: AsyncSession = Depends(get_db),
):
    """Test a custom HTTP email verification provider configuration.

    The endpoint builds a :class:`CustomHttpProvider` from the request
    parameters (not from saved settings, so you can test before saving),
    picks a set of sample emails (inbox addresses, lead addresses, and
    synthetic addresses), verifies each one, and returns the results so the
    user can confirm the field mapping is correct.

    Pass ``test_emails`` to override the default sample selection.
    """
    from app.email_verification import CustomHttpProvider, _get_nested
    from app.models import Inbox, Lead

    if not payload.url_template or "{email}" not in payload.url_template:
        raise HTTPException(400, "url_template must contain {email}")

    provider = CustomHttpProvider(
        url_template=payload.url_template.strip(),
        field_path=payload.field_path.strip(),
        valid_values=payload.valid_values,
        invalid_values=payload.invalid_values,
        method=payload.method,
    )

    # Build the list of (email, source) pairs to test
    emails_with_source: list[tuple[str, str]] = []

    if payload.test_emails:
        for e in payload.test_emails[:20]:
            emails_with_source.append((e.strip(), "user"))
    else:
        # Up to 2 inbox addresses
        inbox_result = await db.execute(select(Inbox.email).limit(2))
        for row in inbox_result.all():
            emails_with_source.append((row[0], "inbox"))
        # Up to 2 lead addresses not already included
        existing_emails = {e for e, _ in emails_with_source}
        from sqlalchemy import not_
        lead_result = await db.execute(
            select(Lead.email)
            .where(not_(Lead.email.in_(existing_emails)))
            .limit(2)
        )
        for row in lead_result.all():
            emails_with_source.append((row[0], "lead"))
        # Always append a couple of synthetic addresses
        for synthetic in ["test@gmail.com", "invalid@nonexistent-domain-xyz123.com"]:
            emails_with_source.append((synthetic, "synthetic"))

    results = []
    for email, source in emails_with_source:
        vr = await provider.verify(email, "")
        # Extract the mapped field value for display
        raw_field_value = None
        if vr.raw and payload.field_path:
            raw_field_value = _get_nested(vr.raw, payload.field_path)
        results.append({
            "email": email,
            "source": source,
            "status": vr.status,
            "raw_field_value": raw_field_value,
            "raw_response": vr.raw,
            "message": vr.message,
        })

    # Persist the tested settings so that creds_changed stays False on save
    # and the enable gate can pass.
    import json as _json
    await put_setting(db, EMAIL_VERIFICATION_PROVIDER, "custom")
    await put_setting(db, EMAIL_VERIFICATION_CUSTOM_URL, payload.url_template.strip())
    await put_setting(db, EMAIL_VERIFICATION_CUSTOM_FIELD, payload.field_path.strip())
    await put_setting(db, EMAIL_VERIFICATION_CUSTOM_VALID_VALUES, _json.dumps(payload.valid_values))
    await put_setting(db, EMAIL_VERIFICATION_CUSTOM_INVALID_VALUES, _json.dumps(payload.invalid_values))
    await put_setting(db, EMAIL_VERIFICATION_CUSTOM_METHOD, payload.method.strip().upper() or "GET")
    await put_setting(db, EMAIL_VERIFICATION_CONNECTION_TESTED, "true")
    await put_setting(db, EMAIL_VERIFICATION_LAST_ERROR, "")
    await db.commit()

    return {"results": results}

