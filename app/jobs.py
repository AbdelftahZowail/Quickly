"""Background job: send due emails from the queue."""
# // BEACON SYNC: This file handles tracking logic that Beacon mirrors.
# // Any changes to tracking behavior, event types, metadata collected, or URL structure
# // must also be reflected in the Beacon service (/beacon or the separate Beacon repo).
# // If you are an AI agent, add a TODO at the end of your response listing what needs to be updated in Beacon.

import asyncio
import logging
import os
import random
import re
import secrets
from datetime import datetime, date, time, timedelta
from email.utils import make_msgid
from sqlalchemy import delete, select, func, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload
try:
    from zoneinfo import ZoneInfo
except ImportError:
    ZoneInfo = None  # type: ignore[assignment,misc]

from app.settings_manager import settings
from app.database import AsyncSessionLocal
from app.models import (
    QueueSlot,
    CampaignLead,
    Campaign,
    Sequence,
    SequenceVariant,
    Lead,
    Inbox,
    EmailLog,
    LeadReply,
    GmailAccount,
    Office365Account,
    LeadUnsubscribeToken,
    Office365Message,
    CustomEmailOverride,
)
from app.sender import send_email, render_body, get_lead_data, RenderContext, SendResult, SendFailure, build_quote_html, build_quote_plain, _plain_to_quoted_html, _strip_html_tags
from app.email_html import normalize_email_html
from app.webhooks import fire_webhook_event
from app.app_settings import get_google_oauth_credentials, get_office365_oauth_credentials
from app import time as time_provider
from app.queue_logic import _parse_time, compute_effective_daily_limit
from app.campaign_lead_status import campaign_lead_may_receive_sends
from app import pre_send_hook

log = logging.getLogger(__name__)


async def _enqueue_scoped_recalculation(campaign_ids) -> None:
    """Enqueue one scoped (per-campaign) recalculation per id; never a full rebuild."""
    from app.durable_jobs import enqueue_job_in_new_session

    for cid in sorted({int(c) for c in campaign_ids if c is not None}):
        await enqueue_job_in_new_session(
            "recalculate_campaign",
            payload={"campaign_id": cid},
            dedupe_key=f"recalculate_campaign:{cid}",
        )


# ---------------------------------------------------------------------------
# Inbox auth-failure circuit breaker
# ---------------------------------------------------------------------------
# A broken credential (SMTP 535, revoked OAuth grant, …) is deterministic:
# retrying every scan tick only piles up connections, blocking SMTP calls and
# duplicate failure notifications.  After an auth failure we
#   (a) pause the inbox in the DB (persists across restarts), and
#   (b) trip an in-memory cooldown so slots already dispatched for that inbox
#       in the same scan tick skip immediately instead of each attempting
#       another login.
_AUTH_FAILURE_COOLDOWN = timedelta(minutes=15)
_inbox_auth_cooldown_until: dict[int, datetime] = {}


def _inbox_auth_cooldown_active(inbox_id: int, now: datetime) -> bool:
    """Return True while *inbox_id* is inside its post-auth-failure cooldown."""
    until = _inbox_auth_cooldown_until.get(inbox_id)
    if not until:
        return False
    if until <= now:
        _inbox_auth_cooldown_until.pop(inbox_id, None)
        return False
    return True


def _mark_inbox_auth_failure(inbox_id: int, now: datetime) -> None:
    """Trip the in-memory cooldown for *inbox_id*."""
    _inbox_auth_cooldown_until[inbox_id] = now + _AUTH_FAILURE_COOLDOWN


def clear_inbox_auth_failure(inbox_id: int) -> None:
    """Clear the in-memory auth-failure cooldown for *inbox_id*.

    Call this whenever the operator has plausibly fixed the credential —
    resuming a paused inbox or passing an SMTP connection test — so queued
    slots are attempted again immediately instead of being skipped for the
    rest of the 15-minute cooldown.
    """
    _inbox_auth_cooldown_until.pop(inbox_id, None)


def _auth_failure_event_data(inbox: Inbox, result: SendFailure) -> dict:
    """Build a correctly-labelled auth-failure event payload for notifications."""
    return {
        "inbox_id": inbox.id,
        "inbox_email": inbox.email,
        "provider": inbox.provider or "gmail",
        "error_type": result.error_type,
        "error": result.message,
        "timestamp": time_provider.utcnow().isoformat() + "Z",
    }


async def _alert_repeated_send_failure(
    session: AsyncSession, inbox: Inbox, last_send_error: str = ""
) -> None:
    """Fire a webhook/notification once an inbox crosses the failure threshold.

    Transient connection failures used to be swallowed: the email log row was
    deleted, the slot kept, and the inbox kept showing a green "Active" badge
    while nothing was delivered.  Persisting ``last_send_error`` makes the
    failure visible; this makes it *alertable*.
    """
    from app.smtp_utils import (
        SMTP_FAILURE_NOTIFY_THRESHOLD,
        smtp_failure_streak,
        reset_smtp_failure_streak,
    )

    streak = smtp_failure_streak(inbox.id)
    if streak < SMTP_FAILURE_NOTIFY_THRESHOLD:
        # Alert once per failure run (when the streak first reaches the
        # threshold), not on every subsequent attempt — but *do* fire when the
        # streak is already past the threshold, otherwise a run that includes
        # permanent failures as well as transient ones never alerts at all.
        return
    reset_smtp_failure_streak(inbox.id)
    await fire_webhook_event(
        session,
        "inbox.send_failing",
        {
            "inbox_id": inbox.id,
            "inbox_email": inbox.email,
            "provider": inbox.provider or "gmail",
            "consecutive_failures": streak,
            "last_send_error": last_send_error or "unknown error",
            "timestamp": time_provider.utcnow().isoformat() + "Z",
        },
    )


# inbox_id -> campaign day an "email refused" alert last went out.
_rejected_send_alerted: dict[int, date] = {}


async def _postpone_rejected_send(
    session: AsyncSession, slot: QueueSlot, campaign: Campaign, inbox: Inbox, message: str
) -> None:
    """Move the lead's remaining steps on by a sending day and tell the operator.

    The provider refused the request, not the address, so the lead keeps its
    place.  Retrying every scan would repeat the same refusal all day.  Later
    steps move too: a follow-up must not overtake the refused email.
    """
    from app.queue_logic import (
        _campaign_now,
        _to_utc_naive,
        _utc_to_campaign_local,
        next_business_date,
    )

    today = _campaign_now(campaign).date()
    sending_days = campaign.sending_days or [0, 1, 2, 3, 4]
    rows = (
        await session.execute(
            select(QueueSlot.id, QueueSlot.scheduled_date)
            .where(
                QueueSlot.campaign_lead_id == slot.campaign_lead_id,
                QueueSlot.sequence_index >= slot.sequence_index,
            )
            .order_by(QueueSlot.sequence_index)
        )
    ).all()
    previous = retry_on = None
    for slot_id, scheduled in rows:
        local = _utc_to_campaign_local(scheduled, campaign)
        day = next_business_date(max(local.date(), today), sending_days, 1)
        if previous is not None and day <= previous:
            day = next_business_date(previous, sending_days, 1)
        previous = day
        retry_on = retry_on or day
        # By id: a rebuild may have replaced the row while the email was in flight.
        await session.execute(
            update(QueueSlot)
            .where(QueueSlot.id == slot_id)
            .values(scheduled_date=_to_utc_naive(datetime.combine(day, local.time()), campaign))
            .execution_options(synchronize_session=False)
        )

    if _rejected_send_alerted.get(inbox.id) == today:
        return
    _rejected_send_alerted[inbox.id] = today
    await fire_webhook_event(
        session,
        "inbox.send_failing",
        {
            "inbox_id": inbox.id,
            "inbox_email": inbox.email,
            "provider": inbox.provider or "gmail",
            "consecutive_failures": 1,
            "last_send_error": message,
            "retry_on": (retry_on or next_business_date(today, sending_days, 1)).isoformat(),
            "timestamp": time_provider.utcnow().isoformat() + "Z",
        },
    )


async def _pre_send_hook_gate(
    session: AsyncSession, slot: QueueSlot, cl: CampaignLead, lead: Lead, campaign: Campaign
) -> bool:
    """Ask the pre-send decision hook, if one is configured, before a send.

    Returns True when the send may go ahead.  Off unless a hook URL is set,
    never asked in test mode, and asked for the first email or for every
    email depending on the configured scope.

    ``allow`` sends.  ``hold`` keeps the queue slot and asks again after the
    hook's ``retry_after_seconds`` (six hours by default).  ``deny`` pauses
    the enrolment and drops its queue slots, with the reason and reference
    kept on the lead.  A hook that cannot answer follows
    ``PRE_SEND_HOOK_ON_ERROR``: ``allow`` (the default, fail open) sends and
    logs a warning; ``hold`` keeps the slot for a later scan.
    """
    if settings.test_mode:
        return True
    config = await pre_send_hook.load_config(session)
    if not config.enabled:
        return True
    if not config.checks_sequence(slot.sequence_index):
        return True

    result = await pre_send_hook.decide(session, lead, campaign, config)
    if not result.cached:
        # The recorded decision must survive whatever happens to the send below.
        await session.commit()
    if result.ok:
        return True
    if result.decision == "error":
        if config.on_error == pre_send_hook.ON_ERROR_HOLD:
            log.warning(
                "send_slot_job: pre-send hook unavailable, slot %d for lead %s kept: %s",
                slot.id, lead.email, result.error,
            )
            return False
        log.warning(
            "send_slot_job: pre-send hook unavailable, sending to lead %s anyway: %s",
            lead.email, result.error,
        )
        return True
    if result.decision == "hold":
        log.info("send_slot_job: pre-send hook held lead %s for now: %s", lead.email, result.summary())
        return False

    log.warning(
        "send_slot_job: pre-send hook denied lead %s, pausing enrolment %d: %s",
        lead.email, cl.id, result.summary(),
    )
    cl.sending_paused = True
    from sqlalchemy import delete as _sql_delete
    await session.execute(_sql_delete(QueueSlot).where(QueueSlot.campaign_lead_id == cl.id))
    await fire_webhook_event(session, "lead.status_changed", {
        "lead_id": lead.id, "lead_email": lead.email,
        "campaign_id": campaign.id,
        "old_status": "active", "new_status": "paused",
        "old_enrollment_status": cl.enrollment_status, "new_enrollment_status": cl.enrollment_status,
        "sending_paused": True,
        "reason": f"Pre-send hook: {result.summary()}",
        "pre_send_decision": result.decision,
        "pre_send_reference": result.reference,
        "timestamp": time_provider.utcnow().isoformat() + "Z",
    })
    await session.commit()
    return False


