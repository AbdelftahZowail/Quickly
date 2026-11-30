"""System Health API — aggregates status for all monitored services into a
single response so the frontend only needs one round-trip."""
# // BEACON SYNC: This file handles tracking logic that Beacon mirrors.
# // Any changes to tracking behavior, event types, metadata collected, or URL structure
# // must also be reflected in the Beacon service (/beacon or the separate Beacon repo).
# // If you are an AI agent, add a TODO at the end of your response listing what needs to be updated in Beacon.

import asyncio
import json
import logging
import re
import time as _time
import urllib.error
import urllib.request
from collections import defaultdict
from datetime import datetime
from urllib.parse import urlparse

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth import require_admin
from app.database import get_db
from app.models import (
    AppSetting,
    BackgroundJob,
    GmailAccount,
    Inbox,
    Office365Account,
    QueueIncident,
    SmtpAccount,
)
from app.security import resolve_and_check
from app.smtp_utils import derive_inbox_health

log = logging.getLogger("quickly.system_health")

router = APIRouter(prefix="/api/system-health", tags=["system-health"])

# The health snapshot probes provider APIs and tracking domains over the
# network, so a burst of page loads must not repeat those probes.  Fifteen
# seconds keeps the view live enough while collapsing duplicate requests;
# ``?refresh=true`` bypasses the cache for an explicit operator check.
HEALTH_CACHE_TTL_SECONDS = 15.0
_health_cache: dict[str, object] = {"expires": 0.0, "payload": None}


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _gmail_token_status(token_expiry: datetime | None) -> str:
    if not token_expiry:
        return "expired"
    delta = (token_expiry - datetime.utcnow()).total_seconds()
    if delta <= 0:
        return "expired"
    return "valid"


def _o365_token_status(token_expiry: datetime | None) -> str:
    if not token_expiry:
        return "expired"
    delta = (token_expiry - datetime.utcnow()).total_seconds()
    if delta <= 0:
        return "expired"
    return "valid"


_GMAIL_SEND_SCOPE = "https://www.googleapis.com/auth/gmail.send"
_GMAIL_FULL_SCOPES = {
    "https://mail.google.com/",
    "https://www.googleapis.com/auth/gmail.modify",
}


def _parse_scopes(scopes_str: str | None) -> set[str]:
    if not scopes_str:
        return set()
    raw = scopes_str.strip()
    if not raw:
        return set()
    if raw.startswith("["):
        try:
            data = json.loads(raw)
            if isinstance(data, list):
                return {str(s).strip() for s in data if str(s).strip()}
        except json.JSONDecodeError:
            pass
    return {s for s in re.split(r"[\s,]+", raw) if s}


def _gmail_missing_scopes(scopes_str: str | None) -> list[str]:
    granted = _parse_scopes(scopes_str)
    # Any full-access scope covers send capability.
    if granted.intersection(_GMAIL_FULL_SCOPES):
        return []
    if _GMAIL_SEND_SCOPE in granted:
        return []
    return [_GMAIL_SEND_SCOPE]


def _probe_token(url: str, access_token: str) -> str:
    if not access_token:
        return "invalid"
    req = urllib.request.Request(
        url,
        headers={"Authorization": f"Bearer {access_token}"},
        method="GET",
    )
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            if 200 <= resp.getcode() < 300:
                return "valid"
    except urllib.error.HTTPError as e:
        if e.code in (401, 403):
            return "invalid"
        return "unknown"
    except Exception:
        return "unknown"
    return "unknown"


def _probe_gmail(access_token: str) -> str:
    return _probe_token(
        "https://gmail.googleapis.com/gmail/v1/users/me/profile",
        access_token,
    )


def _probe_o365(access_token: str) -> str:
    return _probe_token(
        "https://graph.microsoft.com/v1.0/me?$select=id",
        access_token,
    )


def _outbound_url_error(url: str) -> str | None:
    """Return an error string when *url* is unsafe as an outbound target.

    Every URL probed here (tracking domain, Beacon base URL) comes from user
    configuration, so it is re-resolved immediately before the request and
    private/reserved destinations are refused.
    """
    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https"):
        return "URL scheme must be http or https"
    hostname = (parsed.hostname or "").strip()
    if not hostname:
        return "URL must include a hostname"
    safe, reason = resolve_and_check(hostname, strict_dns=True)
    if not safe:
        return reason
    return None


