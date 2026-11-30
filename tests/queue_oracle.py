"""Reference scheduler used as a test oracle.

Implements docs/QUEUE_RULES.md literally over ORM rows: one enrollment at a
time, one day at a time, no lookahead or batching.  It shares only rule
definitions with the engine, never its placement code.
"""
from __future__ import annotations

import dataclasses
from collections import defaultdict
from datetime import date, datetime, timedelta

try:
    from zoneinfo import ZoneInfo
except ImportError:  # pragma: no cover - Python < 3.9
    ZoneInfo = None  # type: ignore[assignment]

from sqlalchemy import select

from app.models import Campaign, CampaignInbox, CampaignLead, EmailLog, Inbox, Lead, LeadReply, Sequence
from app.queue_logic import queue_horizon_days

# Mirrors app/campaign_lead_status.py, the rule set the contract points at.
SCHEDULABLE_ENROLLMENT = {"active", "contacted"}
BLOCKED_INTEREST = {"not_interested", "out_of_office"}
BLOCKED_VERIFICATION = {"invalid", "risky", "pending"}
MAX_PLACEMENT_DAYS = 365  # rule #3: give up after 365 business days


@dataclasses.dataclass
class OracleResult:
    # (campaign_lead_id, sequence_index, inbox_id, campaign-local date)
    slots: set
    # (inbox_id, date) -> sends used that day, already-sent EmailLogs included
    per_inbox_day: dict


def campaign_now(campaign, now_utc: datetime | None = None) -> datetime:
    """Naive 'now' in the campaign's timezone (server time when unset)."""
    now_utc = now_utc or datetime.utcnow()
    tz_name = getattr(campaign, "timezone", None)
    if tz_name and ZoneInfo is not None:
        try:
            return now_utc.replace(tzinfo=ZoneInfo("UTC")).astimezone(ZoneInfo(tz_name)).replace(tzinfo=None)
        except Exception:
            pass
    return now_utc


def campaign_today(campaign, now_utc: datetime | None = None) -> date:
    return campaign_now(campaign, now_utc).date()


def effective_daily_limit(inbox, day: date) -> int:
    if not getattr(inbox, "ramp_up_enabled", False):
        return inbox.max_emails_per_day
    started = getattr(inbox, "ramp_up_started_at", None) or inbox.created_at
    started = started.date() if isinstance(started, datetime) else started
    elapsed = max(0, (day - started).days)
    start = max(1, getattr(inbox, "ramp_up_start", 1))
    step = max(1, getattr(inbox, "ramp_up_step_size", 1))
    return min(elapsed * step + start, inbox.max_emails_per_day)