async def _update_enrollment_after_send(session: AsyncSession, cl: CampaignLead, campaign: Campaign, sequence: Sequence) -> None:
    n_seq = (
        await session.execute(
            select(func.count(Sequence.id)).where(Sequence.campaign_id == campaign.id)
        )
    ).scalar() or 0
    if getattr(cl, "enrollment_status", None) == "active":
        cl.enrollment_status = "contacted"
    if n_seq > 0 and sequence.position >= n_seq - 1:
        cl.enrollment_status = "completed"

# Updated each time run_send_job finishes (for /api/status)
last_send_job_run: datetime | None = None
last_send_job_sent_count: int = 0




def _in_sending_window(now_utc: datetime, campaign: Campaign) -> bool:
    """Check if *now_utc* falls within the campaign's sending days and hours.

    The campaign's ``sending_hours_start`` / ``sending_hours_end`` are expressed
    in its configured timezone (e.g. Africa/Cairo).  We convert ``now_utc`` to
    that timezone before comparing so the gate-check is always correct regardless
    of which UTC offset the server runs at.
    """
    tz_name = getattr(campaign, "timezone", None)
    if ZoneInfo and tz_name:
        try:
            tz = ZoneInfo(tz_name)
            # now_utc is a naive datetime from time_provider.now() which
            # returns server-local time; in Docker that equals UTC.
            now_local = now_utc.replace(tzinfo=ZoneInfo("UTC")).astimezone(tz).replace(tzinfo=None)
        except Exception:
            now_local = now_utc
    else:
        now_local = now_utc

    if campaign.sending_days is None or now_local.weekday() not in campaign.sending_days:
        return False
    start = _parse_time(campaign.sending_hours_start or "09:00")
    end = _parse_time(campaign.sending_hours_end or "17:00")
    return start <= now_local.time() <= end