def _probe_tracking_domain(domain: str) -> str:
    """Return 'ok' if *domain* correctly serves the tracking-probe endpoint.

    Makes a GET to ``https://<domain>/api/tracking-probe`` and checks that the
    response is HTTP 200 with ``{"ok": true}``.  Uses the same httpx library
    (sync client) and the same two-pass SSL strategy as the interactive
    ``verify-tracking-domain`` endpoint so the health status is consistent
    with manual verification.
    """
    import httpx

    if not domain:
        return "error"
    url = f"https://{domain}/api/tracking-probe"
    blocked = _outbound_url_error(url)
    if blocked:
        log.warning("tracking domain probe blocked for %r: %s", domain, blocked)
        return "error"
    for verify_ssl in (True, False):
        try:
            with httpx.Client(timeout=15, follow_redirects=False, verify=verify_ssl) as client:
                resp = client.get(url)
            if resp.status_code == 200:
                try:
                    data = resp.json()
                    return "ok" if data.get("ok") else "error"
                except Exception:
                    return "error"
            # Non-200 from server — domain reachable but not our server
            return "error"
        except httpx.ConnectError:
            pass  # DNS / connection error: retry without SSL verification
        except httpx.TimeoutException:
            return "error"
        except Exception:
            pass  # SSL or other error: retry without SSL verification
    return "error"


def _fetch_beacon_health_payload(base_url: str, setup_token: str | None) -> tuple[str, dict | None]:
    """GET Beacon ``/api/v1/health``. Returns (``'ok'``|``'error'``, parsed JSON or None)."""
    import httpx

    if not base_url or not (setup_token or "").strip():
        return "error", None
    base = base_url.strip().rstrip("/")
    url = f"{base}/api/v1/health"
    blocked = _outbound_url_error(url)
    if blocked:
        log.warning("beacon health probe blocked for %r: %s", base_url, blocked)
        return "error", None
    headers = {"Authorization": f"Bearer {setup_token.strip()}"}
    for verify_ssl in (True, False):
        try:
            with httpx.Client(timeout=15, follow_redirects=False, verify=verify_ssl) as client:
                resp = client.get(url, headers=headers)
            if resp.status_code == 200:
                try:
                    data = resp.json()
                    if not data.get("ok"):
                        return "error", None
                    if not data.get("connected"):
                        return "error", None
                    return "ok", data
                except Exception:
                    return "error", None
            return "error", None
        except httpx.ConnectError:
            pass
        except httpx.TimeoutException:
            return "error", None
        except Exception:
            pass
    return "error", None


def _beacon_registration_actual(data: dict | None, inbox_id: int) -> int:
    if not data:
        return 0
    raw = data.get("registration_counts") or {}
    v = raw.get(str(inbox_id), raw.get(inbox_id))
    if v is None:
        return 0
    return int(v)


# ---------------------------------------------------------------------------
# Main endpoint
# ---------------------------------------------------------------------------

