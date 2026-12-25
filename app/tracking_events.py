"""Shared email tracking side effects (open, click, unsubscribe).

Used by the public tracking router and the Beacon ingest endpoint.
"""
from __future__ import annotations

# // BEACON SYNC: This file handles tracking logic that Beacon mirrors.
# // Any changes to tracking behavior, event types, metadata collected, or URL structure
# // must also be reflected in the Beacon service (/beacon or the separate Beacon repo).
# // If you are an AI agent, add a TODO at the end of your response listing what needs to be updated in Beacon.

import logging
import os
from datetime import timedelta
from typing import TYPE_CHECKING

from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from app import time as time_provider
from app.models import (
    CampaignLead,
    EmailClick,
    EmailLog,
    EmailOpen,
    KnownIP,
    Lead,
    LeadUnsubscribeToken,
    QueueSlot,
    TrackedLink,
)
from app.webhooks import fire_webhook_event

if TYPE_CHECKING:
    pass

log = logging.getLogger("quickly.tracking_events")


# Tracking pixels and click redirects are retried by mail clients, proxies and
# link scanners. The same log + IP inside this many seconds is treated as one
# event, so retries do not inflate open/click totals or re-fire webhooks.
def _dedupe_seconds_from_env() -> int:
    raw = os.getenv("QUICKLY_TRACKING_DEDUPE_SECONDS", "5") or "5"
    try:
        return max(0, int(raw))
    except ValueError:
        log.warning("Invalid QUICKLY_TRACKING_DEDUPE_SECONDS=%r; using 5", raw)
        return 5


TRACKING_DEDUPE_SECONDS = _dedupe_seconds_from_env()

_UNSUBSCRIBE_HTML = """<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="UTF-8">
  <meta name="viewport" content="width=device-width, initial-scale=1.0">
  <title>Unsubscribed</title>
  <style>
    body { font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', sans-serif;
           display: flex; align-items: center; justify-content: center;
           min-height: 100vh; margin: 0; background: #f9fafb; }
    .card { background: #fff; border-radius: 12px; padding: 48px 40px;
            box-shadow: 0 4px 24px rgba(0,0,0,.08); text-align: center; max-width: 420px; }
    .icon { font-size: 48px; margin-bottom: 16px; }
    h1 { margin: 0 0 8px; font-size: 24px; color: #111; }
    p  { color: #555; margin: 0; }
  </style>
</head>
<body>
  <div class="card">
    <div class="icon">✓</div>
    <h1>You've been unsubscribed</h1>
    <p>You will no longer receive emails from us.<br>
       If this was a mistake please contact the sender directly.</p>
  </div>
</body>
</html>"""

ALREADY_UNSUBSCRIBED_HTML = _UNSUBSCRIBE_HTML.replace(
    "You've been unsubscribed",
    "Already unsubscribed",
).replace(
    "You will no longer receive emails from us.<br>If this was a mistake please contact the sender directly.",
    "You are already unsubscribed and will not receive any more emails from us.",
)

CONFIRM_UNSUBSCRIBE_HTML = (
    _UNSUBSCRIBE_HTML.split("<body>")[0].replace("<title>Unsubscribed", "<title>Unsubscribe")
    + """<body>
  <div class="card">
    <h1>Unsubscribe?</h1>
    <p>Press the button to stop receiving these emails.</p>
    <form method="post" style="margin-top: 24px">
      <button type="submit" style="font-size: 16px; padding: 12px 24px; border: 0;
              border-radius: 8px; background: #111; color: #fff; cursor: pointer">Unsubscribe</button>
    </form>
  </div>
</body>
</html>"""
)

INVALID_UNSUBSCRIBE_HTML = "<p>Invalid or expired unsubscribe link.</p>"


async def is_known_ip(db: AsyncSession, ip: str | None) -> bool:
    if not ip:
        return False
    now = time_provider.utcnow()
    result = await db.execute(
        select(KnownIP).where(
            KnownIP.ip_address == ip,
            (KnownIP.permanent == True) | (KnownIP.expires_at > now),  # noqa: E712
        )
    )
    return result.scalar_one_or_none() is not None


async def resolve_email_log_for_open(db: AsyncSession, token: str) -> EmailLog | None:
    result = await db.execute(select(EmailLog).where(EmailLog.open_token == token))
    email_log = result.scalar_one_or_none()
    if email_log is None:
        try:
            log_id = int(token)
            result = await db.execute(select(EmailLog).where(EmailLog.id == log_id))
            email_log = result.scalar_one_or_none()
        except (ValueError, TypeError):
            pass
    return email_log


async def _lock_email_log_row(db: AsyncSession, email_log_id: int) -> None:
    """Take the row lock that makes check-then-insert atomic for one log."""
    await db.execute(
        select(EmailLog.id).where(EmailLog.id == email_log_id).with_for_update()
    )


async def _duplicate_tracking_event(
    db: AsyncSession, model, timestamp_col, email_log_id: int, ip: str | None
) -> bool:
    """True when the same log + IP already produced *model* inside the window.

    Takes the email-log row lock first, so two overlapping retries cannot both
    pass the check and insert a duplicate event.
    """
    if not ip or TRACKING_DEDUPE_SECONDS <= 0:
        return False
    await _lock_email_log_row(db, email_log_id)
    cutoff = time_provider.utcnow() - timedelta(seconds=TRACKING_DEDUPE_SECONDS)
    duplicate = await db.scalar(
        select(model.id)
        .where(
            model.email_log_id == email_log_id,
            model.ip_address == ip,
            timestamp_col >= cutoff,
        )
        .limit(1)
    )
    return duplicate is not None