async def run_send_job():
    """Run once: send today's due emails. Slots are per inbox (QueueSlot.inbox_id)."""
    global last_send_job_run, last_send_job_sent_count
    # Use local time so we match queue_logic (slots are stored in local time) and sending window (09:00–17:00 is local)
    now = time_provider.now()
    log.info("Send job running at %s (local)", now.isoformat())

    async with AsyncSessionLocal() as session:
        today = now.date()
        day_start = now.replace(hour=0, minute=0, second=0, microsecond=0)
        day_end = day_start + timedelta(days=1)

        result = await session.execute(select(Inbox).where(Inbox.paused == False))  # noqa: E712
        inboxes = result.scalars().all()

        total_sent = 0
        # Pre-fetch Google OAuth credentials once for all Gmail inboxes
        g_client_id, g_client_secret = await get_google_oauth_credentials(session)
        # Pre-fetch Office 365 OAuth credentials once for all O365 inboxes
        o365_client_id, o365_client_secret, o365_tenant_id = await get_office365_oauth_credentials(session)

        # Fallback tracking base URL (used when an inbox has no custom domain)
        from app.settings_manager import settings as _settings
        from app.app_settings import get_inbox_tracking_base
        _fallback_tracking_base = _settings.base_url.rstrip("/")

        for inbox in inboxes:
            if _inbox_auth_cooldown_active(inbox.id, now):
                log.warning(
                    "Send job: inbox %s in auth-failure cooldown – skipping", inbox.email
                )
                continue
            # compute how many emails already sent today so we enforce a hard
            # daily cap rather than only relying on ``sent_this_inbox`` below.
            # Use the warmup-aware effective limit so ramp-up is respected.
            max_per_day = compute_effective_daily_limit(inbox)
            sent_count_result = await session.execute(
                select(func.count(EmailLog.id))
                .where(
                    EmailLog.inbox_id == inbox.id,
                    EmailLog.sent_at >= day_start,
                    EmailLog.sent_at < day_end,
                )
            )
            already_sent = sent_count_result.scalar() or 0
            quota_remaining = max_per_day - already_sent

            result = await session.execute(
                select(QueueSlot, CampaignLead, Campaign, Lead, Sequence)
                .join(CampaignLead, QueueSlot.campaign_lead_id == CampaignLead.id)
                .join(Campaign, CampaignLead.campaign_id == Campaign.id)
                .join(Lead, CampaignLead.lead_id == Lead.id)
                .join(
                    Sequence,
                    (Sequence.campaign_id == Campaign.id)
                    & (Sequence.position == QueueSlot.sequence_index),
                )
                .options(selectinload(Sequence.variants))
                .where(
                    QueueSlot.inbox_id == inbox.id,
                    QueueSlot.scheduled_date >= day_start,
                    QueueSlot.scheduled_date < day_end,
                    QueueSlot.scheduled_date <= now,
                )
                .order_by(QueueSlot.scheduled_date, QueueSlot.position_in_day)
            )
            rows = result.all()

            if quota_remaining <= 0:
                if not rows:
                    # An inbox that already exhausted its quota but has no due
                    # work should not emit repeated daily_limit safeguards.
                    continue
                # we would break the daily limit even before sending a single
                # message; enqueue a scoped recalculation to redistribute
                # (never an inline full rebuild), then report.
                log.warning("Daily limit hit for inbox %s; queueing scoped recalculation", inbox.email)
                try:
                    _campaign_ids = sorted({c.id for _s, _cl, c, _l, _seq in rows})
                    await _enqueue_scoped_recalculation(_campaign_ids)
                except Exception as e:
                    log.error("Queueing scoped recalc after daily_limit failed: %s", e)
                await fire_webhook_event(
                    session, "daily_limit",
                    {"inbox_id": inbox.id, "inbox_email": inbox.email, "date": str(today),
                     "recalculated": True, "resolved": False, "recalc_queued": True},
                )
                continue

            if not rows:
                continue

            # ── Fetch provider-specific credentials ──────────────────────
            gmail_token = ""
            ga = None
            o365_account = None
            smtp_account = None
            simulate_send = False

            if inbox.provider == "office365":
                o365_res = await session.execute(
                    select(Office365Account).where(Office365Account.inbox_id == inbox.id)
                )
                o365_account = o365_res.scalar_one_or_none()
                if o365_account is None:
                    log.warning("Office 365 inbox %s (%s) has no Office365Account — skipping", inbox.id, inbox.email)
                    continue
            elif inbox.provider == "smtp":
                from app.models import SmtpAccount as _SmtpAccount
                smtp_res = await session.execute(
                    select(_SmtpAccount).where(_SmtpAccount.inbox_id == inbox.id)
                )
                smtp_account = smtp_res.scalar_one_or_none()
                if smtp_account is None:
                    if settings.test_mode:
                        log.info(
                            "Test mode: SMTP inbox %s (%s) has no SmtpAccount -- simulating send",
                            inbox.id,
                            inbox.email,
                        )
                        simulate_send = True
                    else:
                        log.warning("SMTP inbox %s (%s) has no SmtpAccount — skipping", inbox.id, inbox.email)
                        continue
            else:
                # Default: Gmail
                ga_result = await session.execute(
                    select(GmailAccount).where(GmailAccount.inbox_id == inbox.id)
                )
                ga = ga_result.scalar_one_or_none()
                if ga:
                    gmail_token = ga.access_token
                else:
                    if settings.test_mode:
                        log.info(
                            "Test mode: Gmail inbox %s (%s) has no GmailAccount -- simulating send",
                            inbox.id,
                            inbox.email,
                        )
                        simulate_send = True
                    else:
                        log.warning("Gmail inbox %s (%s) has no GmailAccount — skipping", inbox.id, inbox.email)
                        continue

            sent_this_inbox = 0
            # Use the warmup-aware effective limit as the per-inbox rate cap.
            max_per_day = compute_effective_daily_limit(inbox)

            # compute last sent timestamp so we can enforce the wait-minutes
            last_sent_time = None

            # Per-inbox tracking base URL — custom domain takes priority
            inbox_tracking_base = get_inbox_tracking_base(inbox, _fallback_tracking_base)
            last_sent_res = await session.execute(
                select(EmailLog.sent_at)
                .where(EmailLog.inbox_id == inbox.id)
                .order_by(EmailLog.sent_at.desc())
                .limit(1)
            )
            last_sent_time = last_sent_res.scalar_one_or_none()

            for slot, cl, campaign, lead, sequence in rows:
                # HARD LIMIT: daily quota
                if sent_this_inbox >= quota_remaining:
                    await fire_webhook_event(
                        session,
                        "daily_limit",
                        {"inbox_id": inbox.id, "inbox_email": inbox.email, "date": str(today)},
                    )
                    break

                # HARD LIMIT: rate/minutes between messages
                if last_sent_time is not None:
                    delta = now - last_sent_time
                    required = timedelta(minutes=inbox.wait_minutes_between)
                    # allow up to 20 second of slack before firing rate_limit
                    if delta + timedelta(seconds=20) < required:
                        # Enqueue a scoped recalculation to spread slots out
                        # (never an inline full rebuild); do not await it.
                        try:
                            await _enqueue_scoped_recalculation([campaign.id])
                        except Exception as e:
                            log.error("Queueing scoped recalc after rate_limit failed: %s", e)
                        await fire_webhook_event(
                            session, "rate_limit",
                            {"inbox_id": inbox.id, "inbox_email": inbox.email,
                             "last_sent": last_sent_time.isoformat(),
                             "now": now.isoformat(),
                             "wait_minutes": inbox.wait_minutes_between,
                             "recalculated": True, "resolved": False, "recalc_queued": True},
                        )
                        break
                if getattr(campaign, 'paused', False):
                    continue  # Skip paused campaigns
                if not _in_sending_window(now, campaign):
                    break

                if not campaign_lead_may_receive_sends(cl, lead):
                    await session.delete(slot)
                    continue
                if campaign.stop_on_reply:
                    reply_check = await session.execute(
                        select(LeadReply).where(
                            LeadReply.lead_id == lead.id,
                            LeadReply.campaign_id == campaign.id,
                        )
                    )
                    if reply_check.scalar_one_or_none():
                        await session.delete(slot)
                        continue

                # Pre-send decision hook (off unless configured)
                if not await _pre_send_hook_gate(session, slot, cl, lead, campaign):
                    continue

                reply_to_msg_id = None
                prev_thread_id = None
                references_chain = None
                reply_graph_message_id = None  # O365 Graph internal message ID for reply API
                prev_email_body_plain: str = ""
                prev_email_body_html: str = ""
                prev_sent_at = None
                render_ctx = RenderContext()  # stable {{random: ...}} picks per email

                # ── A/B variant selection ─────────────────────────────────────
                chosen_variant_id = None
                seq_subject      = sequence.subject
                seq_body         = sequence.body
                seq_is_html      = sequence.is_html
                seq_preview_text = getattr(sequence, 'preview_text', None)

                if getattr(sequence, "sequence_type", "standard") != "personalized":
                    enabled_variants = [
                        v for v in getattr(sequence, 'variants', []) if v.enabled
                    ]
                    if enabled_variants:
                        # Use the pre-assigned variant if one exists on the slot
                        chosen = None
                        if slot.variant_id is not None:
                            chosen = next(
                                (v for v in enabled_variants if v.id == slot.variant_id),
                                None,
                            )
                        # Fallback: random selection (legacy slots without pre-assignment)
                        if chosen is None:
                            # options: None = default content, or any enabled variant
                            options = [None] + enabled_variants
                            chosen = random.choice(options)
                        if chosen is not None:
                            chosen_variant_id = chosen.id
                            if chosen.subject is not None:
                                seq_subject = chosen.subject
                            if chosen.body:
                                seq_body = chosen.body
                            if chosen.is_html is not None:
                                seq_is_html = chosen.is_html
                            if chosen.preview_text is not None:
                                seq_preview_text = chosen.preview_text
                            log.info(
                                "A/B: slot=%s seq=%s chose variant_id=%s label=%r",
                                slot.id, sequence.id, chosen_variant_id, chosen.label,
                            )

                # ── Personalized sequence override ────────────────────────────
                if getattr(sequence, "sequence_type", "standard") == "personalized":
                    ov_res = await session.execute(
                        select(CustomEmailOverride).where(
                            CustomEmailOverride.campaign_lead_id == cl.id,
                            CustomEmailOverride.sequence_id == sequence.id,
                        )
                    )
                    override = ov_res.scalar_one_or_none()
                    if override:
                        if override.subject is not None:
                            seq_subject = override.subject
                        elif sequence.fallback_subject:
                            seq_subject = sequence.fallback_subject
                        if override.body is not None:
                            seq_body = override.body
                        elif sequence.fallback_body:
                            seq_body = sequence.fallback_body
                        if override.is_html is not None:
                            seq_is_html = override.is_html
                        log.info(
                            "Personalized override: slot=%s seq=%s lead=%s using custom content",
                            slot.id, sequence.id, lead.id,
                        )
                    elif sequence.fallback_subject or sequence.fallback_body:
                        # No override row — use fallback content as safety net
                        if sequence.fallback_subject:
                            seq_subject = sequence.fallback_subject
                        if sequence.fallback_body:
                            seq_body = sequence.fallback_body
                        log.info(
                            "Personalized fallback (no override): slot=%s seq=%s lead=%s",
                            slot.id, sequence.id, lead.id,
                        )

                if (seq_subject or "").strip() == "":
                    # Fetch ALL prior emails in this lead+campaign thread for proper References chain
                    all_logs_result = await session.execute(
                        select(EmailLog).where(
                            EmailLog.lead_id == lead.id,
                            EmailLog.campaign_id == campaign.id,
                            EmailLog.message_id.isnot(None),
                            EmailLog.message_id != "",
                        ).order_by(EmailLog.sent_at.asc())
                    )
                    all_logs = all_logs_result.scalars().all()

                    if all_logs:
                        # In-Reply-To = most recent message (direct parent)
                        reply_to_msg_id = all_logs[-1].message_id
                        # References = ALL message IDs in order (space-separated)
                        references_chain = " ".join(
                            (mid if mid.startswith("<") else f"<{mid}>")
                            for log_entry in all_logs
                            if (mid := log_entry.message_id)
                        )
                        # Gmail threadId from most recent
                        prev_thread_id = all_logs[-1].thread_id
                        # Guard: reject a thread_id that belongs to a *different* campaign
                        # for this lead.  Gmail may subject-match the very first email of
                        # this campaign into an existing thread from a previous campaign with
                        # the same subject — we must not continue that foreign thread.
                        if prev_thread_id:
                            _cross_camp_row = await session.execute(
                                select(EmailLog.id).where(
                                    EmailLog.lead_id == lead.id,
                                    EmailLog.thread_id == prev_thread_id,
                                    EmailLog.campaign_id != campaign.id,
                                ).limit(1)
                            )
                            if _cross_camp_row.scalar_one_or_none():
                                log.warning(
                                    "Thread %s for lead_id=%s is shared with another "
                                    "campaign – clearing thread_id to prevent "
                                    "cross-campaign contamination",
                                    prev_thread_id, lead.id,
                                )
                                prev_thread_id = None
                        # Subject: Re: <original subject> from the FIRST email that had a real subject
                        first_with_subject = next(
                            (e for e in all_logs if e.subject and e.subject.strip() and e.subject != "(no subject)"),
                            None,
                        )
                        if first_with_subject:
                            orig_subj = first_with_subject.subject
                            if orig_subj.lower().startswith("re: "):
                                subject = orig_subj
                            else:
                                subject = f"Re: {orig_subj}"
                        else:
                            subject = "(no subject)"

                        # Fetch the previous email's body for quoting from the
                        # sequence/variant definition.  This is always available
                        # (no dependency on Gmail/O365 unibox sync) and is
                        # campaign-scoped by construction, so quoting can never
                        # accidentally include content from a different campaign's thread.
                        prev_sent_at = all_logs[-1].sent_at
                        _prev_log = all_logs[-1]
                        _prev_seq_row = await session.execute(
                            select(Sequence).where(
                                Sequence.campaign_id == campaign.id,
                                Sequence.position == _prev_log.sequence_index,
                            )
                        )
                        _prev_seq = _prev_seq_row.scalar_one_or_none()
                        if _prev_seq:
                            _prev_body_raw = _prev_seq.body or ""
                            _prev_is_html_raw = _prev_seq.is_html
                            # Override with the variant content if a variant was chosen
                            # for the previous send (same logic used at send time).
                            if _prev_log.variant_id:
                                _prev_var_row = await session.execute(
                                    select(SequenceVariant).where(
                                        SequenceVariant.id == _prev_log.variant_id
                                    )
                                )
                                _prev_var = _prev_var_row.scalar_one_or_none()
                                if _prev_var and _prev_var.body:
                                    _prev_body_raw = _prev_var.body
                                    if _prev_var.is_html is not None:
                                        _prev_is_html_raw = _prev_var.is_html
                            if getattr(_prev_log, "body", None):
                                _rendered_prev = _prev_log.body
                            else:
                                _rendered_prev = render_body(_prev_body_raw, get_lead_data(lead), context=render_ctx)
                            if _prev_is_html_raw:
                                prev_email_body_html = _rendered_prev
                            else:
                                prev_email_body_plain = _rendered_prev

                        # For O365 inboxes, look up the Graph internal message ID of
                        # the message we are replying to so we can use the Graph
                        # Reply API and preserve the correct conversationIndex.
                        # Primary: match by internet_message_id (RFC 2822 Message-ID)
                        # so the lookup is campaign-scoped regardless of which
                        # conversation_id Gmail may have assigned.
                        if inbox.provider == "office365" and reply_to_msg_id:
                            _needle_msgid = (
                                reply_to_msg_id
                                if reply_to_msg_id.startswith("<")
                                else f"<{reply_to_msg_id}>"
                            )
                            o365_real_row = await session.execute(
                                select(Office365Message)
                                .where(
                                    Office365Message.inbox_id == inbox.id,
                                    Office365Message.internet_message_id == _needle_msgid,
                                    ~Office365Message.message_id.startswith("local-"),
                                )
                                .limit(1)
                            )
                            o365_real_msg = o365_real_row.scalar_one_or_none()
                            # Fallback: latest real Graph message in the conversation.
                            if not o365_real_msg and prev_thread_id:
                                o365_real_row = await session.execute(
                                    select(Office365Message)
                                    .where(
                                        Office365Message.inbox_id == inbox.id,
                                        Office365Message.conversation_id == prev_thread_id,
                                        ~Office365Message.message_id.startswith("local-"),
                                    )
                                    .order_by(Office365Message.received_at.desc())
                                    .limit(1)
                                )
                                o365_real_msg = o365_real_row.scalar_one_or_none()
                            if o365_real_msg:
                                reply_graph_message_id = o365_real_msg.message_id
                    else:
                        subject = "(no subject)"
                else:
                    subject = seq_subject.strip()

                # Apply lead-data variable substitution to the subject line
                # (same {{firstName}} / {{company}} etc. tokens as the body).
                subject = render_body(subject, get_lead_data(lead), context=render_ctx)

                # ── Determine HTML mode ──────────────────────────────────────
                # Override chain (highest → lowest priority):
                #   1. Settings-level text-only (send_all_as_text / send_first_as_text)
                #   2. Tracking requires HTML (tracking overrides text → html)
                #   3. Sequence-level is_html checkbox
                #   4. Legacy auto-detect from body content
                format_override = None  # tracks if/why format was overridden

                if getattr(campaign, 'send_all_as_text', False):
                    is_html = False
                    # Check if tracking would have wanted HTML
                    wants_tracking = (
                        getattr(campaign, 'track_opens', False)
                        or getattr(campaign, 'track_clicks', False)
                    )
                    if wants_tracking:
                        format_override = "text_forced_tracking_disabled"
                elif getattr(campaign, 'send_first_as_text', False) and slot.sequence_index == 0:
                    is_html = False
                    wants_tracking = (
                        getattr(campaign, 'track_opens', False)
                        or getattr(campaign, 'track_clicks', False)
                    )
                    if wants_tracking:
                        format_override = "first_text_tracking_disabled"
                else:
                    # Determine base format from sequence or auto-detect
                    if seq_is_html is not None:
                        is_html = bool(seq_is_html)
                    else:
                        is_html = bool(re.search(r'<[a-zA-Z][^>]*>', seq_body or ""))

                    # Tracking override: if tracking is on and sequence is plain text,
                    # upgrade to HTML so the pixel/links can be injected
                    if not is_html and (
                        getattr(campaign, 'track_opens', False)
                        or getattr(campaign, 'track_clicks', False)
                    ):
                        is_html = True
                        format_override = "tracking_upgraded_to_html"

                # ── Unsubscribe token (fetch or create) ──────────────────────
                unsub_token_res = await session.execute(
                    select(LeadUnsubscribeToken).where(
                        LeadUnsubscribeToken.lead_id == lead.id,
                        LeadUnsubscribeToken.campaign_id == campaign.id,
                    )
                )
                unsub_row = unsub_token_res.scalar_one_or_none()
                if unsub_row is None:
                    unsub_row = LeadUnsubscribeToken(
                        lead_id=lead.id,
                        campaign_id=campaign.id,
                        token=secrets.token_urlsafe(32),
                    )
                    session.add(unsub_row)
                    await session.flush()  # get the token persisted

                unsub_url = f"{inbox_tracking_base}/u/{unsub_row.token}"

                # Build lead data dict with built-in unsubscribe_link variable
                lead_data = get_lead_data(lead)
                lead_data["unsubscribe_link"] = unsub_url

                body = render_body(seq_body, lead_data, context=render_ctx)
                if is_html:
                    # Inline the editor's block spacing so every mail client
                    # renders the message exactly as previewed.
                    body = normalize_email_html(body)
                logged_body = body  # exact rendered body persisted on EmailLog
                # Inject hidden preheader so email clients show the custom preview text.
                if is_html and seq_preview_text:
                    rendered_preview = render_body(seq_preview_text, lead_data, context=render_ctx)
                    preheader = (
                        '<div style="display:none !important; visibility:hidden; '
                        'font-size:1px; overflow:hidden; max-height:0; mso-hide:all;">'
                        f'{rendered_preview}</div>'
                    )
                    body = preheader + body
                from_addr = inbox.email
                # Render lead variables in the sender name too (e.g. "Jane at Acme")
                from_name = render_body(inbox.display_name or "", lead_data, context=render_ctx)

                # ── phase 1: pre-create EmailLog to get an ID for tracking ──
                email_log_entry = EmailLog(
                    lead_id=lead.id,
                    campaign_id=campaign.id,
                    inbox_id=inbox.id,
                    sequence_index=slot.sequence_index,
                    variant_id=chosen_variant_id,
                    subject=subject,
                    body=logged_body,
                    format_override=format_override,
                    message_id="",      # filled in after successful send
                    thread_id=prev_thread_id,
                )
                session.add(email_log_entry)
                await session.flush()  # acquire email_log_entry.id

                # ── phase 2: inject open/click tracking into HTML bodies ────
                send_body = body
                link_pairs: list = []
                do_track = is_html and (
                    getattr(campaign, 'track_opens', False)
                    or getattr(campaign, 'track_clicks', False)
                )
                if do_track:
                    from app.tracking import inject_tracking_html
                    from app.models import TrackedLink as _TrackedLink
                    send_body, link_pairs = inject_tracking_html(
                        body,
                        email_log_entry.id,
                        inbox_tracking_base,
                        track_opens=getattr(campaign, 'track_opens', False),
                        track_clicks=getattr(campaign, 'track_clicks', False),
                        open_token=email_log_entry.open_token,
                    )
                    for _token, _url in link_pairs:
                        session.add(
                            _TrackedLink(
                                email_log_id=email_log_entry.id,
                                token=_token,
                                original_url=_url,
                            )
                        )

                if getattr(inbox, "beacon_connected", False):
                    from app.beacon_client import register_beacon_mappings

                    iid = inbox.id
                    b_items: list[dict] = [
                        {"kind": "unsubscribe", "token": unsub_row.token, "inbox_id": iid}
                    ]
                    if do_track:
                        b_items.insert(0, {"kind": "open", "token": email_log_entry.open_token, "inbox_id": iid})
                        for _token, _url in link_pairs:
                            b_items.append(
                                {"kind": "click", "token": _token, "original_url": _url, "inbox_id": iid}
                            )
                    try:
                        await register_beacon_mappings(inbox, b_items)
                    except Exception:
                        log.exception(
                            "Beacon register failed for email_log_id=%s; aborting send",
                            email_log_entry.id,
                        )
                        await session.delete(email_log_entry)
                        continue

                # ── Append quoted previous email (follow-up sequences only) ──
                if prev_sent_at and (prev_email_body_html or prev_email_body_plain):
                    _from_name = render_body(inbox.display_name or inbox.email, lead_data, context=render_ctx)
                    _from_email = inbox.email
                    if is_html:
                        _prev_html = prev_email_body_html or _plain_to_quoted_html(prev_email_body_plain)
                        send_body = send_body + build_quote_html(
                            _prev_html, _from_name, _from_email, prev_sent_at
                        )
                    else:
                        _prev_plain = prev_email_body_plain or _strip_html_tags(prev_email_body_html)
                        if _prev_plain:
                            send_body = send_body + build_quote_plain(
                                _prev_plain, _from_name, _from_email, prev_sent_at
                            )

                # Unsubscribe header
                list_unsub_url = unsub_url if getattr(campaign, 'add_unsubscribe_header', True) else None
                list_unsub_one_click = bool(getattr(campaign, "add_one_click_unsubscribe", True))

                # ── phase 3: send ────────────────────────────────────────────
                # Commit before the network call.  The pre-created EmailLog row
                # and tracking tokens must exist, but keeping the transaction
                # open across a blocking SMTP/HTTP send leaves connections
                # "idle in transaction" and exhausts the pool when many sends
                # run concurrently.
                await session.commit()
                if simulate_send:
                    fake_thread_id = prev_thread_id or f"test-thread-{email_log_entry.id}"
                    result = SendResult(
                        message_id=make_msgid(domain="test.local"),
                        thread_id=fake_thread_id,
                        gmail_message_id=f"test-gmail-{email_log_entry.id}",
                    )
                else:
                    # ``send_email`` is synchronous (smtplib / urllib / Gmail
                    # client) — run it in a worker thread so a slow or hanging
                    # relay cannot stall the event loop (and every HTTP request
                    # served by it).
                    try:
                        result = await asyncio.to_thread(
                            send_email,
                            to_email=lead.email,
                            subject=subject,
                            body=send_body,
                            from_email=from_addr,
                            from_name=from_name,
                            reply_to_msg_id=reply_to_msg_id,
                            references=references_chain,
                            is_html=is_html,
                            provider=inbox.provider or "gmail",
                            gmail_access_token=gmail_token,
                            gmail_account=ga,
                            thread_id=prev_thread_id,
                            list_unsubscribe_url=list_unsub_url,
                            list_unsubscribe_one_click=list_unsub_one_click,
                            google_client_id=g_client_id,
                            google_client_secret=g_client_secret,
                            office365_account=o365_account,
                            office365_client_id=o365_client_id,
                            office365_client_secret=o365_client_secret,
                            office365_tenant_id=o365_tenant_id,
                            conversation_id=prev_thread_id if inbox.provider == "office365" else None,
                            reply_graph_message_id=reply_graph_message_id if inbox.provider == "office365" else None,
                            smtp_account=smtp_account,
                        )
                    except Exception:
                        # ``send_email`` handles the expected failures itself,
                        # so reaching here means an unexpected error.  The
                        # pre-created EmailLog row was already committed above;
                        # leaving it behind would count against the inbox's
                        # daily quota, inflate campaign ``emails_sent`` and make
                        # queue recalculation think this step had been sent.
                        # Remove it, then let the caller's handler log the error
                        # (the slot stays queued for a retry).
                        log.exception(
                            "Send job: send_email raised for lead_id=%s inbox=%s; "
                            "rolling back pre-created email log",
                            lead.id, inbox.email,
                        )
                        await session.delete(email_log_entry)
                        await session.commit()
                        raise

                # ── Handle permanent failure (bounce / auth) ─────────────────
                if isinstance(result, SendFailure):
                    log.warning(
                        "Permanent send failure for lead_id=%s inbox=%s: [%s] %s",
                        lead.id, inbox.email, result.error_type, result.message,
                    )
                    # Delete the pre-created log entry
                    await session.delete(email_log_entry)

                    # Mark lead as bounced and delete remaining queue slots
                    if result.error_type in ("bounce", "invalid_recipient"):
                        prev_enr = getattr(cl, "enrollment_status", None) or "active"
                        cl.enrollment_status = "bounced"
                        # Delete ALL remaining queue slots for this lead+campaign
                        from sqlalchemy import delete as sql_delete
                        await session.execute(
                            sql_delete(QueueSlot).where(
                                QueueSlot.campaign_lead_id == cl.id,
                            )
                        )
                        await fire_webhook_event(session, "email.bounced", {
                            "lead_id": lead.id,
                            "lead_email": lead.email,
                            "campaign_id": campaign.id,
                            "inbox_id": inbox.id,
                            "error_type": result.error_type,
                            "error_message": result.message,
                            "timestamp": time_provider.utcnow().isoformat() + "Z",
                        })
                        await fire_webhook_event(session, "lead.status_changed", {
                            "lead_id": lead.id,
                            "lead_email": lead.email,
                            "campaign_id": campaign.id,
                            "old_enrollment_status": prev_enr,
                            "new_enrollment_status": "bounced",
                            "reason": result.message,
                            "timestamp": time_provider.utcnow().isoformat() + "Z",
                        })
                    elif result.error_type in ("auth_failed", "permission_denied"):
                        _mark_inbox_auth_failure(inbox.id, now)
                        if not inbox.paused:
                            log.warning(
                                "Send job: pausing inbox %s after %s — sending stops until "
                                "credentials are fixed and the inbox is resumed",
                                inbox.email, result.error_type,
                            )
                            inbox.paused = True
                        await fire_webhook_event(
                            session, "token_expired", _auth_failure_event_data(inbox, result)
                        )
                        # Stop processing this inbox — auth is broken
                        break
                    elif result.error_type == "request_rejected":
                        await _postpone_rejected_send(
                            session, slot, campaign, inbox, result.message
                        )
                    continue

                if not result:
                    # Transient failure — roll back the pre-created log; slot stays for retry
                    await session.delete(email_log_entry)
                    await _alert_repeated_send_failure(
                        session, inbox, getattr(smtp_account, "last_send_error", "") or ""
                    )
                    continue

                # ── success: update log and consume the slot ─────────────────
                email_log_entry.message_id = result.message_id
                email_log_entry.thread_id = result.thread_id or prev_thread_id
                await session.delete(slot)
                await _update_enrollment_after_send(session, cl, campaign, sequence)
                sent_this_inbox += 1
                total_sent += 1
                quota_remaining -= 1
                # update last_sent_time for rate-limit comparisons
                last_sent_time = now

                # For Gmail: save the sent message to the local mirror so the body
                # is available for quoting in future follow-up emails.
                if inbox.provider not in ("office365", "smtp") and email_log_entry.thread_id:
                    try:
                        from app.unibox import upsert_sent_message as _upsert_sent_gmail
                        await _upsert_sent_gmail(
                            session,
                            inbox_id=inbox.id,
                            thread_id=email_log_entry.thread_id,
                            gmail_message_id=result.gmail_message_id,
                            rfc_message_id=result.message_id,
                            subject=subject,
                            to_email=lead.email,
                            from_email=inbox.email,
                            body=send_body,
                            is_html=is_html,
                        )
                    except Exception:
                        log.exception(
                            "Failed to upsert sent Gmail message to unibox "
                            "inbox_id=%s lead=%s",
                            inbox.id, lead.email,
                        )

                # For Office 365: immediately save the sent message to the local
                # mirror so it appears in the unibox thread before the next sync.
                if inbox.provider == "office365" and email_log_entry.thread_id:
                    try:
                        from app.unibox import upsert_sent_o365_message
                        await upsert_sent_o365_message(
                            session,
                            inbox_id=inbox.id,
                            conversation_id=email_log_entry.thread_id,
                            internet_message_id=result.message_id,
                            subject=subject,
                            to_email=lead.email,
                            from_email=inbox.email,
                            body=send_body,
                            is_html=is_html,
                        )
                    except Exception:
                        log.exception(
                            "Failed to upsert sent O365 message to unibox "
                            "inbox_id=%s lead=%s",
                            inbox.id, lead.email,
                        )

                # For SMTP: immediately save the sent message to the local
                # mirror so it appears in the unibox thread before the next sync.
                if inbox.provider == "smtp" and email_log_entry.thread_id:
                    try:
                        from app.unibox import upsert_sent_smtp_message
                        await upsert_sent_smtp_message(
                            session,
                            inbox_id=inbox.id,
                            thread_key=email_log_entry.thread_id,
                            internet_message_id=result.message_id,
                            subject=subject,
                            to_email=lead.email,
                            from_email=inbox.email,
                            body=send_body,
                            is_html=is_html,
                        )
                    except Exception:
                        log.exception(
                            "Failed to upsert sent SMTP message to unibox "
                            "inbox_id=%s lead=%s",
                            inbox.id, lead.email,
                        )

                # Fire email.sent webhook
                await fire_webhook_event(session, "email.sent", {
                    "email_log_id": email_log_entry.id,
                    "lead_id": lead.id,
                    "lead_email": lead.email,
                    "campaign_id": campaign.id,
                    "inbox_id": inbox.id,
                    "inbox_email": inbox.email,
                    "subject": subject,
                    "sequence_index": slot.sequence_index,
                    "message_id": result.message_id,
                    "thread_id": result.thread_id,
                    "timestamp": time_provider.utcnow().isoformat() + "Z",
                })

                # ── Test mode: simulate random engagement events ─────────
                if settings.test_mode:
                    from app.models import EmailOpen, EmailClick, TrackedLink as _TL
                    fake_ip = f"10.0.{random.randint(0,255)}.{random.randint(1,254)}"

                    # ~40% chance of open
                    if random.random() < 0.4:
                        email_log_entry.opened = True
                        session.add(EmailOpen(
                            email_log_id=email_log_entry.id,
                            ip_address=fake_ip,
                        ))
                        await fire_webhook_event(session, "email.opened", {
                            "email_log_id": email_log_entry.id,
                            "lead_id": lead.id,
                            "campaign_id": campaign.id,
                            "ip_address": fake_ip,
                            "timestamp": time_provider.utcnow().isoformat() + "Z",
                        })
                        log.info("TEST MODE: simulated open for email_log_id=%s", email_log_entry.id)

                    # ~20% chance of click (only if opened)
                    if email_log_entry.opened and random.random() < 0.5:
                        email_log_entry.clicked = True
                        session.add(EmailClick(
                            email_log_id=email_log_entry.id,
                            ip_address=fake_ip,
                            clicked_at=time_provider.utcnow(),
                        ))
                        await fire_webhook_event(session, "email.clicked", {
                            "email_log_id": email_log_entry.id,
                            "lead_id": lead.id,
                            "campaign_id": campaign.id,
                            "original_url": "https://example.com/test-link",
                            "ip_address": fake_ip,
                            "timestamp": time_provider.utcnow().isoformat() + "Z",
                        })
                        log.info("TEST MODE: simulated click for email_log_id=%s", email_log_entry.id)

                    # ~15% chance of reply
                    if random.random() < 0.15:
                        fake_reply = LeadReply(
                            lead_id=lead.id, campaign_id=campaign.id,
                            replied_at=time_provider.utcnow(),
                        )
                        session.add(fake_reply)
                        await session.flush()
                        await fire_webhook_event(session, "lead.replied", {
                            "lead_id": lead.id,
                            "lead_email": lead.email,
                            "lead_name": lead.name or "",
                            "thread_id": email_log_entry.thread_id,
                            "inbox_id": inbox.id,
                            "inbox_email": inbox.email,
                            "reply_id": fake_reply.id,
                            "timestamp": time_provider.utcnow().isoformat() + "Z",
                        })
                        log.info("TEST MODE: simulated reply for email_log_id=%s lead_id=%s", email_log_entry.id, lead.id)

        await session.commit()

    last_send_job_run = time_provider.now()
    last_send_job_sent_count = total_sent
    log.info("Send job finished: %d email(s) sent (next run in %d min)", total_sent, settings.queue_check_interval_minutes)