@router.get("")
async def get_system_health(
    refresh: bool = False,
    db: AsyncSession = Depends(get_db),
):
    """Return a single aggregated health snapshot covering:
    - Google OAuth (credentials configured + per-account token status)
    - Microsoft OAuth (credentials configured + per-account token status)
    - Inboxes (list with paused flag)
    - Unibox sync (push vs. polling, in-progress flag)
    - AI features (enabled + whether key is set)
    - Active flags (test mode)
    """
    cached = _health_cache["payload"]
    if not refresh and cached is not None and _time.monotonic() < _health_cache["expires"]:
        return cached
    from app.app_settings import (
        get_google_oauth_credentials,
        get_office365_oauth_credentials,
        get_gmail_sync_config,
        get_test_mode,
    )
    from app.settings_manager import settings as app_settings
    from app.unibox import get_unibox_sync_status
    from app.ai_classifier import FEATURES as AI_FEATURES
    from app.queue_logic import compute_effective_daily_limit

    # ------------------------------------------------------------------
    # Gather non-DB calls concurrently; run DB queries sequentially.
    # AsyncSession does not support concurrent operations on the same session.
    # ------------------------------------------------------------------
    google_creds, o365_creds, unibox_status = await asyncio.gather(
        get_google_oauth_credentials(db),
        get_office365_oauth_credentials(db),
        get_unibox_sync_status(),
    )

    gmail_sync_cfg = await get_gmail_sync_config(db)
    test_mode_val = await get_test_mode(db)
    gmail_rows = await db.execute(
        select(GmailAccount, Inbox).join(Inbox, GmailAccount.inbox_id == Inbox.id).order_by(GmailAccount.created_at.desc())
    )
    o365_rows = await db.execute(
        select(Office365Account, Inbox).join(Inbox, Office365Account.inbox_id == Inbox.id).order_by(Office365Account.created_at.desc())
    )
    smtp_rows = await db.execute(
        select(SmtpAccount, Inbox).join(Inbox, SmtpAccount.inbox_id == Inbox.id).order_by(SmtpAccount.created_at.desc())
    )
    inbox_rows = await db.execute(select(Inbox).order_by(Inbox.id))
    ai_settings_rows = await db.execute(select(AppSetting).where(AppSetting.key.like("ai_%")))

    google_client_id, google_client_secret = google_creds
    o365_client_id, o365_client_secret, o365_tenant_id = o365_creds

    gmail_rows_list = gmail_rows.all()
    o365_rows_list = o365_rows.all()
    smtp_rows_list = smtp_rows.all()
    # Health lookups for SMTP inboxes (used by both the smtp and inbox sections).
    smtp_by_inbox: dict[int, SmtpAccount] = {sa.inbox_id: sa for sa, _inbox in smtp_rows_list}
    inbox_list = list(inbox_rows.scalars().all())

    gmail_probe_results = []
    o365_probe_results = []
    domain_probe_map: dict[int, str] = {}
    if gmail_rows_list:
        gmail_probe_results = await asyncio.gather(
            *[asyncio.to_thread(_probe_gmail, ga.access_token or "") for ga, _ in gmail_rows_list]
        )
    if o365_rows_list:
        o365_probe_results = await asyncio.gather(
            *[asyncio.to_thread(_probe_o365, oa.access_token or "") for oa, _ in o365_rows_list]
        )
    inboxes_with_domains = [(inbox.id, inbox.tracking_domain) for inbox in inbox_list if inbox.tracking_domain]
    if inboxes_with_domains:
        raw_domain_probes = await asyncio.gather(
            *[asyncio.to_thread(_probe_tracking_domain, domain) for _, domain in inboxes_with_domains]
        )
        for (inbox_id, _), result in zip(inboxes_with_domains, raw_domain_probes):
            domain_probe_map[inbox_id] = result

    beacon_probe_map: dict[int, str] = {}
    beacon_reg_fields: dict[int, dict] = {}
    beacon_repaired_ids: list[int] = []

    beacon_by_key: dict[tuple[str, str], list[int]] = defaultdict(list)
    inbox_to_key: dict[int, tuple[str, str]] = {}
    for inbox in inbox_list:
        if not getattr(inbox, "beacon_connected", False) or not inbox.beacon_base_url:
            continue
        url = inbox.beacon_base_url.strip().rstrip("/")
        tok = (getattr(inbox, "beacon_setup_token", None) or "").strip()
        if not url or not tok:
            continue
        key = (url, tok)
        beacon_by_key[key].append(inbox.id)
        inbox_to_key[inbox.id] = key

    unique_beacon_keys = list(beacon_by_key.keys())
    key_to_data: dict[tuple[str, str], dict | None] = {}
    if unique_beacon_keys:
        _fetched = await asyncio.gather(
            *[
                asyncio.to_thread(_fetch_beacon_health_payload, u, t)
                for u, t in unique_beacon_keys
            ]
        )
        for _i, _key in enumerate(unique_beacon_keys):
            _st, _payload = _fetched[_i]
            key_to_data[_key] = _payload if _st == "ok" else None

    from app.beacon_sync import collect_inbox_beacon_items, sync_inbox_tracking_to_beacon

    drift_ids: list[int] = []
    for inbox in inbox_list:
        iid = inbox.id
        if iid not in inbox_to_key:
            continue
        key = inbox_to_key[iid]
        data = key_to_data.get(key)
        if data is None:
            beacon_probe_map[iid] = "error"
            beacon_reg_fields[iid] = {
                "beacon_registration_expected": None,
                "beacon_registration_actual": None,
                "beacon_registration_ok": None,
                "beacon_registration_note": None,
                "beacon_registration_repaired": False,
            }
            continue
        inbox_ids_b = set(data.get("inbox_ids") or [])
        if iid not in inbox_ids_b:
            beacon_probe_map[iid] = "error"
            beacon_reg_fields[iid] = {
                "beacon_registration_expected": None,
                "beacon_registration_actual": None,
                "beacon_registration_ok": None,
                "beacon_registration_note": "This inbox is not listed as connected on Beacon.",
                "beacon_registration_repaired": False,
            }
            continue
        beacon_probe_map[iid] = "ok"
        if "registration_counts" not in data:
            beacon_reg_fields[iid] = {
                "beacon_registration_expected": None,
                "beacon_registration_actual": None,
                "beacon_registration_ok": None,
                "beacon_registration_note": "Beacon does not report registration_counts (upgrade Beacon).",
                "beacon_registration_repaired": False,
            }
            continue
        items = await collect_inbox_beacon_items(db, iid)
        expected = len(items)
        actual = _beacon_registration_actual(data, iid)
        beacon_reg_fields[iid] = {
            "beacon_registration_expected": expected,
            "beacon_registration_actual": actual,
            "beacon_registration_ok": expected == actual,
            "beacon_registration_note": None,
            "beacon_registration_repaired": False,
        }
        if expected != actual:
            drift_ids.append(iid)

    keys_to_refetch: set[tuple[str, str]] = {inbox_to_key[i] for i in drift_ids}
    for iid in drift_ids:
        try:
            await sync_inbox_tracking_to_beacon(db, iid)
            beacon_reg_fields[iid]["beacon_registration_repaired"] = True
            beacon_repaired_ids.append(iid)
        except Exception:
            log.exception("beacon health reconcile: sync failed for inbox_id=%s", iid)

    if keys_to_refetch:
        _keys_list = list(keys_to_refetch)
        _refetched = await asyncio.gather(
            *[
                asyncio.to_thread(_fetch_beacon_health_payload, u, t)
                for u, t in _keys_list
            ]
        )
        for _key, _pair in zip(_keys_list, _refetched):
            _st, _payload = _pair
            if _st == "ok" and _payload:
                key_to_data[_key] = _payload

        for inbox in inbox_list:
            iid = inbox.id
            if iid not in inbox_to_key or beacon_probe_map.get(iid) != "ok":
                continue
            fld = beacon_reg_fields.get(iid)
            if not fld or fld.get("beacon_registration_expected") is None:
                continue
            if inbox_to_key[iid] not in keys_to_refetch:
                continue
            data2 = key_to_data.get(inbox_to_key[iid])
            expected = fld["beacon_registration_expected"]
            actual2 = _beacon_registration_actual(data2, iid)
            ok = actual2 >= expected
            note = None
            if not ok:
                note = (
                    "Registration count still below Quickly after sync; "
                    "check Beacon logs and network."
                )
            elif actual2 > expected:
                note = "Beacon tracks some unregistered leads (harmless)."
            beacon_reg_fields[iid] = {
                **fld,
                "beacon_registration_actual": actual2,
                "beacon_registration_ok": ok,
                "beacon_registration_note": note,
            }

    # ------------------------------------------------------------------
    # Google OAuth
    # ------------------------------------------------------------------
    google_configured = bool(google_client_id and google_client_secret)
    google_accounts = []
    for idx, (ga, inbox) in enumerate(gmail_rows_list):
        probe = gmail_probe_results[idx] if idx < len(gmail_probe_results) else "unknown"
        token_st = _gmail_token_status(ga.token_expiry)
        missing = _gmail_missing_scopes(ga.scopes)
        google_accounts.append({
            "id": ga.id,
            "inbox_id": ga.inbox_id,
            "google_email": ga.google_email,
            "inbox_display_name": inbox.display_name,
            "token_status": token_st,
            "token_valid": token_st == "valid",
            "token_expiry": ga.token_expiry.isoformat() if ga.token_expiry else None,
            "can_refresh": bool(ga.refresh_token),
            "login_status": probe or "unknown",
            "login_valid": probe == "valid",
            "missing_scopes": [{"scope": s, "name": s.split("/")[-1]} for s in missing],
        })

    # ------------------------------------------------------------------
    # Microsoft OAuth
    # ------------------------------------------------------------------
    o365_configured = bool(o365_client_id and o365_client_secret)
    o365_accounts = []
    for idx, (oa, inbox) in enumerate(o365_rows_list):
        probe = o365_probe_results[idx] if idx < len(o365_probe_results) else "unknown"
        token_st = _o365_token_status(oa.token_expiry)
        o365_accounts.append({
            "id": oa.id,
            "inbox_id": oa.inbox_id,
            "microsoft_email": oa.microsoft_email,
            "inbox_display_name": inbox.display_name,
            "token_status": token_st,
            "token_valid": token_st == "valid",
            "token_expiry": oa.token_expiry.isoformat() if oa.token_expiry else None,
            "login_status": probe or "unknown",
            "login_valid": probe == "valid",
        })

    # ------------------------------------------------------------------
    # Generic SMTP
    # ------------------------------------------------------------------
    smtp_accounts = []
    for sa, inbox in smtp_rows_list:
        smtp_accounts.append({
            "id": sa.id,
            "inbox_id": sa.inbox_id,
            "inbox_email": inbox.email,
            "inbox_display_name": inbox.display_name,
            "smtp_host": sa.smtp_host,
            "smtp_port": sa.smtp_port,
            "smtp_use_tls": bool(sa.smtp_use_tls),
            "smtp_use_ssl": bool(sa.smtp_use_ssl),
            "imap_configured": bool((sa.imap_host or "").strip()),
            "last_tested_at": sa.last_tested_at.isoformat() if sa.last_tested_at else None,
            "last_test_ok": bool(sa.last_test_ok),
            "last_test_error": sa.last_test_error or "",
            "last_send_at": sa.last_send_at.isoformat() if sa.last_send_at else None,
            "last_send_error": sa.last_send_error or "",
            "last_diagnostic_at": sa.last_diagnostic_at.isoformat() if sa.last_diagnostic_at else None,
            "health": derive_inbox_health(
                paused=bool(inbox.paused),
                last_send_error=sa.last_send_error or "",
                last_send_at=sa.last_send_at,
                last_test_ok=bool(sa.last_test_ok),
                last_tested_at=sa.last_tested_at,
            ),
        })

    # ------------------------------------------------------------------
    # Inboxes
    # ------------------------------------------------------------------
    _reg_default = {
        "beacon_registration_expected": None,
        "beacon_registration_actual": None,
        "beacon_registration_ok": None,
        "beacon_registration_note": None,
        "beacon_registration_repaired": False,
    }
    inboxes = []
    for inbox in inbox_list:
        reg = {**_reg_default, **beacon_reg_fields.get(inbox.id, {})}
        sa = smtp_by_inbox.get(inbox.id)
        inbox_health = None
        if sa is not None:
            inbox_health = derive_inbox_health(
                paused=bool(inbox.paused),
                last_send_error=sa.last_send_error or "",
                last_send_at=sa.last_send_at,
                last_test_ok=bool(sa.last_test_ok),
                last_tested_at=sa.last_tested_at,
            )
        inboxes.append({
            "id": inbox.id,
            "email": inbox.email,
            "display_name": inbox.display_name,
            "provider": inbox.provider,
            "paused": inbox.paused,
            "health": inbox_health,
            "last_send_error": (sa.last_send_error if sa is not None else "") or "",
            "effective_max_per_day": compute_effective_daily_limit(inbox),
            "tracking_domain": inbox.tracking_domain,
            "tracking_domain_status": domain_probe_map.get(inbox.id),
            "beacon_connected": getattr(inbox, "beacon_connected", False),
            "beacon_base_url": getattr(inbox, "beacon_base_url", None),
            "beacon_status": beacon_probe_map.get(inbox.id),
            **reg,
        })

    # ------------------------------------------------------------------
    # AI features
    # ------------------------------------------------------------------
    ai_rows_dict = {r.key: r.value for r in ai_settings_rows.scalars().all()}

    def _build_ai(fid: str) -> dict:
        meta = AI_FEATURES.get(fid, {})
        prefix = f"ai_{fid}_"
        raw_key = ai_rows_dict.get(f"{prefix}api_key", "")
        return {
            "id": fid,
            "label": meta.get("label", fid),
            "enabled": ai_rows_dict.get(f"{prefix}enabled", "false").lower() in ("true", "1", "yes"),
            "api_key_set": bool(raw_key),
            "connection_tested": ai_rows_dict.get(f"{prefix}connection_tested", "false").lower() in ("true", "1", "yes"),
            "last_error": ai_rows_dict.get(f"{prefix}last_error", ""),
            "last_error_at": ai_rows_dict.get(f"{prefix}last_error_at", ""),
        }

    ai_features = [_build_ai(fid) for fid in AI_FEATURES]

    # ------------------------------------------------------------------
    # Email verification
    # ------------------------------------------------------------------
    from app.app_settings import (
        get_setting as _get_setting,
        EMAIL_VERIFICATION_ENABLED,
        EMAIL_VERIFICATION_PROVIDER,
        EMAIL_VERIFICATION_API_KEY,
        EMAIL_VERIFICATION_CONNECTION_TESTED,
        EMAIL_VERIFICATION_LAST_ERROR,
        EMAIL_VERIFICATION_LAST_ERROR_AT,
    )
    ev_enabled = (await _get_setting(db, EMAIL_VERIFICATION_ENABLED) or "false").lower() in ("true", "1", "yes")
    ev_provider = await _get_setting(db, EMAIL_VERIFICATION_PROVIDER) or "mailtester_ninja"
    ev_api_key_set = bool(await _get_setting(db, EMAIL_VERIFICATION_API_KEY) or "")
    ev_connection_tested = (await _get_setting(db, EMAIL_VERIFICATION_CONNECTION_TESTED) or "false").lower() in ("true", "1", "yes")
    ev_last_error = await _get_setting(db, EMAIL_VERIFICATION_LAST_ERROR) or ""
    ev_last_error_at = await _get_setting(db, EMAIL_VERIFICATION_LAST_ERROR_AT) or ""

    # ------------------------------------------------------------------
    # Unibox / Gmail push sync
    # ------------------------------------------------------------------
    push_topic = (gmail_sync_cfg or {}).get("push_topic", "")
    sync_interval = int((gmail_sync_cfg or {}).get("sync_interval_minutes", 5))

    # ------------------------------------------------------------------
    # Active flags
    # ------------------------------------------------------------------
    test_mode = bool(test_mode_val)

    from app.telemetry import app_version

    # Durable background-job backlog: queued/running counts, oldest queued age
    # and active work by kind, so operators can see a stuck recalculation or a
    # webhook retry storm without querying the table.
    job_status_rows = (
        await db.execute(
            select(BackgroundJob.status, func.count()).group_by(BackgroundJob.status)
        )
    ).all()
    job_counts = {status: int(count) for status, count in job_status_rows}
    oldest_queued_at = await db.scalar(
        select(func.min(BackgroundJob.run_at)).where(
            BackgroundJob.status == "queued"
        )
    )
    active_kind_rows = (
        await db.execute(
            select(BackgroundJob.kind, func.count())
            .where(BackgroundJob.status.in_(("queued", "running")))
            .group_by(BackgroundJob.kind)
        )
    ).all()

    # Connection-pool saturation is the first signal of worker/request overload.
    try:
        from app.database import engine as _engine

        _pool = _engine.pool

        def _pool_metric(name):
            try:
                return int(getattr(_pool, name)())
            except Exception:
                return None

        db_pool = {
            "size": _pool_metric("size"),
            "checked_out": _pool_metric("checkedout"),
            "overflow": _pool_metric("overflow"),
        }
    except Exception:
        db_pool = {}

    from app.queue_audit import read_audit_state
    from app.queue_mode import get_mode

    audit_state = await read_audit_state(db)
    unresolved_incidents = int(
        await db.scalar(
            select(func.count(QueueIncident.id)).where(
                QueueIncident.resolved.is_(False)
            )
        )
        or 0
    )
    last_incident_row = (
        await db.execute(
            select(QueueIncident)
            .order_by(QueueIncident.created_at.desc(), QueueIncident.id.desc())
            .limit(1)
        )
    ).scalar_one_or_none()

    from app.queue_mode import LEGACY_AVAILABLE as _legacy_available

    repairs = sum(
        int(row.get("repairs") or 0)
        for row in (audit_state.get("days") or {}).values()
        if isinstance(row, dict)
    )

    from app.app_settings import QUEUE_AUDIT_LEGACY_LATCHED_KEY, get_setting
    from app.queue_audit import recent_legacy_wins

    legacy_wins = await recent_legacy_wins(db)

    latched = (await get_setting(db, QUEUE_AUDIT_LEGACY_LATCHED_KEY) or "") == "1"

    queue_health = {
        "mode": await get_mode(db),
        "latched": latched,
        "last_audit_at": audit_state.get("last_run_at"),
        "repairs": repairs,
        "legacy_wins": legacy_wins,
        "unresolved_incidents": unresolved_incidents,
        "last_incident": (
            {
                "created_at": (
                    last_incident_row.created_at.isoformat() + "Z"
                    if last_incident_row is not None
                    and last_incident_row.created_at is not None
                    else None
                ),
                "reason_codes": list(last_incident_row.reason_codes or []),
                "resolved": bool(last_incident_row.resolved),
            }
            if last_incident_row is not None
            else None
        ),
        "legacy_available": bool(_legacy_available),
    }

    payload = {
        "version": app_version(),
        "queue": queue_health,
        "durable_jobs": {
            "queued": job_counts.get("queued", 0),
            "running": job_counts.get("running", 0),
            "backlog": int(job_counts.get("queued", 0)) + int(job_counts.get("running", 0)),
            "failed": job_counts.get("failed", 0),
            "completed": job_counts.get("completed", 0),
            "oldest_queued_at": (
                oldest_queued_at.isoformat() + "Z" if oldest_queued_at else None
            ),
            "active_by_kind": {
                kind: int(count) for kind, count in active_kind_rows
            },
        },
        "db_pool": db_pool,
        "google_oauth": {
            "configured": google_configured,
            "accounts": google_accounts,
        },
        "microsoft_oauth": {
            "configured": o365_configured,
            "accounts": o365_accounts,
        },
        "smtp": {
            "accounts": smtp_accounts,
        },
        "inboxes": inboxes,
        "unibox_sync": {
            "push_enabled": bool(push_topic),
            "push_topic": push_topic,
            "sync_interval_minutes": sync_interval,
            "initial_list_sync_in_progress": unibox_status.get("initial_list_sync_in_progress", False),
            "inflight_inbox_ids": unibox_status.get("inflight_inbox_ids", []),
        },
        "ai_features": ai_features,
        "email_verification": {
            "enabled": ev_enabled,
            "provider": ev_provider,
            "api_key_set": ev_api_key_set,
            "connection_tested": ev_connection_tested,
            "last_error": ev_last_error,
            "last_error_at": ev_last_error_at,
        },
        "flags": {
            "test_mode": test_mode,
        },
        "beacon_reconciliation": {
            "repaired_inbox_ids": beacon_repaired_ids,
        },
    }
    _health_cache["payload"] = payload
    _health_cache["expires"] = _time.monotonic() + HEALTH_CACHE_TTL_SECONDS
    return payload