async def record_email_open(db: AsyncSession, token: str, ip: str | None) -> bool:
    """Persist open event if applicable. Returns True if an open was recorded."""
    email_log = await resolve_email_log_for_open(db, token)
    if not email_log:
        return False
    if await is_known_ip(db, ip):
        log.debug("open: skipping known IP %s for log_id=%s", ip, email_log.id)
        return False
    if await _duplicate_tracking_event(db, EmailOpen, EmailOpen.opened_at, email_log.id, ip):
        return False
    if not email_log.opened:
        email_log.opened = True
    db.add(
        EmailOpen(
            email_log_id=email_log.id,
            ip_address=ip,
            opened_at=time_provider.utcnow(),
        )
    )
    await db.commit()
    await fire_webhook_event(
        db,
        "email.opened",
        {
            "email_log_id": email_log.id,
            "lead_id": email_log.lead_id,
            "campaign_id": email_log.campaign_id,
            "ip_address": ip,
            "timestamp": time_provider.utcnow().isoformat() + "Z",
        },
    )
    return True


async def resolve_click_redirect_url(db: AsyncSession, token: str) -> str | None:
    result = await db.execute(select(TrackedLink).where(TrackedLink.token == token))
    tracked = result.scalar_one_or_none()
    if not tracked:
        return None
    return tracked.original_url


async def record_email_click(db: AsyncSession, token: str, ip: str | None) -> bool:
    """Record click when TrackedLink exists and rules allow. Returns True if recorded."""
    result = await db.execute(select(TrackedLink).where(TrackedLink.token == token))
    tracked = result.scalar_one_or_none()
    if not tracked:
        return False
    email_log_result = await db.execute(select(EmailLog).where(EmailLog.id == tracked.email_log_id))
    email_log = email_log_result.scalar_one_or_none()
    if not email_log:
        return False
    if await is_known_ip(db, ip):
        log.debug("click: skipping known IP %s for log_id=%s", ip, email_log.id)
        return False
    if await _duplicate_tracking_event(db, EmailClick, EmailClick.clicked_at, tracked.email_log_id, ip):
        return False
    if not email_log.clicked:
        email_log.clicked = True
    db.add(
        EmailClick(
            email_log_id=tracked.email_log_id,
            ip_address=ip,
            clicked_at=time_provider.utcnow(),
        )
    )
    await db.commit()
    await fire_webhook_event(
        db,
        "email.clicked",
        {
            "email_log_id": tracked.email_log_id,
            "lead_id": email_log.lead_id,
            "campaign_id": email_log.campaign_id,
            "original_url": tracked.original_url,
            "ip_address": ip,
            "timestamp": time_provider.utcnow().isoformat() + "Z",
        },
    )
    return True


async def unsubscribe_page(db: AsyncSession, token: str) -> tuple[str, int]:
    """Page for opening the link; changes nothing.  Return (html_body, http_status)."""
    row = (
        await db.execute(select(LeadUnsubscribeToken).where(LeadUnsubscribeToken.token == token))
    ).scalar_one_or_none()
    if not row:
        return INVALID_UNSUBSCRIBE_HTML, 404
    status = await db.scalar(
        select(CampaignLead.enrollment_status).where(
            CampaignLead.lead_id == row.lead_id,
            CampaignLead.campaign_id == row.campaign_id,
        )
    )
    if status in (None, "unsubscribed"):
        return ALREADY_UNSUBSCRIBED_HTML, 200
    return CONFIRM_UNSUBSCRIBE_HTML, 200


async def process_unsubscribe(db: AsyncSession, token: str) -> tuple[str, int]:
    """Run unsubscribe flow; return (html_body, http_status)."""
    result = await db.execute(select(LeadUnsubscribeToken).where(LeadUnsubscribeToken.token == token))
    row = result.scalar_one_or_none()
    if not row:
        return INVALID_UNSUBSCRIBE_HTML, 404

    lead_res = await db.execute(select(Lead).where(Lead.id == row.lead_id))
    lead = lead_res.scalar_one_or_none()

    already_done = False
    cl_res = await db.execute(
        select(CampaignLead).where(
            CampaignLead.lead_id == row.lead_id,
            CampaignLead.campaign_id == row.campaign_id,
        )
    )
    cl = cl_res.scalar_one_or_none()
    if not cl:
        already_done = True
    else:
        if cl.enrollment_status == "unsubscribed":
            already_done = True
        else:
            cl.enrollment_status = "unsubscribed"
            cl.interest_status = None
            log.info(
                "Unsubscribed lead_id=%s via campaign_id=%s token=%s",
                row.lead_id,
                row.campaign_id,
                token,
            )
        await db.execute(delete(QueueSlot).where(QueueSlot.campaign_lead_id == cl.id))

    await db.commit()

    if not already_done and lead and cl:
        await fire_webhook_event(
            db,
            "lead.unsubscribed",
            {
                "lead_id": row.lead_id,
                "lead_email": lead.email if lead else "",
                "campaign_id": row.campaign_id,
                "timestamp": time_provider.utcnow().isoformat() + "Z",
            },
        )
        await fire_webhook_event(
            db,
            "lead.status_changed",
            {
                "lead_id": row.lead_id,
                "lead_email": lead.email if lead else "",
                "campaign_id": row.campaign_id,
                "old_enrollment_status": "active",
                "new_enrollment_status": "unsubscribed",
                "timestamp": time_provider.utcnow().isoformat() + "Z",
            },
        )

    html = ALREADY_UNSUBSCRIBED_HTML if already_done else _UNSUBSCRIBE_HTML
    return html, 200