# ---------------------------------------------------------------------------
# Per-slot job: fired by APScheduler at the slot's exact scheduled_date
# ---------------------------------------------------------------------------

# Queue rule #5 (docs/QUEUE_RULES.md — no capacity abuse): concurrent dispatch
# must never exceed a inbox's effective daily limit or min-gap.  Cap concurrent
# sends and serialize per inbox; quota + rate checks re-run under the lock
# (check-then-act across parallel slots is not enough).
SEND_DISPATCH_CONCURRENCY = max(1, int(os.environ.get("QUICKLY_MAX_CONCURRENT_SENDS", "8")))


def _send_dispatch_semaphore() -> asyncio.Semaphore:
    """Per-loop semaphore: a module-level one binds to whichever loop first used it."""
    loop = asyncio.get_running_loop()
    semaphore = getattr(loop, "_quickly_send_dispatch_semaphore", None)
    if semaphore is None:
        semaphore = asyncio.Semaphore(SEND_DISPATCH_CONCURRENCY)
        loop._quickly_send_dispatch_semaphore = semaphore
    return semaphore


def _inbox_send_lock(inbox_id: int) -> asyncio.Lock:
    loop = asyncio.get_running_loop()
    locks = getattr(loop, "_quickly_inbox_send_locks", None)
    if locks is None:
        locks = {}
        loop._quickly_inbox_send_locks = locks
    lock = locks.get(inbox_id)
    if lock is None:
        lock = asyncio.Lock()
        locks[inbox_id] = lock
    return lock