class _QueueModePayload(BaseModel):
    mode: str


@router.post("/queue-mode")
async def set_queue_mode(
    payload: _QueueModePayload,
    db: AsyncSession = Depends(get_db),
    _admin=Depends(require_admin),
):
    """Switch between the v2 scheduler and the temporary legacy engine."""
    from app.app_settings import (
        QUEUE_AUDIT_LATCH_CLEARED_AT_KEY,
        QUEUE_AUDIT_LEGACY_LATCHED_KEY,
        put_setting,
    )
    from app.queue_audit import record_mode_switch
    from app.queue_mode import LEGACY_AVAILABLE, MODE_LEGACY, MODE_V2, get_mode, set_mode

    requested = (payload.mode or "").strip().lower()
    if requested not in (MODE_V2, MODE_LEGACY):
        raise HTTPException(400, "mode must be 'v2' or 'legacy'")
    if requested == MODE_LEGACY and not LEGACY_AVAILABLE:
        raise HTTPException(409, "The previous engine is not available on this install")

    current = await get_mode(db)
    changed = current != requested
    if changed:
        await set_mode(db, requested)
    if requested == MODE_V2:
        # An explicit operator choice clears the automatic latch so a fresh run
        # of trial wins can latch again; an old failed rebuild stops counting.
        await put_setting(db, QUEUE_AUDIT_LEGACY_LATCHED_KEY, "0")
        from app import time as time_provider

        await put_setting(
            db,
            QUEUE_AUDIT_LATCH_CLEARED_AT_KEY,
            time_provider.utcnow().isoformat() + "Z",
        )
    if changed:
        await record_mode_switch(db, current, requested, source="api")
    if changed or requested == MODE_V2:
        await db.commit()
        _health_cache.update({"expires": 0.0, "payload": None})

    return {
        "ok": True,
        "mode": requested,
        "legacy_available": bool(LEGACY_AVAILABLE),
    }