def daily_capacity(campaign, inbox, day: date) -> int:
    """Effective limit: ramp-up, also bounded by the sending window and min gap."""
    limit = effective_daily_limit(inbox, day)
    gap = getattr(inbox, "wait_minutes_between", 0) or 0
    if gap <= 0:
        return limit
    def minutes(value):
        hours, _, mins = (value or "").partition(":")
        return int(hours) * 60 + int(mins or 0)
    span = minutes(campaign.sending_hours_end or "17:00") - minutes(campaign.sending_hours_start or "09:00")
    return min(limit, max(0, span // gap + 1))


def next_sending_day(day: date, sending_days) -> date:
    while day.weekday() not in sending_days:
        day += timedelta(days=1)
    return day


def business_days_after(day: date, sending_days, wait_days: int) -> date:
    if wait_days <= 0:
        return next_sending_day(day, sending_days)
    counted = 0
    while counted < wait_days:
        day += timedelta(days=1)
        if day.weekday() in sending_days:
            counted += 1
    return day


def _eligible(campaign, cl, lead, replied_lead_ids) -> bool:
    return (
        not getattr(cl, "sending_paused", False)
        and (cl.enrollment_status or "active") in SCHEDULABLE_ENROLLMENT
        and cl.interest_status not in BLOCKED_INTEREST
        and lead.email_verification_status not in BLOCKED_VERIFICATION
        and not (getattr(campaign, "stop_on_reply", False) and cl.lead_id in replied_lead_ids)
    )


async def _scalars(session, statement):
    return (await session.execute(statement)).scalars().all()


async def expected_slots(
    session,
    campaign_ids=None,
    *,
    mode: str = "v2",
    horizon_days_override: int | None = None,
    now_utc: datetime | None = None,
) -> OracleResult:
    """Contract-expected queue for *campaign_ids*, processed in rebuild order.

    Assumes no pending QueueSlot rows: sent EmailLogs are the only prior state.
    """
    if campaign_ids is None:
        campaign_ids = list((await session.execute(select(Campaign.id).order_by(Campaign.id))).scalars())
    horizon = horizon_days_override if horizon_days_override is not None else queue_horizon_days()

    counts: dict = defaultdict(int)
    for inbox_id, sent_at in (
        await session.execute(select(EmailLog.inbox_id, EmailLog.sent_at).where(EmailLog.inbox_id.isnot(None)))
    ).all():
        if sent_at is not None:
            counts[(inbox_id, sent_at.date())] += 1

    slots: set = set()
    for campaign_id in campaign_ids:
        campaign = await session.get(Campaign, campaign_id)
        if campaign is None or getattr(campaign, "paused", False):
            continue
        inboxes = [
            row[1]
            for row in (
                await session.execute(
                    select(CampaignInbox, Inbox)
                    .join(Inbox, Inbox.id == CampaignInbox.inbox_id)
                    .where(CampaignInbox.campaign_id == campaign_id, Inbox.paused == False)  # noqa: E712
                    .order_by(CampaignInbox.position, CampaignInbox.inbox_id)
                )
            ).all()
        ]
        sequences = list(await _scalars(session, select(Sequence).where(Sequence.campaign_id == campaign_id).order_by(Sequence.position)))
        if not inboxes or not sequences:
            continue

        replied = set(await _scalars(session, select(LeadReply.lead_id).where(LeadReply.campaign_id == campaign_id)))
        enrollments = [
            (cl, lead)
            for cl, lead in (
                await session.execute(
                    select(CampaignLead, Lead)
                    .join(Lead, Lead.id == CampaignLead.lead_id)
                    .where(CampaignLead.campaign_id == campaign_id)
                )
            ).all()
            if _eligible(campaign, cl, lead, replied)
        ]
        logs_by_lead: dict = defaultdict(list)
        if enrollments:
            logs = await _scalars(
                session,
                select(EmailLog).where(
                    EmailLog.campaign_id == campaign_id,
                    EmailLog.lead_id.in_([lead.id for _cl, lead in enrollments]),
                ),
            )
            for log in logs:
                logs_by_lead[log.lead_id].append(log)

        # Follow-ups before new enrollments: started threads get first claim.
        ordered = sorted(
            enrollments, key=lambda pair: (0 if pair[0].lead_id in logs_by_lead else 1, pair[0].id)
        )
        today = campaign_today(campaign, now_utc)
        sending_days = list(campaign.sending_days or [0, 1, 2, 3, 4])
        horizon_end = today + timedelta(days=horizon)
        inbox_map = {inbox.id: inbox for inbox in inboxes}

        for cl, _lead in ordered:
            lead_logs = logs_by_lead.get(cl.lead_id, [])
            last_sent_index = max((log.sequence_index for log in lead_logs), default=-1)
            steps = [(i, seq) for i, seq in enumerate(sequences) if i > last_sent_index]
            if not steps:
                continue
            if lead_logs:
                latest = max(lead_logs, key=lambda row: (row.sent_at or datetime.min, row.id))
                start_date, locked = latest.sent_at.date(), inbox_map.get(latest.inbox_id)
            else:
                start_date, locked = today, None
            last_scheduled: date | None = None

            for index, seq in steps:
                if index == 0:
                    ideal = next_sending_day(max(start_date, today), sending_days)
                else:
                    reference = last_scheduled if last_scheduled is not None else start_date
                    ideal = business_days_after(reference, sending_days, seq.wait_days_after_previous or 0)
                    if ideal < today:
                        ideal = next_sending_day(today, sending_days)

                day, chosen = ideal, None
                for _attempt in range(MAX_PLACEMENT_DAYS):
                    if locked is not None:
                        if counts[(locked.id, day)] < daily_capacity(campaign, locked, day):
                            chosen = locked
                            break
                    else:
                        # The contract fixes capacity, not which free inbox wins.
                        # Rotating by enrollment id keeps this deterministic.
                        start = cl.id % len(inboxes)
                        for offset in range(len(inboxes)):
                            candidate = inboxes[(start + offset) % len(inboxes)]
                            if counts[(candidate.id, day)] < daily_capacity(campaign, candidate, day):
                                chosen = candidate
                                break
                        if chosen is not None:
                            break
                    day = next_sending_day(day + timedelta(days=1), sending_days)

                if chosen is None:
                    break
                if locked is None:
                    locked = chosen
                last_scheduled = day
                # v2 persists only inside the rolling window; the chain still
                # advances so later steps keep their business-day spacing.
                if mode == "legacy" or day <= horizon_end:
                    counts[(chosen.id, day)] += 1
                    slots.add((cl.id, index, chosen.id, day))

    return OracleResult(slots=slots, per_inbox_day=dict(counts))