async def _acquire_send_advisory_lock(session: AsyncSession, inbox_id: int) -> None:
    """Cross-process per-inbox serialization (Postgres advisory xact lock)."""
    try:
        bind = session.bind
    except Exception:
        bind = None
    if bind is not None and bind.dialect.name == "postgresql":
        from sqlalchemy import text as _sa_text

        await session.execute(
            _sa_text("SELECT pg_advisory_xact_lock(hashtext(:key))"),
            {"key": f"quickly:send_inbox:{inbox_id}"},
        )


async def _peek_slot_inbox_id(slot_id: int):
    async with AsyncSessionLocal() as session:
        row = await session.execute(select(QueueSlot.inbox_id).where(QueueSlot.id == slot_id))
        return row.scalar_one_or_none()


async def send_slot_job(slot_id: int) -> None:
    """Send a single queue slot identified by *slot_id*.

    Called by APScheduler as a DateTrigger job at the slot's ``scheduled_date``.
    All business-rule checks (quota, rate limit, sending window, etc.) are
    applied here; a slot that cannot be sent at fire time is simply skipped –
    the slot row remains in the database so the next recalculation can
    reschedule it.

    Queue rule #5: concurrent dispatches for the same inbox are serialized
    (asyncio lock + Postgres advisory xact lock) and quota/min-gap are
    re-checked while holding it; total concurrency is capped.
    """
    inbox_id = await _peek_slot_inbox_id(slot_id)
    if inbox_id is None:
        log.info("send_slot_job: slot %d not found – already sent or cancelled", slot_id)
        return
    async with _inbox_send_lock(inbox_id):
        await _send_slot_job_unlocked(slot_id)


async def _send_slot_job_unlocked(slot_id: int) -> None:
    global last_send_job_run, last_send_job_sent_count

    now = time_provider.now()
    log.info("send_slot_job: slot_id=%d firing at %s", slot_id, now.isoformat())

    async with AsyncSessionLocal() as session:
        # ── Load slot + all related entities in one query ────────────────
        slot_res = await session.execute(
            select(QueueSlot, CampaignLead, Campaign, Lead, Sequence, Inbox)
            .join(CampaignLead, QueueSlot.campaign_lead_id == CampaignLead.id)
            .join(Campaign, CampaignLead.campaign_id == Campaign.id)
            .join(Lead, CampaignLead.lead_id == Lead.id)
            .join(
                Sequence,
                (Sequence.campaign_id == Campaign.id)
                & (Sequence.position == QueueSlot.sequence_index),
            )
            .join(Inbox, QueueSlot.inbox_id == Inbox.id)
            .options(selectinload(Sequence.variants))
            .where(QueueSlot.id == slot_id)
        )
        row = slot_res.first()
        if not row:
            log.info("send_slot_job: slot %d not found – already sent or cancelled", slot_id)
            return

        slot, cl, campaign, lead, sequence, inbox = row

        # Queue rule #5: serialize capacity checks + send per inbox.
        await _acquire_send_advisory_lock(session, inbox.id)

        # ── Pre-flight checks ────────────────────────────────────────────
        if inbox.paused:
            log.info("send_slot_job: inbox %s paused, skipping slot %d", inbox.email, slot_id)
            return
        if _inbox_auth_cooldown_active(inbox.id, now):
            log.warning(
                "send_slot_job: inbox %s in auth-failure cooldown, skipping slot %d",
                inbox.email, slot_id,
            )
            return
        if getattr(campaign, "paused", False):
            log.info("send_slot_job: campaign %d paused, skipping slot %d", campaign.id, slot_id)
            return
        if not campaign_lead_may_receive_sends(cl, lead):
            log.info(
                "send_slot_job: lead %d not sendable for campaign_lead %d, dropping slot %d",
                lead.id, cl.id, slot_id,
            )
            await session.delete(slot)
            await session.commit()
            return
        if not _in_sending_window(now, campaign):
            log.info("send_slot_job: outside sending window for campaign %d, skipping slot %d",
                     campaign.id, slot_id)
            return

        # ── Daily quota check ────────────────────────────────────────────
        # ``sent_at`` is UTC; comparing local time grants the tz offset as slack.
        utc_now = time_provider.utcnow()
        today = utc_now.date()
        day_start = utc_now.replace(hour=0, minute=0, second=0, microsecond=0)
        day_end = day_start + timedelta(days=1)
        max_per_day = compute_effective_daily_limit(inbox)
        sent_count_res = await session.execute(
            select(func.count(EmailLog.id))
            .where(
                EmailLog.inbox_id == inbox.id,
                EmailLog.sent_at >= day_start,
                EmailLog.sent_at < day_end,
            )
        )
        already_sent = sent_count_res.scalar() or 0
        if already_sent >= max_per_day:
            log.warning(
                "send_slot_job: daily limit hit for inbox %s (sent=%d cap=%d), skipping slot %d",
                inbox.email, already_sent, max_per_day, slot_id,
            )
            await fire_webhook_event(
                session, "daily_limit",
                {"inbox_id": inbox.id, "inbox_email": inbox.email, "date": str(today)},
            )
            await session.commit()
            return

        # ── Rate-limit check ─────────────────────────────────────────────
        last_sent_res = await session.execute(
            select(EmailLog.sent_at)
            .where(EmailLog.inbox_id == inbox.id)
            .order_by(EmailLog.sent_at.desc())
            .limit(1)
        )
        last_sent_time = last_sent_res.scalar_one_or_none()
        if last_sent_time is not None:
            delta = utc_now - last_sent_time
            required = timedelta(minutes=inbox.wait_minutes_between)
            if delta + timedelta(seconds=20) < required:
                log.info(
                    "send_slot_job: rate limit for inbox %s – "
                    "last sent %s ago (need %s), skipping slot %d",
                    inbox.email, delta, required, slot_id,
                )
                await fire_webhook_event(
                    session, "rate_limit",
                    {
                        "inbox_id": inbox.id, "inbox_email": inbox.email,
                        "last_sent": last_sent_time.isoformat(),
                        "now": now.isoformat(),
                        "wait_minutes": inbox.wait_minutes_between,
                    },
                )
                await session.commit()
                return

        # ── stop_on_reply check ──────────────────────────────────────────
        if campaign.stop_on_reply:
            reply_check = await session.execute(
                select(LeadReply).where(
                    LeadReply.lead_id == lead.id, LeadReply.campaign_id == campaign.id
                )
            )
            if reply_check.scalar_one_or_none():
                log.info(
                    "send_slot_job: lead %d already replied to campaign %d, dropping slot %d",
                    lead.id, campaign.id, slot_id,
                )
                await session.delete(slot)
                await session.commit()
                return

        # ── OAuth credentials ────────────────────────────────────────────
        g_client_id, g_client_secret = await get_google_oauth_credentials(session)
        o365_client_id, o365_client_secret, o365_tenant_id = await get_office365_oauth_credentials(session)

        gmail_token = ""
        ga = None
        o365_account = None
        smtp_account = None
        simulate_send = False

        from app.settings_manager import settings as _settings
        from app.app_settings import get_inbox_tracking_base
        _fallback_tracking_base = _settings.base_url.rstrip("/")
        inbox_tracking_base = get_inbox_tracking_base(inbox, _fallback_tracking_base)

        if inbox.provider == "office365":
            o365_res = await session.execute(
                select(Office365Account).where(Office365Account.inbox_id == inbox.id)
            )
            o365_account = o365_res.scalar_one_or_none()
            if o365_account is None:
                log.warning(
                    "send_slot_job: O365 inbox %s has no Office365Account – skipping slot %d",
                    inbox.email, slot_id,
                )
                return
        elif inbox.provider == "smtp":
            from app.models import SmtpAccount as _SmtpAccount2
            smtp_res = await session.execute(
                select(_SmtpAccount2).where(_SmtpAccount2.inbox_id == inbox.id)
            )
            smtp_account = smtp_res.scalar_one_or_none()
            if smtp_account is None:
                if settings.test_mode:
                    log.info(
                        "send_slot_job: test mode SMTP inbox %s has no SmtpAccount -- simulating send",
                        inbox.email,
                    )
                    simulate_send = True
                else:
                    log.warning(
                        "send_slot_job: SMTP inbox %s has no SmtpAccount – skipping slot %d",
                        inbox.email, slot_id,
                    )
                    return
        else:
            ga_result = await session.execute(
                select(GmailAccount).where(GmailAccount.inbox_id == inbox.id)
            )
            ga = ga_result.scalar_one_or_none()
            if ga:
                gmail_token = ga.access_token
            else:
                if settings.test_mode:
                    log.info(
                        "send_slot_job: test mode Gmail inbox %s has no GmailAccount -- simulating send",
                        inbox.email,
                    )
                    simulate_send = True
                else:
                    log.warning(
                        "send_slot_job: Gmail inbox %s has no GmailAccount – skipping slot %d",
                        inbox.email, slot_id,
                    )
                    return

        # ── Pre-send decision hook (off unless configured) ───────────────
        if not await _pre_send_hook_gate(session, slot, cl, lead, campaign):
            return

        # ── A/B variant selection ────────────────────────────────────────
        chosen_variant_id = None
        seq_subject      = sequence.subject
        seq_body         = sequence.body
        seq_is_html      = sequence.is_html
        seq_preview_text = getattr(sequence, "preview_text", None)

        if getattr(sequence, "sequence_type", "standard") != "personalized":
            enabled_variants = [v for v in getattr(sequence, "variants", []) if v.enabled]
            if enabled_variants:
                # Use the pre-assigned variant if one exists on the slot
                chosen = None
                if slot.variant_id is not None:
                    chosen = next(
                        (v for v in enabled_variants if v.id == slot.variant_id),
                        None,
                    )
                # Fallback: random selection (legacy slots without pre-assignment)
                if chosen is None:
                    options = [None] + enabled_variants
                    chosen = random.choice(options)
                if chosen is not None:
                    chosen_variant_id = chosen.id
                    if chosen.subject is not None:
                        seq_subject = chosen.subject
                    if chosen.body:
                        seq_body = chosen.body
                    if chosen.is_html is not None:
                        seq_is_html = chosen.is_html
                    if chosen.preview_text is not None:
                        seq_preview_text = chosen.preview_text
                    log.info(
                        "send_slot_job: A/B: slot=%s seq=%s chose variant_id=%s label=%r",
                        slot.id, sequence.id, chosen_variant_id, chosen.label,
                    )

        # ── Personalized sequence override ───────────────────────────────
        if getattr(sequence, "sequence_type", "standard") == "personalized":
            ov_res = await session.execute(
                select(CustomEmailOverride).where(
                    CustomEmailOverride.campaign_lead_id == cl.id,
                    CustomEmailOverride.sequence_id == sequence.id,
                )
            )
            override = ov_res.scalar_one_or_none()
            if override:
                if override.subject is not None:
                    seq_subject = override.subject
                elif sequence.fallback_subject:
                    seq_subject = sequence.fallback_subject
                if override.body is not None:
                    seq_body = override.body
                elif sequence.fallback_body:
                    seq_body = sequence.fallback_body
                if override.is_html is not None:
                    seq_is_html = override.is_html
                log.info(
                    "send_slot_job: Personalized override: slot=%s seq=%s lead=%s",
                    slot.id, sequence.id, lead.id,
                )
            elif getattr(campaign, "custom_sequence_mode", "wait_for_all") == "asap":
                # Later steps must not overtake this one.  Writing the email
                # queues a recalculation, which adds them all back.
                log.warning(
                    "send_slot_job: custom email not written for seq=%s lead=%s, dropping slot %d",
                    sequence.id, lead.id, slot_id,
                )
                await session.execute(
                    delete(QueueSlot).where(
                        QueueSlot.campaign_lead_id == cl.id,
                        QueueSlot.sequence_index >= slot.sequence_index,
                    )
                )
                await session.commit()
                return
            elif sequence.fallback_subject or sequence.fallback_body:
                if sequence.fallback_subject:
                    seq_subject = sequence.fallback_subject
                if sequence.fallback_body:
                    seq_body = sequence.fallback_body
                log.info(
                    "send_slot_job: Personalized fallback (no override): slot=%s seq=%s lead=%s",
                    slot.id, sequence.id, lead.id,
                )

        # ── Thread / reply chain for follow-up sequences ─────────────────
        reply_to_msg_id = None
        prev_thread_id = None
        references_chain = None
        reply_graph_message_id = None
        prev_email_body_plain: str = ""
        prev_email_body_html: str = ""
        prev_sent_at = None
        render_ctx = RenderContext()  # stable {{random: ...}} picks per email

        if (seq_subject or "").strip() == "":
            all_logs_result = await session.execute(
                select(EmailLog).where(
                    EmailLog.lead_id == lead.id,
                    EmailLog.campaign_id == campaign.id,
                    EmailLog.message_id.isnot(None),
                    EmailLog.message_id != "",
                ).order_by(EmailLog.sent_at.asc())
            )
            all_logs = all_logs_result.scalars().all()

            if all_logs:
                reply_to_msg_id = all_logs[-1].message_id
                references_chain = " ".join(
                    (mid if mid.startswith("<") else f"<{mid}>")
                    for log_entry in all_logs
                    if (mid := log_entry.message_id)
                )
                prev_thread_id = all_logs[-1].thread_id
                if prev_thread_id:
                    _cross_camp_row = await session.execute(
                        select(EmailLog.id).where(
                            EmailLog.lead_id == lead.id,
                            EmailLog.thread_id == prev_thread_id,
                            EmailLog.campaign_id != campaign.id,
                        ).limit(1)
                    )
                    if _cross_camp_row.scalar_one_or_none():
                        log.warning(
                            "send_slot_job: thread %s for lead_id=%s shared with another "
                            "campaign – clearing thread_id",
                            prev_thread_id, lead.id,
                        )
                        prev_thread_id = None

                first_with_subject = next(
                    (e for e in all_logs if e.subject and e.subject.strip()
                     and e.subject != "(no subject)"),
                    None,
                )
                if first_with_subject:
                    orig_subj = first_with_subject.subject
                    subject = orig_subj if orig_subj.lower().startswith("re: ") else f"Re: {orig_subj}"
                else:
                    subject = "(no subject)"

                prev_sent_at = all_logs[-1].sent_at
                _prev_log = all_logs[-1]
                _prev_seq_row = await session.execute(
                    select(Sequence).where(
                        Sequence.campaign_id == campaign.id,
                        Sequence.position == _prev_log.sequence_index,
                    )
                )
                _prev_seq = _prev_seq_row.scalar_one_or_none()
                if _prev_seq:
                    _prev_body_raw = _prev_seq.body or ""
                    _prev_is_html_raw = _prev_seq.is_html
                    if _prev_log.variant_id:
                        _prev_var_row = await session.execute(
                            select(SequenceVariant).where(SequenceVariant.id == _prev_log.variant_id)
                        )
                        _prev_var = _prev_var_row.scalar_one_or_none()
                        if _prev_var and _prev_var.body:
                            _prev_body_raw = _prev_var.body
                            if _prev_var.is_html is not None:
                                _prev_is_html_raw = _prev_var.is_html
                    if getattr(_prev_log, "body", None):
                        _rendered_prev = _prev_log.body
                    else:
                        _rendered_prev = render_body(_prev_body_raw, get_lead_data(lead), context=render_ctx)
                    if _prev_is_html_raw:
                        prev_email_body_html = _rendered_prev
                    else:
                        prev_email_body_plain = _rendered_prev

                if inbox.provider == "office365" and reply_to_msg_id:
                    _needle_msgid = (
                        reply_to_msg_id
                        if reply_to_msg_id.startswith("<")
                        else f"<{reply_to_msg_id}>"
                    )
                    o365_real_row = await session.execute(
                        select(Office365Message)
                        .where(
                            Office365Message.inbox_id == inbox.id,
                            Office365Message.internet_message_id == _needle_msgid,
                            ~Office365Message.message_id.startswith("local-"),
                        )
                        .limit(1)
                    )
                    o365_real_msg = o365_real_row.scalar_one_or_none()
                    if not o365_real_msg and prev_thread_id:
                        o365_real_row = await session.execute(
                            select(Office365Message)
                            .where(
                                Office365Message.inbox_id == inbox.id,
                                Office365Message.conversation_id == prev_thread_id,
                                ~Office365Message.message_id.startswith("local-"),
                            )
                            .order_by(Office365Message.received_at.desc())
                            .limit(1)
                        )
                        o365_real_msg = o365_real_row.scalar_one_or_none()
                    if o365_real_msg:
                        reply_graph_message_id = o365_real_msg.message_id
            else:
                subject = "(no subject)"
        else:
            subject = seq_subject.strip()

        subject = render_body(subject, get_lead_data(lead), context=render_ctx)

        # ── HTML / plain-text decision ────────────────────────────────────
        format_override = None
        if getattr(campaign, "send_all_as_text", False):
            is_html = False
            if getattr(campaign, "track_opens", False) or getattr(campaign, "track_clicks", False):
                format_override = "text_forced_tracking_disabled"
        elif getattr(campaign, "send_first_as_text", False) and slot.sequence_index == 0:
            is_html = False
            if getattr(campaign, "track_opens", False) or getattr(campaign, "track_clicks", False):
                format_override = "first_text_tracking_disabled"
        else:
            if seq_is_html is not None:
                is_html = bool(seq_is_html)
            else:
                is_html = bool(re.search(r"<[a-zA-Z][^>]*>", seq_body or ""))
            if not is_html and (
                getattr(campaign, "track_opens", False) or getattr(campaign, "track_clicks", False)
            ):
                is_html = True
                format_override = "tracking_upgraded_to_html"

        # ── Unsubscribe token ─────────────────────────────────────────────
        unsub_token_res = await session.execute(
            select(LeadUnsubscribeToken).where(
                LeadUnsubscribeToken.lead_id == lead.id,
                LeadUnsubscribeToken.campaign_id == campaign.id,
            )
        )
        unsub_row = unsub_token_res.scalar_one_or_none()
        if unsub_row is None:
            unsub_row = LeadUnsubscribeToken(
                lead_id=lead.id,
                campaign_id=campaign.id,
                token=secrets.token_urlsafe(32),
            )
            session.add(unsub_row)
            await session.flush()

        unsub_url = f"{inbox_tracking_base}/u/{unsub_row.token}"
        lead_data = get_lead_data(lead)
        lead_data["unsubscribe_link"] = unsub_url

        body = render_body(seq_body, lead_data, context=render_ctx)
        if is_html:
            # Inline the editor's block spacing so every mail client renders
            # the message exactly as previewed.
            body = normalize_email_html(body)
        logged_body = body  # exact rendered body persisted on EmailLog
        if is_html and seq_preview_text:
            rendered_preview = render_body(seq_preview_text, lead_data, context=render_ctx)
            preheader = (
                '<div style="display:none !important; visibility:hidden; '
                'font-size:1px; overflow:hidden; max-height:0; mso-hide:all;">'
                f"{rendered_preview}</div>"
            )
            body = preheader + body

        from_addr = inbox.email
        # Render lead variables in the sender name too (e.g. "Jane at Acme")
        from_name = render_body(inbox.display_name or "", lead_data, context=render_ctx)

        # ── Pre-create EmailLog to get an ID for tracking ─────────────────
        email_log_entry = EmailLog(
            lead_id=lead.id,
            campaign_id=campaign.id,
            inbox_id=inbox.id,
            sequence_index=slot.sequence_index,
            variant_id=chosen_variant_id,
            subject=subject,
            body=logged_body,
            format_override=format_override,
            message_id="",
            thread_id=prev_thread_id,
        )
        session.add(email_log_entry)
        await session.flush()

        # ── Inject open/click tracking ────────────────────────────────────
        send_body = body
        link_pairs: list = []
        do_track = is_html and (
            getattr(campaign, "track_opens", False) or getattr(campaign, "track_clicks", False)
        )
        if do_track:
            from app.tracking import inject_tracking_html
            from app.models import TrackedLink as _TrackedLink
            send_body, link_pairs = inject_tracking_html(
                body,
                email_log_entry.id,
                inbox_tracking_base,
                track_opens=getattr(campaign, "track_opens", False),
                track_clicks=getattr(campaign, "track_clicks", False),
                open_token=email_log_entry.open_token,
            )
            for _token, _url in link_pairs:
                session.add(_TrackedLink(email_log_id=email_log_entry.id, token=_token, original_url=_url))

        if getattr(inbox, "beacon_connected", False):
            from app.beacon_client import register_beacon_mappings

            iid = inbox.id
            b_items: list[dict] = [
                {"kind": "unsubscribe", "token": unsub_row.token, "inbox_id": iid}
            ]
            if do_track:
                b_items.insert(0, {"kind": "open", "token": email_log_entry.open_token, "inbox_id": iid})
                for _token, _url in link_pairs:
                    b_items.append(
                        {"kind": "click", "token": _token, "original_url": _url, "inbox_id": iid}
                    )
            try:
                await register_beacon_mappings(inbox, b_items)
            except Exception:
                log.exception(
                    "Beacon register failed for email_log_id=%s; aborting send",
                    email_log_entry.id,
                )
                await session.delete(email_log_entry)
                return

        # ── Append quoted previous email ──────────────────────────────────
        if prev_sent_at and (prev_email_body_html or prev_email_body_plain):
            _from_name = render_body(inbox.display_name or inbox.email, lead_data, context=render_ctx)
            _from_email = inbox.email
            if is_html:
                _prev_html = prev_email_body_html or _plain_to_quoted_html(prev_email_body_plain)
                send_body = send_body + build_quote_html(_prev_html, _from_name, _from_email, prev_sent_at)
            else:
                _prev_plain = prev_email_body_plain or _strip_html_tags(prev_email_body_html)
                if _prev_plain:
                    send_body = send_body + build_quote_plain(_prev_plain, _from_name, _from_email, prev_sent_at)

        list_unsub_url = unsub_url if getattr(campaign, "add_unsubscribe_header", True) else None
        list_unsub_one_click = bool(getattr(campaign, "add_one_click_unsubscribe", True))

        # ── Send ──────────────────────────────────────────────────────────
        # Commit before the network call.  The pre-created EmailLog row and
        # tracking tokens must exist, but keeping the transaction open across
        # a blocking SMTP/HTTP send leaves connections "idle in transaction"
        # and exhausts the pool when many slots are due at once.
        await session.commit()
        if simulate_send:
            fake_thread_id = prev_thread_id or f"test-thread-{email_log_entry.id}"
            result = SendResult(
                message_id=make_msgid(domain="test.local"),
                thread_id=fake_thread_id,
                gmail_message_id=f"test-gmail-{email_log_entry.id}",
            )
        else:
            # ``send_email`` is synchronous (smtplib / urllib / Gmail client) —
            # run it in a worker thread so a slow or hanging relay cannot stall
            # the event loop (and every HTTP request served by it).
            try:
                result = await asyncio.to_thread(
                    send_email,
                    to_email=lead.email,
                    subject=subject,
                    body=send_body,
                    from_email=from_addr,
                    from_name=from_name,
                    reply_to_msg_id=reply_to_msg_id,
                    references=references_chain,
                    is_html=is_html,
                    provider=inbox.provider or "gmail",
                    gmail_access_token=gmail_token,
                    gmail_account=ga,
                    thread_id=prev_thread_id,
                    list_unsubscribe_url=list_unsub_url,
                    list_unsubscribe_one_click=list_unsub_one_click,
                    google_client_id=g_client_id,
                    google_client_secret=g_client_secret,
                    office365_account=o365_account,
                    office365_client_id=o365_client_id,
                    office365_client_secret=o365_client_secret,
                    office365_tenant_id=o365_tenant_id,
                    conversation_id=prev_thread_id if inbox.provider == "office365" else None,
                    reply_graph_message_id=reply_graph_message_id if inbox.provider == "office365" else None,
                    smtp_account=smtp_account,
                )
            except Exception:
                # Unexpected error from send_email: the pre-created EmailLog row
                # was committed before the network call.  Drop it so it does not
                # consume daily quota / count as a sent campaign step, then let
                # _dispatch_slot's handler log it (the slot stays queued).
                log.exception(
                    "send_slot_job: send_email raised for slot %d (lead_id=%s); "
                    "rolling back pre-created email log",
                    slot_id, lead.id,
                )
                await session.delete(email_log_entry)
                await session.commit()
                raise

        # ── Permanent failure ─────────────────────────────────────────────
        if isinstance(result, SendFailure):
            log.warning(
                "send_slot_job: permanent failure for lead_id=%s inbox=%s: [%s] %s",
                lead.id, inbox.email, result.error_type, result.message,
            )
            await session.delete(email_log_entry)
            if result.error_type in ("bounce", "invalid_recipient"):
                prev_enr = getattr(cl, "enrollment_status", None) or "active"
                cl.enrollment_status = "bounced"
                from sqlalchemy import delete as _sql_delete
                await session.execute(
                    _sql_delete(QueueSlot).where(QueueSlot.campaign_lead_id == cl.id)
                )
                await fire_webhook_event(session, "email.bounced", {
                    "lead_id": lead.id, "lead_email": lead.email,
                    "campaign_id": campaign.id, "inbox_id": inbox.id,
                    "error_type": result.error_type, "error_message": result.message,
                    "timestamp": time_provider.utcnow().isoformat() + "Z",
                })
                await fire_webhook_event(session, "lead.status_changed", {
                    "lead_id": lead.id, "lead_email": lead.email,
                    "campaign_id": campaign.id,
                    "old_enrollment_status": prev_enr, "new_enrollment_status": "bounced",
                    "reason": result.message,
                    "timestamp": time_provider.utcnow().isoformat() + "Z",
                })
            elif result.error_type in ("auth_failed", "permission_denied"):
                _mark_inbox_auth_failure(inbox.id, now)
                if not inbox.paused:
                    log.warning(
                        "send_slot_job: pausing inbox %s after %s — sending stops until "
                        "credentials are fixed and the inbox is resumed",
                        inbox.email, result.error_type,
                    )
                    inbox.paused = True
                await fire_webhook_event(
                    session, "token_expired", _auth_failure_event_data(inbox, result)
                )
            elif result.error_type == "request_rejected":
                await _postpone_rejected_send(session, slot, campaign, inbox, result.message)
            await session.commit()
            return

        if not result:
            # Transient failure – roll back the pre-created log; slot stays for retry
            await session.delete(email_log_entry)
            await _alert_repeated_send_failure(
                session, inbox, getattr(smtp_account, "last_send_error", "") or ""
            )
            await session.commit()
            log.warning("send_slot_job: transient failure for slot %d, slot retained for retry", slot_id)
            return

        # ── Success ───────────────────────────────────────────────────────
        email_log_entry.message_id = result.message_id
        email_log_entry.thread_id = result.thread_id or prev_thread_id
        await session.delete(slot)
        await _update_enrollment_after_send(session, cl, campaign, sequence)

        if inbox.provider not in ("office365", "smtp") and email_log_entry.thread_id:
            try:
                from app.unibox import upsert_sent_message as _upsert_sent_gmail
                await _upsert_sent_gmail(
                    session,
                    inbox_id=inbox.id,
                    thread_id=email_log_entry.thread_id,
                    gmail_message_id=result.gmail_message_id,
                    rfc_message_id=result.message_id,
                    subject=subject,
                    to_email=lead.email,
                    from_email=inbox.email,
                    body=send_body,
                    is_html=is_html,
                )
            except Exception:
                log.exception(
                    "send_slot_job: failed to upsert sent Gmail message "
                    "inbox_id=%s lead=%s", inbox.id, lead.email,
                )

        if inbox.provider == "office365" and email_log_entry.thread_id:
            try:
                from app.unibox import upsert_sent_o365_message
                await upsert_sent_o365_message(
                    session,
                    inbox_id=inbox.id,
                    conversation_id=email_log_entry.thread_id,
                    internet_message_id=result.message_id,
                    subject=subject,
                    to_email=lead.email,
                    from_email=inbox.email,
                    body=send_body,
                    is_html=is_html,
                )
            except Exception:
                log.exception(
                    "send_slot_job: failed to upsert sent O365 message "
                    "inbox_id=%s lead=%s", inbox.id, lead.email,
                )

        if inbox.provider == "smtp" and email_log_entry.thread_id:
            try:
                from app.unibox import upsert_sent_smtp_message
                await upsert_sent_smtp_message(
                    session,
                    inbox_id=inbox.id,
                    thread_key=email_log_entry.thread_id,
                    internet_message_id=result.message_id,
                    subject=subject,
                    to_email=lead.email,
                    from_email=inbox.email,
                    body=send_body,
                    is_html=is_html,
                )
            except Exception:
                log.exception(
                    "send_slot_job: failed to upsert sent SMTP message "
                    "inbox_id=%s lead=%s", inbox.id, lead.email,
                )

        await fire_webhook_event(session, "email.sent", {
            "email_log_id": email_log_entry.id,
            "lead_id": lead.id, "lead_email": lead.email,
            "campaign_id": campaign.id, "inbox_id": inbox.id, "inbox_email": inbox.email,
            "subject": subject, "sequence_index": slot.sequence_index,
            "message_id": result.message_id, "thread_id": result.thread_id,
            "timestamp": time_provider.utcnow().isoformat() + "Z",
        })

        # ── Test mode: simulate engagement events ─────────────────────────
        if settings.test_mode:
            from app.models import EmailOpen, EmailClick, TrackedLink as _TL
            fake_ip = f"10.0.{random.randint(0, 255)}.{random.randint(1, 254)}"
            if random.random() < 0.4:
                email_log_entry.opened = True
                session.add(EmailOpen(email_log_id=email_log_entry.id, ip_address=fake_ip))
                await fire_webhook_event(session, "email.opened", {
                    "email_log_id": email_log_entry.id,
                    "lead_id": lead.id, "campaign_id": campaign.id,
                    "ip_address": fake_ip, "timestamp": time_provider.utcnow().isoformat() + "Z",
                })
                if random.random() < 0.5:
                    email_log_entry.clicked = True
                    session.add(EmailClick(
                        email_log_id=email_log_entry.id, ip_address=fake_ip,
                        clicked_at=time_provider.utcnow(),
                    ))
                    await fire_webhook_event(session, "email.clicked", {
                        "email_log_id": email_log_entry.id,
                        "lead_id": lead.id, "campaign_id": campaign.id,
                        "original_url": "https://example.com/test-link",
                        "ip_address": fake_ip, "timestamp": time_provider.utcnow().isoformat() + "Z",
                    })
            if random.random() < 0.15:
                fake_reply = LeadReply(
                    lead_id=lead.id, campaign_id=campaign.id,
                    replied_at=time_provider.utcnow(),
                )
                session.add(fake_reply)
                await session.flush()  # get the assigned id
                await fire_webhook_event(session, "lead.replied", {
                    "lead_id": lead.id, "lead_email": lead.email, "lead_name": lead.name or "",
                    "thread_id": email_log_entry.thread_id or "fake-thread",
                    "inbox_id": inbox.id, "inbox_email": inbox.email,
                    "reply_id": fake_reply.id,
                    "timestamp": time_provider.utcnow().isoformat() + "Z",
                })

        await session.commit()

    last_send_job_run = time_provider.now()
    last_send_job_sent_count += 1
    log.info("send_slot_job: slot %d sent successfully", slot_id)


# ---------------------------------------------------------------------------
# Periodic slot-scan worker – 1 APScheduler job, exact-second asyncio Tasks
# ---------------------------------------------------------------------------

# Tracks slot IDs that already have a live asyncio Task so that two
# consecutive scans overlapping at the 60-second boundary don't double-send.
_pending_slot_ids: set[int] = set()

# Upper bound on slots dispatched per scan tick.  Without it a backlog of tens
# of thousands of overdue slots would be loaded and spawned in one tick.
SLOT_SCAN_BATCH = 500

# Rotation through overdue rows prevents a permanent unsendable prefix from
# starving the rest of the backlog. Upcoming rows are always selected first.
_overdue_scan_cursor: tuple[datetime, int, int] | None = None


def _slot_scan_stmt(
    now: datetime,
    limit: int = SLOT_SCAN_BATCH,
    exclude_ids=(),
    *,
    upcoming_only: bool = False,
    overdue_only: bool = False,
    after: tuple[datetime, int, int] | None = None,
):
    """Due slots for the next 60 s, ignoring paused campaigns/inboxes.

    Paused flags are checked again in ``send_slot_job``; this only keeps the
    scan from dispatching work that is certain to be skipped.  ``paused`` is
    nullable on campaigns, and send-time truthiness treats NULL as active, so
    the filter is ``IS NOT TRUE``.
    """
    conditions = [
        QueueSlot.scheduled_date <= now + timedelta(seconds=60),
        Campaign.paused.isnot(True),
        Inbox.paused.isnot(True),
    ]
    if upcoming_only:
        conditions.append(QueueSlot.scheduled_date > now)
    if overdue_only:
        conditions.append(QueueSlot.scheduled_date <= now)
    if after is not None:
        after_date, after_position, after_id = after
        conditions.append(
            (QueueSlot.scheduled_date > after_date)
            | (
                (QueueSlot.scheduled_date == after_date)
                & (
                    (QueueSlot.position_in_day > after_position)
                    | (
                        (QueueSlot.position_in_day == after_position)
                        & (QueueSlot.id > after_id)
                    )
                )
            )
        )
    stmt = (
        select(QueueSlot.id, QueueSlot.scheduled_date, QueueSlot.position_in_day)
        .join(CampaignLead, QueueSlot.campaign_lead_id == CampaignLead.id)
        .join(Campaign, CampaignLead.campaign_id == Campaign.id)
        .join(Inbox, QueueSlot.inbox_id == Inbox.id)
        .where(*conditions)
        .order_by(QueueSlot.scheduled_date, QueueSlot.position_in_day, QueueSlot.id)
        .limit(limit)
    )
    if exclude_ids:
        stmt = stmt.where(QueueSlot.id.notin_(list(exclude_ids)))
    return stmt


async def _dispatch_slot(slot_id: int, delay: float) -> None:
    """Sleep for *delay* seconds then call send_slot_job.  Removes from pending set."""
    try:
        if delay > 0:
            await asyncio.sleep(delay)
        # Queue rule #5: bound total concurrent dispatches.
        async with _send_dispatch_semaphore():
            await send_slot_job(slot_id)
    except asyncio.CancelledError:
        raise
    except Exception:
        # Never let a failed task take the scheduler down (or die silently):
        # the slot stays queued and the next scan retries it.
        log.exception("send_slot_job: unhandled error for slot_id=%s", slot_id)
    finally:
        _pending_slot_ids.discard(slot_id)


async def run_slot_scan_job() -> None:
    """Dispatch a bounded, fair mix of upcoming and overdue slots."""
    global _overdue_scan_cursor

    now = time_provider.now()
    pending = set(_pending_slot_ids)
    async with AsyncSessionLocal() as session:
        upcoming = (
            await session.execute(
                _slot_scan_stmt(
                    now,
                    limit=SLOT_SCAN_BATCH,
                    exclude_ids=pending,
                    upcoming_only=True,
                )
            )
        ).all()

        overdue = []
        remaining = SLOT_SCAN_BATCH - len(upcoming)
        if remaining:
            excluded = pending | {row.id for row in upcoming}
            overdue = (
                await session.execute(
                    _slot_scan_stmt(
                        now,
                        limit=remaining,
                        exclude_ids=excluded,
                        overdue_only=True,
                        after=_overdue_scan_cursor,
                    )
                )
            ).all()
            if len(overdue) < remaining and _overdue_scan_cursor is not None:
                excluded |= {row.id for row in overdue}
                wrapped = (
                    await session.execute(
                        _slot_scan_stmt(
                            now,
                            limit=remaining - len(overdue),
                            exclude_ids=excluded,
                            overdue_only=True,
                        )
                    )
                ).all()
                overdue.extend(wrapped)

    if overdue:
        last = overdue[-1]
        _overdue_scan_cursor = (last.scheduled_date, last.position_in_day, last.id)
    elif not upcoming:
        _overdue_scan_cursor = None

    rows = [*upcoming, *overdue]
    dispatched = 0
    for slot_id, scheduled_date, _position in rows:
        if slot_id in _pending_slot_ids:
            continue
        delay = (scheduled_date - now).total_seconds()
        _pending_slot_ids.add(slot_id)
        asyncio.create_task(_dispatch_slot(slot_id, delay))
        dispatched += 1

    if dispatched:
        log.info(
            "run_slot_scan_job: dispatched %d task(s) (window %s → +60 s)",
            dispatched, now.isoformat(),
        )


async def run_telemetry_heartbeat_job() -> None:
    """Periodic anonymous usage heartbeat (see app/telemetry.py).

    Registered in main.py. Sends only when telemetry is enabled and configured;
    every error is swallowed so an unreachable hub can never affect the app.
    """
    from app import telemetry

    if not telemetry.telemetry_active():
        return
    try:
        async with AsyncSessionLocal() as session:
            if await telemetry.send_telemetry(session):
                log.info("telemetry: heartbeat sent")
    except Exception:
        log.debug("telemetry: heartbeat failed", exc_info=True)
