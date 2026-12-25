"""Queue slot reservation and recalculation logic."""
import logging
import os
import random
from datetime import datetime, date, time, timedelta
from app import time as time_provider
from typing import List, Optional, Tuple
from sqlalchemy import select, func, delete, exists
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased, selectinload
try:
    from zoneinfo import ZoneInfo
except ImportError:
    ZoneInfo = None  # type: ignore[assignment,misc]  # Python < 3.9 fallback

from app.campaign_lead_status import campaign_lead_schedule_eligibility_clause
from app.models import Campaign, Sequence, CampaignLead, QueueSlot, Inbox, EmailLog, CampaignInbox, Lead

log = logging.getLogger("quickly.queue")

# Bind-parameter chunking: Postgres caps a single statement at 32,767 bound
# parameters, so any `.in_(...)` over enrollments must be split into chunks.
IN_CLAUSE_CHUNK_SIZE = 1000

# Rolling-horizon bounds (v2 mode).  Only slots inside
# [today, today + horizon] are materialised; extend_queue_horizon() tops up
# the next window.  Legacy mode materialises the full 365-business-day horizon.
QUEUE_HORIZON_ENV = "QUICKLY_QUEUE_HORIZON_DAYS"
DEFAULT_QUEUE_HORIZON_DAYS = 45
LEGACY_QUEUE_HORIZON_DAYS = 365
# Rule #3 (docs/QUEUE_RULES.md): a step that cannot be placed within 365
# business days skips the lead's remaining steps.  Evaluated at placement.
MAX_PLACEMENT_BUSINESS_DAYS = 365


def queue_horizon_days() -> int:
    """Bounded rolling horizon in calendar days (env QUICKLY_QUEUE_HORIZON_DAYS)."""
    raw = os.environ.get(QUEUE_HORIZON_ENV)
    if raw is None or not raw.strip():
        return DEFAULT_QUEUE_HORIZON_DAYS
    try:
        value = int(raw)
    except ValueError:
        return DEFAULT_QUEUE_HORIZON_DAYS
    return max(1, value)


def _chunked(items, size: int = IN_CLAUSE_CHUNK_SIZE):
    """Yield successive `size`-length lists; never one giant parameter list."""
    items = list(items)
    for start in range(0, len(items), size):
        yield items[start:start + size]


async def _scheduler_mode(session: AsyncSession) -> str:
    """Current scheduler mode; defaults to v2 when unset."""
    try:
        from app.queue_mode import get_mode

        return await get_mode(session)
    except Exception:
        from app.queue_mode import MODE_V2

        return MODE_V2


def _mode_is_legacy(mode: str) -> bool:
    from app.queue_mode import MODE_LEGACY

    return mode == MODE_LEGACY


def _horizon_end_for_mode(
    mode: str,
    campaign=None,
    today: Optional[date] = None,
) -> Optional[date]:
    """Persistence horizon end.  None = full horizon (legacy)."""
    if _mode_is_legacy(mode):
        return None
    if today is None:
        today = _campaign_now(campaign).date() if campaign is not None else time_provider.today()
    return today + timedelta(days=queue_horizon_days())


def _preseed_window_end(mode: str, campaign=None, today: Optional[date] = None) -> date:
    """Inclusive upper bound for slot reads: today + horizon."""
    if today is None:
        today = _campaign_now(campaign).date() if campaign is not None else time_provider.today()
    horizon = LEGACY_QUEUE_HORIZON_DAYS if _mode_is_legacy(mode) else queue_horizon_days()
    return today + timedelta(days=horizon)


async def queue_horizon_end(session: AsyncSession, campaign=None) -> Optional[date]:
    """Persistence horizon end for a scoped write in the current mode (None = full)."""
    return _horizon_end_for_mode(await _scheduler_mode(session), campaign)


def compute_effective_daily_limit(inbox, for_date: Optional[date] = None) -> int:
    """Return the effective daily send limit for an inbox on a given date.

    When ramp-up is enabled the inbox starts at ramp_up_start emails on the
    day ramp-up was enabled and gains ramp_up_step_size additional slots per
    calendar day until it reaches max_emails_per_day.  The reference date is
    ramp_up_started_at (set when the user enables ramp-up) so that old inboxes
    always start from the correct baseline regardless of when the inbox was
    first created.

    When the inbox is paused and ramp_up_paused_at is set, the warm-up
    progression freezes: the effective date is clamped to the pause date so
    that further calendar days do not advance the limit.
    """
    if isinstance(inbox, int):
        return inbox
    if not getattr(inbox, "ramp_up_enabled", False):
        return inbox.max_emails_per_day
    ref = for_date or datetime.utcnow().date()
    # Freeze at the pause date when the inbox is paused
    paused = getattr(inbox, "paused", False)
    paused_at = getattr(inbox, "ramp_up_paused_at", None)
    if paused and paused_at is not None:
        ref = paused_at.date() if isinstance(paused_at, datetime) else paused_at
    # Use ramp_up_started_at when available, fall back to created_at
    started_at = getattr(inbox, "ramp_up_started_at", None)
    if started_at is not None:
        started = started_at.date() if isinstance(started_at, datetime) else started_at
    else:
        started = inbox.created_at.date() if isinstance(inbox.created_at, datetime) else inbox.created_at
    days_since_start = max(0, (ref - started).days)
    start = max(1, getattr(inbox, "ramp_up_start", 1))
    step = max(1, getattr(inbox, "ramp_up_step_size", 1))
    return min(days_since_start * step + start, inbox.max_emails_per_day)


def _parse_time(s: str) -> time:
    """Parse 'HH:MM' string to a time object."""
    try:
        parts = s.strip().split(":")
        if len(parts) != 2:
            return time(9, 0)
        h = int(parts[0])
        m = int(parts[1])
        if h == 24 and m == 0:
            return time(23, 59)
        if not (0 <= h <= 23 and 0 <= m <= 59):
            return time(9, 0)
        return time(h, m)
    except Exception:
        return time(9, 0)


def _estimated_send_time(sending_hours_start: str, wait_minutes: int, position_in_day: int) -> time:
    """Compute the estimated send time for a given position on a day."""
    start = _parse_time(sending_hours_start)
    offset = (position_in_day - 1) * wait_minutes
    total_minutes = start.hour * 60 + start.minute + offset
    h = total_minutes // 60
    m = total_minutes % 60
    if h >= 24:
        h = 23
        m = 59
    return time(h, m)


def _time_to_minutes(t: time) -> int:
    """Minutes from midnight."""
    return t.hour * 60 + t.minute


def _apply_jitter(dt: datetime, inbox) -> datetime:
    """Add a random [0, max_jitter_seconds] offset to dt.

    Returns dt unchanged when the inbox has no jitter configured (0 or unset).
    """
    max_s = getattr(inbox, "max_jitter_seconds", 0)
    if not max_s:
        return dt
    return dt + timedelta(seconds=random.randint(0, max_s))


# ── Timezone helpers ───────────────────────────────────────────────────────────

def _get_tz(tz_name: Optional[str]):
    """Return a ZoneInfo for tz_name, or None if unset / unavailable."""
    if ZoneInfo is None or not tz_name:
        return None
    try:
        return ZoneInfo(tz_name)
    except Exception:
        return None


def _campaign_now(campaign) -> datetime:
    """Return naive 'now' in the campaign's configured timezone.

    Falls back to server-local time when no timezone is set on the campaign.
    """
    tz = _get_tz(getattr(campaign, "timezone", None))
    if tz:
        return datetime.now(tz=tz).replace(tzinfo=None)
    return time_provider.now()


def _to_utc_naive(naive_dt: datetime, campaign) -> datetime:
    """Convert a naive campaign-tz datetime to naive UTC.

    Returns *dt* unchanged when the campaign has no timezone configured
    (server-local time is assumed to be UTC in that case).
    """
    tz = _get_tz(getattr(campaign, "timezone", None))
    if tz and ZoneInfo:
        try:
            return naive_dt.replace(tzinfo=tz).astimezone(ZoneInfo("UTC")).replace(tzinfo=None)
        except Exception:
            pass
    return naive_dt


def _utc_to_campaign_local(dt: datetime, campaign) -> datetime:
    """Campaign-local naive time of a stored naive-UTC datetime."""
    tz = _get_tz(getattr(campaign, "timezone", None))
    if tz is None:
        return dt
    return dt.replace(tzinfo=ZoneInfo("UTC")).astimezone(tz).replace(tzinfo=None)


def _utc_to_campaign_date(dt: datetime, campaign) -> date:
    """Campaign-local date of a stored naive-UTC datetime."""
    return _utc_to_campaign_local(dt, campaign).date()


def _utc_bounds_for_campaign_day(day: date, campaign) -> tuple:
    """Return naive-UTC (day_start, day_end) that bracket the given campaign-tz date.

    For example, Africa/Cairo (UTC+2) March 4 → UTC 2026-03-03 22:00 … 2026-03-04 22:00.
    Falls back to midnight-to-midnight naive when no timezone is set.

    NOTE: timezones ahead of UTC by more than 12 h (Pacific/Kiritimati, etc.) can
    cause the start bound to land on the *previous* UTC day; that edge-case is
    accepted here since it only affects slot-counting accuracy, not correctness.
    """
    tz = _get_tz(getattr(campaign, "timezone", None))
    if tz and ZoneInfo:
        try:
            utc = ZoneInfo("UTC")
            start = datetime.combine(day, time(0, 0)).replace(tzinfo=tz).astimezone(utc).replace(tzinfo=None)
            end = datetime.combine(day + timedelta(days=1), time(0, 0)).replace(tzinfo=tz).astimezone(utc).replace(tzinfo=None)
            return start, end
        except Exception:
            pass
    return datetime.combine(day, time(0, 0)), datetime.combine(day + timedelta(days=1), time(0, 0))


# ── End timezone helpers ───────────────────────────────────────────────────────



async def _next_available_send_time_today(
    session: AsyncSession,
    inbox_id: int,
    day: date,
    sending_start: str,
    sending_end: str,
    wait_minutes: int,
    now: datetime,
    cache: Optional[dict] = None,
    campaign=None,
) -> Optional[datetime]:
    """
    Next available send time today that is >= now and within the sending window.
    Respects existing slots (no double-booking) and the wait_minutes grid.
    Returns None if no slot is left today (window ended or at capacity by time).

    *day* and *now* are expressed in the campaign's local timezone (campaign-tz
    naive datetimes).  When *campaign* has a timezone configured the DB query
    uses proper UTC bounds so that previously-stored UTC slot times are
    converted back to campaign-local minutes before conflict-checking.
    The returned datetime is campaign-tz naive; callers must convert to UTC
    via ``_to_utc_naive()`` before persisting.
    """
    start_t = _parse_time(sending_start)
    end_t = _parse_time(sending_end)
    start_min = _time_to_minutes(start_t)
    end_min = _time_to_minutes(end_t)
    BUFFER_MINUTES = 1
    # An inbox may allow back-to-back sends (min gap 0); the grid still needs a
    # non-zero step or placement divides by zero and loops forever.
    wait_minutes = max(1, int(wait_minutes or 0))

    now_min = (
        _time_to_minutes(now.time()) + BUFFER_MINUTES
        if now.date() == day
        else 0
    )

    # Determine whether the campaign uses a non-UTC timezone.
    tz = _get_tz(getattr(campaign, "timezone", None)) if campaign else None

    # Always use the in-memory time cache when it is available.  The cache is
    # pre-seeded with campaign-local minutes (fixed alongside this change), so
    # it is safe for timezone-aware campaigns.  Without using the cache,
    # unflushed QueueSlot objects added during the same bulk operation are
    # invisible to the DB query — causing every lead to receive the same
    # "first available" time-slot and violating inbox rate-limits.
    use_time_cache = (cache is not None)
    time_key = ("times", inbox_id, day)
    if use_time_cache and time_key in cache:
        existing_minutes = cache[time_key].copy()
    elif use_time_cache and ("_preseeded",) in cache:
        existing_minutes = set()
    else:
        # No cache available: fall back to a DB query (used by the send job
        # which does not carry a slot cache).
        if campaign:
            day_start, day_end = _utc_bounds_for_campaign_day(day, campaign)
        else:
            day_start = datetime.combine(day, time(0, 0))
            day_end = datetime.combine(day + timedelta(days=1), time(0, 0))
        result = await session.execute(
            select(QueueSlot.scheduled_date).where(
                QueueSlot.inbox_id == inbox_id,
                QueueSlot.scheduled_date >= day_start,
                QueueSlot.scheduled_date < day_end,
            )
        )
        existing_minutes = set()
        for (dt,) in result.all():
            if tz and ZoneInfo:
                # Stored times are UTC; convert to campaign-local for grid comparison
                dt_local = dt.replace(tzinfo=ZoneInfo("UTC")).astimezone(tz).replace(tzinfo=None)
            else:
                dt_local = dt
            existing_minutes.add(dt_local.hour * 60 + dt_local.minute)
        # Do not write back to cache here — there is no cache to write to.

    # First candidate: next slot on the grid that is >= max(now, start)
    base = max(now_min, start_min)
    # Round up to next grid: start_min + k * wait_minutes >= base
    k = 0 if base <= start_min else ((base - start_min + wait_minutes - 1) // wait_minutes)
    candidate_min = start_min + k * wait_minutes
    while candidate_min <= end_min:
        if candidate_min not in existing_minutes and candidate_min >= now_min:
            # Return campaign-tz naive datetime; caller converts to UTC
            return datetime.combine(day, time(candidate_min // 60, candidate_min % 60))
        candidate_min += wait_minutes
    return None



def next_business_date(from_date: date, sending_days: List[int], delta_days: int) -> date:
    """Advance from_date by delta_days counting only business days (in sending_days)."""
    if delta_days <= 0:
        d = from_date
        while d.weekday() not in sending_days:
            d += timedelta(days=1)
        return d
    count = 0
    d = from_date
    while count < delta_days:
        d += timedelta(days=1)
        if d.weekday() in sending_days:
            count += 1
    return d


async def count_slots_on_date(
    session: AsyncSession, 
    inbox_id: int, 
    day: date,
    cache: Optional[dict] = None,
) -> int:
    """Count queue slots for this inbox on the given date. 
    Uses cache if provided to avoid redundant queries.
    """
    if cache is not None:
        key = (inbox_id, day)
        if key in cache:
            return cache[key]
        # If cache is pre-seeded, any missing key means 0 slots on this date
        if ("_preseeded",) in cache:
            return 0
    
    day_start = datetime.combine(day, datetime.min.time())
    day_end = datetime.combine(day + timedelta(days=1), datetime.min.time())
    q = (
        select(func.count(QueueSlot.id))
        .where(
            QueueSlot.inbox_id == inbox_id,
            QueueSlot.scheduled_date >= day_start,
            QueueSlot.scheduled_date < day_end,
        )
    )
    result = await session.execute(q)
    count = result.scalar() or 0
    
    if cache is not None:
        cache[key] = count
    
    return count





async def _get_preferred_inbox_for_lead(
    session: AsyncSession,
    lead_id: int,
    campaign_id: int,
    available_inbox_ids: List[int],
    campaign_lead_id: Optional[int] = None,
) -> Optional[int]:
    """
    Check if this lead was already contacted with an inbox in this campaign.
    Checks both sent emails (EmailLog) and existing queue slots (QueueSlot).
    If yes and that inbox is still available, return it (inbox persistence).
    Otherwise, return None to use round-robin.
    """
    # First check EmailLog for sent emails (highest priority)
    result = await session.execute(
        select(EmailLog.inbox_id)
        .where(
            EmailLog.lead_id == lead_id,
            EmailLog.campaign_id == campaign_id,
            EmailLog.inbox_id.isnot(None),
        )
        .order_by(EmailLog.sent_at.desc())
        .limit(1)
    )
    inbox_id = result.scalar_one_or_none()
    if inbox_id and inbox_id in available_inbox_ids:
        log.info("Inbox persistence (from EmailLog): lead %s -> inbox %s", lead_id, inbox_id)
        return inbox_id
    
    # If no sent emails, check existing QueueSlot records
    # Get campaign_lead_id if not provided
    if campaign_lead_id is None:
        cl_result = await session.execute(
            select(CampaignLead.id)
            .where(
                CampaignLead.lead_id == lead_id,
                CampaignLead.campaign_id == campaign_id,
            )
        )
        campaign_lead_id = cl_result.scalar_one_or_none()
    
    if campaign_lead_id:
        slot_result = await session.execute(
            select(QueueSlot.inbox_id)
            .where(QueueSlot.campaign_lead_id == campaign_lead_id)
            .order_by(QueueSlot.sequence_index.asc())
            .limit(1)
        )
        inbox_id = slot_result.scalar_one_or_none()
        if inbox_id and inbox_id in available_inbox_ids:
            log.info("Inbox persistence (from QueueSlot): lead %s -> inbox %s", lead_id, inbox_id)
            return inbox_id
    
    return None


async def next_available_slot_position(
    session: AsyncSession, inbox_id: int, day: date, cache: Optional[dict] = None
) -> int:
    """Next position_in_day (1-based) for this inbox on this day."""
    count = await count_slots_on_date(session, inbox_id, day, cache)
    return count + 1


async def _check_next_step_fits(
    session: AsyncSession,
    start_date: date,
    sequences: List[Sequence],
    inboxes: List[Tuple[int, any, int]],  # (inbox_id, inbox_obj, wait_minutes)
    last_sent_sequence_index: int,
    cache: Optional[dict] = None,
) -> bool:
    """Rule 6: only the next unsent step decides the start day.

    Later steps find their own earliest day while being placed. Testing the
    whole chain up front pushed a lead past a day that still had room.
    """
    if last_sent_sequence_index + 1 >= len(sequences):
        return True
    for inbox_id, inbox_obj, _ in inboxes:
        max_per_day = compute_effective_daily_limit(inbox_obj, start_date)
        count = await count_slots_on_date(session, inbox_id, start_date, cache)
        if count < max_per_day:
            return True
    return False


async def _inbox_can_start_on(
    session: AsyncSession,
    candidate: Tuple[int, any, int],
    day: date,
    sequences: List[Sequence],
    last_sent_sequence_index: int,
    campaign: Campaign,
    now: datetime,
    cache: Optional[dict] = None,
) -> bool:
    """Capacity on *day*, and for today also a send time still ahead of *now*.

    Without the time check a finished day looks free on every inbox that is
    below its limit, so new leads all lock to those and skip the full one.
    """
    if not await _check_next_step_fits(
        session, day, sequences, [candidate], last_sent_sequence_index, cache
    ):
        return False
    if day != now.date():
        return True
    return (
        await _next_available_send_time_today(
            session, candidate[0], day,
            campaign.sending_hours_start or "09:00",
            campaign.sending_hours_end or "17:00",
            candidate[2], now, cache, campaign=campaign,
        )
        is not None
    )


async def _pick_inbox_with_capacity(
    session: AsyncSession,
    inboxes: List[Tuple[int, int]],  # (inbox_id, max_per_day)
    day: date,
    round_robin_index: int,
    cache: Optional[dict] = None,
) -> Optional[Tuple[int, int]]:
    """Return (inbox_id, max_per_day) for an inbox that has capacity on day, or None."""
    if not inboxes:
        return None
    for i in range(len(inboxes)):
        idx = (round_robin_index + i) % len(inboxes)
        inbox_id, max_per_day = inboxes[idx]
        count = await count_slots_on_date(session, inbox_id, day, cache)
        if count < max_per_day:
            return (inbox_id, max_per_day)
    return None


async def reserve_slots_for_lead(
    session: AsyncSession,
    campaign_lead_id: int,
    campaign: Campaign,
    inboxes: List[Tuple[int, any, int]],  # (inbox_id, inbox_obj, wait_minutes_between)
    sequences: List[Sequence],
    lead_id: int,  # Add lead_id for inbox persistence
    start_date: Optional[date] = None,
    last_sent_sequence_index: int = -1,
    forced_inbox_id: Optional[int] = None,  # Force specific inbox (for recalculation)
    cache: Optional[dict] = None,  # Slot count cache for performance
    horizon_end: Optional[date] = None,  # v2 bounded horizon: persist slots with date <= horizon_end only
    skip_inbox_persistence_lookup: bool = False,  # caller already batch-loaded inbox persistence
) -> None:
    """
    Reserve queue slots for one campaign_lead.
    Each slot is assigned to an inbox that has capacity that day.
    Implements inbox persistence: once a lead is contacted with an inbox, always use that inbox.
    forced_inbox_id: If provided, skip inbox persistence check and use this inbox.
    horizon_end: bounded rolling horizon — slots past this date are not persisted,
    but placement (incl. rule #3) is still evaluated in full; ``extend_queue_horizon`` tops up.
    """
    sending_days = campaign.sending_days or [0, 1, 2, 3, 4]
    if not inboxes:
        log.warning("reserve_slots_for_lead: no inboxes for campaign %s", campaign.id)
        return
    if not sequences:
        log.warning("reserve_slots_for_lead: no sequences for campaign %s", campaign.id)
        return

    to_schedule = [
        (i, seq)
        for i, seq in enumerate(sequences)
        if i > last_sent_sequence_index
    ]
    if not to_schedule:
        log.info("reserve_slots_for_lead: nothing to schedule (all already sent) cl=%s", campaign_lead_id)
        return

    # Check for inbox persistence
    available_inbox_ids = [inbox[0] for inbox in inboxes]
    preferred_inbox_id = forced_inbox_id  # Use forced inbox if provided
    
    if preferred_inbox_id is None and not skip_inbox_persistence_lookup:
        # Check if this lead was already contacted
        preferred_inbox_id = await _get_preferred_inbox_for_lead(
            session, lead_id, campaign.id, available_inbox_ids, campaign_lead_id
        )
    
    # Lock the lead to a single inbox for all scheduled sequence slots.
    # If we already have a persisted/forced inbox, enforce it immediately.
    locked_inbox_id = preferred_inbox_id
    if locked_inbox_id:
        inboxes = [inbox for inbox in inboxes if inbox[0] == locked_inbox_id]
        log.info("Using inbox persistence: lead %s locked to inbox %s", lead_id, locked_inbox_id)

    # Use campaign-local time for scheduling so that campaigns configured in
    # a non-UTC timezone (e.g. Africa/Cairo) schedule their first email at the
    # correct local time.  The final scheduled_dt is converted to UTC before
    # being stored so the send job (which runs in UTC) can compare correctly.
    now = _campaign_now(campaign)
    today = now.date()
    if start_date is None:
        start_date = today
    current_date = next_business_date(start_date, sending_days, 0)
    if current_date < today:
        current_date = next_business_date(today, sending_days, 0)
    scheduled_dates: List[date] = []
    round_robin = campaign_lead_id % len(inboxes) if inboxes else 0

    log.info(
        "reserve_slots_for_lead: cl=%s campaign=%s tz=%s inboxes=%s sequences=%d start=%s last_sent=%d",
        campaign_lead_id, campaign.id, getattr(campaign, 'timezone', None) or 'server-local',
        [i[0] for i in inboxes], len(to_schedule), start_date, last_sent_sequence_index,
    )

    sending_start = campaign.sending_hours_start or "09:00"
    sending_end = campaign.sending_hours_end or "17:00"
    end_time = _parse_time(sending_end)

    # Start-day choice for new leads: the first unsent step decides (rule 6);
    # later steps pick their own day as they are placed.
    if last_sent_sequence_index == -1:
        max_lookahead_attempts = MAX_PLACEMENT_BUSINESS_DAYS
        original_start = current_date
        # Capacity only shrinks while a shared cache is in use, so days already
        # found full stay full and the next lead can start after them.
        resume_key = (
            "first_open", campaign.id, tuple(sorted(i[0] for i in inboxes)), original_start,
        )
        current_date, lookahead_attempts = (cache or {}).get(resume_key, (original_start, 0))

        while lookahead_attempts < max_lookahead_attempts:
            fit_found = False
            if locked_inbox_id is not None:
                fit_found = await _check_next_step_fits(
                    session, current_date, sequences, inboxes,
                    last_sent_sequence_index, cache
                )
            else:
                # Rotate starting inbox by campaign_lead_id so consecutive leads
                # are distributed round-robin across the available inboxes.
                start_idx = campaign_lead_id % len(inboxes)
                rotated = inboxes[start_idx:] + inboxes[:start_idx]
                for candidate in rotated:
                    if await _inbox_can_start_on(
                        session, candidate, current_date, sequences,
                        last_sent_sequence_index, campaign, now, cache
                    ):
                        locked_inbox_id = candidate[0]
                        inboxes = [candidate]
                        fit_found = True
                        # log.info(
                        #     "  -> Lookahead optimization: selected inbox %s for lead %s",
                        #     locked_inbox_id, lead_id
                        # )
                        break

            if fit_found:
                # if current_date != original_start:
                #     log.info(
                #         "  -> Lookahead optimization: moved start from %s to %s (all sequences will fit)",
                #         original_start, current_date
                #     )
                break
            
            # Try next business day
            current_date = next_business_date(current_date, sending_days, 1)
            lookahead_attempts += 1
        
        if cache is not None:
            cache[resume_key] = (current_date, lookahead_attempts)
        if lookahead_attempts >= max_lookahead_attempts:
            # log.warning(
            #     "  -> Lookahead optimization: could not find ideal start date after %d attempts; proceeding anyway",
            #     max_lookahead_attempts
            # )
            current_date = original_start  # Reset to original if we exhausted attempts

    for idx, seq in to_schedule:
        is_follow_up = (idx > 0)
        
        if is_follow_up:
            if scheduled_dates:
                prev_send_date = scheduled_dates[-1]
            elif last_sent_sequence_index >= 0 and start_date is not None:
                # Recalculation: reference the date the last email was actually sent
                prev_send_date = start_date
            else:
                prev_send_date = current_date
            wait_days = seq.wait_days_after_previous
            
            # Follow-ups MUST be scheduled exactly wait_days after the previous email
            # Do NOT use load balancing for follow-ups
            current_date = next_business_date(prev_send_date, sending_days, wait_days)
            # Never schedule in the past
            if current_date < today:
                current_date = next_business_date(today, sending_days, 0)
        else:
            # For the first sequence (idx == 0), start from current date (pack days to capacity)
            if current_date < today:
                current_date = next_business_date(today, sending_days, 0)

        safety = 0
        scheduled = False
        while safety < MAX_PLACEMENT_BUSINESS_DAYS:
            safety += 1
            candidate_inboxes = inboxes
            if locked_inbox_id is not None:
                candidate_inboxes = [i for i in inboxes if i[0] == locked_inbox_id]

            picked = await _pick_inbox_with_capacity(
                session,
                # Compute the date-specific warmup limit for each candidate inbox
                [(i[0], compute_effective_daily_limit(i[1], current_date)) for i in candidate_inboxes],
                current_date,
                round_robin,
                cache
            )
            
            # Follow-ups must not exceed inbox daily capacity.
            # If target date is full, leave this and remaining follow-ups unscheduled.
            if picked is None and is_follow_up:
                # Inbox is full on the ideal follow-up date; advance one business day
                # and retry rather than abandoning the remaining sequences entirely.
                log.warning(
                    "  -> seq=%d: inbox full on follow-up date %s; advancing to next business day",
                    idx, current_date
                )
                current_date += timedelta(days=1)
                while current_date.weekday() not in sending_days:
                    current_date += timedelta(days=1)
                continue
            
            if picked is not None:
                inbox_id, max_per_day = picked
                if locked_inbox_id is None:
                    # First successful assignment defines the lead's inbox for all future slots.
                    locked_inbox_id = inbox_id
                    log.info("Locked lead %s to inbox %s", lead_id, locked_inbox_id)
                # Get wait_minutes for this specific inbox
                wait_min = next(i[2] for i in inboxes if i[0] == inbox_id)
                pos = await next_available_slot_position(session, inbox_id, current_date, cache)

                scheduled_dt: datetime
                # local_send_minutes: the GRID minute (unjittered) stored in the
                # ("times", ...) conflict-detection cache.  Using the grid value
                # keeps _next_available_send_time_today accurate even after jitter
                # shifts the actual send time away from the grid point.
                local_send_minutes: int
                # jittered_local_dt: actual campaign-local datetime after jitter;
                # stored in the ("last_dt", ...) cache so subsequent slots chain
                # off the real previous send time rather than the grid anchor.
                jittered_local_dt: datetime

                inbox_obj = next(i[1] for i in inboxes if i[0] == inbox_id)
                last_dt_key = ("last_dt", inbox_id, current_date)
                last_actual_dt = cache.get(last_dt_key) if cache is not None else None
                end_boundary = datetime.combine(current_date, end_time)

                if current_date == today:
                    # Today: check if estimated grid time is in the past (campaign-local)
                    est_time = _estimated_send_time(sending_start, wait_min, pos)
                    if est_time <= now.time():
                        next_dt = await _next_available_send_time_today(
                            session, inbox_id, today,
                            sending_start, sending_end, wait_min, now,
                            cache, campaign=campaign,
                        )
                        if next_dt is not None:
                            # Chain from the last jittered send time to guarantee
                            # the minimum wait gap.  _next_available_send_time_today
                            # advances by one grid step per call, but if the previous
                            # slot was jittered forward the gap between them would
                            # shrink below wait_min.  Taking max(grid, last+wait_min)
                            # mirrors the "future day" chaining logic that works correctly.
                            if last_actual_dt is not None:
                                chained_dt = last_actual_dt + timedelta(minutes=wait_min)
                                base_local_dt = max(next_dt, chained_dt)
                            else:
                                base_local_dt = next_dt
                            # If chaining pushed us past the sending window, move to
                            # the next business day just like the overflow cases below.
                            if base_local_dt > end_boundary:
                                log.info(
                                    "  -> seq=%d: chained base %s past window end %s; moving to next day",
                                    idx, base_local_dt.strftime("%H:%M:%S"), end_time.strftime("%H:%M"),
                                )
                                current_date += timedelta(days=1)
                                while current_date.weekday() not in sending_days:
                                    current_date += timedelta(days=1)
                                continue
                            # Apply jitter to the (possibly chained) base; guard against window overflow.
                            jittered_local_dt = _apply_jitter(base_local_dt, inbox_obj)
                            if jittered_local_dt > end_boundary:
                                jittered_local_dt = base_local_dt
                            scheduled_dt = _to_utc_naive(jittered_local_dt, campaign)
                            # Conflict detection uses the grid minute, not the chained/jittered minute.
                            local_send_minutes = next_dt.hour * 60 + next_dt.minute
                            log.info(
                                "  -> using next slot today for seq=%d: grid=%s base=%s campaign-local (now %s)",
                                idx, next_dt.strftime("%H:%M"), base_local_dt.strftime("%H:%M:%S"), now.strftime("%H:%M"),
                            )
                        else:
                            # No slot left today (window ended or every grid point is taken).
                            # Move to the next business day for ALL sequence types — stacking
                            # emails at end_time violates the inbox rate-limit and causes a pile-up.
                            log.info(
                                "  -> no slot left today for seq=%d (window ended/full); moving to next day",
                                idx,
                            )
                            current_date += timedelta(days=1)
                            while current_date.weekday() not in sending_days:
                                current_date += timedelta(days=1)
                            continue
                    else:
                        # Grid time is still in the future — chain from the last jittered slot
                        # so the actual gap between consecutive emails stays >= wait_min.
                        base_local_dt = (
                            last_actual_dt + timedelta(minutes=wait_min)
                            if last_actual_dt is not None
                            else datetime.combine(current_date, est_time)
                        )
                        if base_local_dt.time() > end_time:
                            current_date += timedelta(days=1)
                            while current_date.weekday() not in sending_days:
                                current_date += timedelta(days=1)
                            continue
                        jittered_local_dt = _apply_jitter(base_local_dt, inbox_obj)
                        if jittered_local_dt > end_boundary:
                            jittered_local_dt = base_local_dt
                        scheduled_dt = _to_utc_naive(jittered_local_dt, campaign)
                        local_send_minutes = est_time.hour * 60 + est_time.minute
                else:
                    # Future day — chain from last jittered slot or fall back to grid.
                    est_t = _estimated_send_time(sending_start, wait_min, pos)
                    base_local_dt = (
                        last_actual_dt + timedelta(minutes=wait_min)
                        if last_actual_dt is not None
                        else datetime.combine(current_date, est_t)
                    )
                    if base_local_dt.time() > end_time:
                        log.info(
                            "  -> seq=%d pos=%d base would send at %s (past %s); moving to next day",
                            idx, pos, base_local_dt.strftime("%H:%M"), end_time.strftime("%H:%M"),
                        )
                        current_date += timedelta(days=1)
                        while current_date.weekday() not in sending_days:
                            current_date += timedelta(days=1)
                        continue
                    jittered_local_dt = _apply_jitter(base_local_dt, inbox_obj)
                    if jittered_local_dt > end_boundary:
                        jittered_local_dt = base_local_dt
                    scheduled_dt = _to_utc_naive(jittered_local_dt, campaign)
                    local_send_minutes = est_t.hour * 60 + est_t.minute

                # Bounded horizon (v2): placement is still evaluated in full,
                # but slots past horizon_end are not materialised.
                emit_slot = horizon_end is None or current_date <= horizon_end
                if emit_slot:
                    slot = QueueSlot(
                        campaign_lead_id=campaign_lead_id,
                        inbox_id=inbox_id,
                        sequence_index=idx,
                        scheduled_date=scheduled_dt,
                        position_in_day=pos,
                    )
                    session.add(slot)
                    # Update caches immediately (count + scheduled times).
                    # Always store campaign-local minutes in the time cache so that
                    # _next_available_send_time_today can detect conflicts for
                    # subsequent leads before the session is flushed.
                    if cache is not None:
                        cache_key = (inbox_id, current_date)
                        cache[cache_key] = cache.get(cache_key, pos - 1) + 1
                        time_key = ("times", inbox_id, current_date)
                        if time_key not in cache:
                            cache[time_key] = set()
                        cache[time_key].add(local_send_minutes)
                        # Store jittered local datetime so subsequent slots in this
                        # bulk run chain off the real previous send time, not the grid.
                        cache[("last_dt", inbox_id, current_date)] = jittered_local_dt
                    else:
                        # Without cache, must flush for subsequent queries to see this slot
                        await session.flush()
                # log.info(
                #     "  -> slot created: seq=%d date=%s inbox=%d pos=%d local=%s utc=%s",
                #     idx, current_date, inbox_id, pos,
                #     _estimated_send_time(sending_start, wait_min, pos).strftime("%H:%M"),
                #     scheduled_dt.strftime("%H:%M"),
                # )
                scheduled_dates.append(current_date)
                # Update round-robin index
                inbox_tuple = next(i for i in inboxes if i[0] == inbox_id)
                round_robin = (inboxes.index(inbox_tuple) + 1) % len(inboxes)
                scheduled = True
                break
            
            # Advance to next business day (for both first emails and follow-ups)
            current_date += timedelta(days=1)
            while current_date.weekday() not in sending_days:
                current_date += timedelta(days=1)

        if not scheduled:
            # A later step without this one would send into a thread that never
            # started, so the whole remaining sequence is abandoned.
            log.warning(
                "reserve_slots_for_lead: safety limit exhausted for cl=%s seq=%d date=%s; "
                "remaining steps skipped — verify campaign sending_days configuration",
                campaign_lead_id, idx, current_date,
            )
            break

    log.info("reserve_slots_for_lead: done, created %d slots", len(scheduled_dates))


def _filter_inboxes_for_lead_provider(
    inboxes: List[Tuple],
    lead_provider: Optional[str],
    match_enabled: bool,
) -> List[Tuple]:
    """Filter campaign inboxes to those matching the lead's email provider.

    When ``match_enabled`` is True and the lead has a recognised provider
    (e.g. "Google Workspace" → "gmail", "Office 365" → "office365"), only
    inboxes with a matching ``provider`` field are returned.  Falls back to
    the full inbox list when no matching inbox is available, ensuring every
    lead gets scheduled even if the provider split isn't perfect.
    """
    if not match_enabled or not lead_provider:
        return inboxes
    from app.email_provider import get_inbox_provider_for_lead
    required = get_inbox_provider_for_lead(lead_provider)
    if not required:
        return inboxes  # Unknown/unsupported provider — no filtering
    # inboxes tuple: (inbox_id, inbox_obj, wait_minutes_between)
    filtered = [i for i in inboxes if getattr(i[1], "provider", None) == required]
    return filtered if filtered else inboxes  # Fallback to all if none match


async def _get_asap_ready_sequences_for_leads(
    session: AsyncSession,
    campaign_id: int,
    campaign_leads: list[CampaignLead],
    sequences: list[Sequence],
    last_sent_by_lead: Optional[dict] = None,
) -> dict[int, list[Sequence]]:
    """For ASAP mode, return the leading steps each lead is ready for.

    The list stops at the first unsent personalized step without a
    CustomEmailOverride; fallback content does NOT count, it is a writing aid.
    Later steps wait for it: a slot's sequence_index is the list index, so
    dropping a step from the middle would send the wrong step.
    """
    from app.models import CustomEmailOverride

    pers_seqs = [s for s in sequences if getattr(s, "sequence_type", "standard") == "personalized"]
    if not pers_seqs:
        return {cl.id: sequences for cl in campaign_leads}

    pers_seq_ids = {s.id for s in pers_seqs}
    cl_ids = [cl.id for cl in campaign_leads]

    override_map: dict[int, set[int]] = {}
    for _chunk in _chunked(cl_ids, IN_CLAUSE_CHUNK_SIZE):
        ov_result = await session.execute(
            select(CustomEmailOverride.campaign_lead_id, CustomEmailOverride.sequence_id)
            .where(
                CustomEmailOverride.campaign_lead_id.in_(_chunk),
                CustomEmailOverride.sequence_id.in_(pers_seq_ids),
            )
        )
        for clid, sid in ov_result.all():
            override_map.setdefault(clid, set()).add(sid)

    result: dict[int, list[Sequence]] = {}
    for cl in campaign_leads:
        last_sent = (last_sent_by_lead or {}).get(cl.lead_id, -1)
        written = override_map.get(cl.id, set())
        ready = len(sequences)
        for index, seq in enumerate(sequences):
            if index > last_sent and seq.id in pers_seq_ids and seq.id not in written:
                ready = index
                break
        result[cl.id] = sequences[:ready]

    return result


async def _fetch_campaign_scheduling_data(
    session: AsyncSession, campaign_id: int
) -> Optional[Tuple[Campaign, List[Tuple[int, int, int]], List[Sequence]]]:
    """
    Fetch campaign, inboxes, and sequences for scheduling.
    Returns (campaign, inboxes, sequences) or None if campaign not found.
    inboxes: [(inbox_id, max_emails_per_day, wait_minutes_between), ...]
    """
    result = await session.execute(select(Campaign).where(Campaign.id == campaign_id))
    campaign = result.scalar_one_or_none()
    if not campaign:
        log.error("_fetch_campaign_scheduling_data: campaign %s not found", campaign_id)
        return None

    result = await session.execute(
        select(CampaignInbox, Inbox)
        .join(Inbox, CampaignInbox.inbox_id == Inbox.id)
        .where(
            CampaignInbox.campaign_id == campaign_id,
            Inbox.paused == False,  # noqa: E712
        )
        .order_by(CampaignInbox.position, CampaignInbox.inbox_id)
    )
    rows = result.all()
    # Store the full inbox object at index 1 so callers can compute the
    # date-specific warmup limit via compute_effective_daily_limit(inbox_obj, date).
    inboxes = [(row[1].id, row[1], row[1].wait_minutes_between) for row in rows]

    result = await session.execute(
        select(Sequence).where(Sequence.campaign_id == campaign_id).order_by(Sequence.position)
    )
    sequences = list(result.scalars().all())

    return (campaign, inboxes, sequences)




async def _batch_preferred_inboxes(
    session: AsyncSession,
    campaign_leads: list,
    available_inbox_ids: List[int],
) -> dict:
    """Batch inbox-persistence lookup → {cl.id: inbox_id} (no per-lead N+1).

    Preferred inbox = most recent sent email inbox for the (lead, campaign),
    falling back to the lead's first existing queue-slot inbox; only inboxes in
    ``available_inbox_ids`` are returned.  Sent email outranks a pending slot.
    """
    cl_ids = [cl.id for cl in campaign_leads]
    lead_ids = [cl.lead_id for cl in campaign_leads]
    if not cl_ids:
        return {}
    campaign_id = campaign_leads[0].campaign_id

    pref_log: dict = {}
    for chunk in _chunked(lead_ids, IN_CLAUSE_CHUNK_SIZE):
        rn = (
            func.row_number()
            .over(
                partition_by=EmailLog.lead_id,
                order_by=(EmailLog.sent_at.desc(), EmailLog.id.desc()),
            )
            .label("rn")
        )
        newest = (
            select(EmailLog.lead_id, EmailLog.inbox_id, rn)
            .where(
                EmailLog.lead_id.in_(chunk),
                EmailLog.campaign_id == campaign_id,
                EmailLog.inbox_id.isnot(None),
            )
            .subquery()
        )
        rows = await session.execute(
            select(newest.c.lead_id, newest.c.inbox_id).where(newest.c.rn == 1)
        )
        for r in rows.all():
            pref_log[r.lead_id] = r.inbox_id

    pref_slot: dict = {}
    for chunk in _chunked(cl_ids, IN_CLAUSE_CHUNK_SIZE):
        rn = (
            func.row_number()
            .over(
                partition_by=QueueSlot.campaign_lead_id,
                order_by=(QueueSlot.sequence_index.asc(), QueueSlot.id.asc()),
            )
            .label("rn")
        )
        first = (
            select(QueueSlot.campaign_lead_id, QueueSlot.inbox_id, rn)
            .where(QueueSlot.campaign_lead_id.in_(chunk))
            .subquery()
        )
        rows = await session.execute(
            select(first.c.campaign_lead_id, first.c.inbox_id).where(first.c.rn == 1)
        )
        for r in rows.all():
            pref_slot[r.campaign_lead_id] = r.inbox_id

    avail = set(available_inbox_ids)
    result: dict = {}
    for cl in campaign_leads:
        ibx = pref_log.get(cl.lead_id)
        if ibx is None or ibx not in avail:
            ibx = pref_slot.get(cl.id)
        if ibx is not None and ibx in avail:
            result[cl.id] = ibx
    return result


async def reserve_slots_for_new_leads_bulk(
    session: AsyncSession,
    campaign_lead_ids: List[int],
    campaign_id: int,
    start_date: Optional[date] = None,
) -> None:
    """
    Efficiently schedule queue slots for a batch of newly enrolled leads.

    Unlike calling individual scheduling in a loop, this function:
      1. Fetches campaign/inbox/sequence data exactly once.
      2. Pre-seeds a shared slot cache from existing QueueSlot rows (one query).
      3. Iterates all new campaign_leads sharing that single cache.
      4. Flushes once at the very end.

    This gives the same DB efficiency as the recalculation routines but scoped
    only to the freshly-enrolled leads.  Passing a single ID is also supported.

    Enrollments that would never be sent (verification, interest, enrollment
    status, ``sending_paused``, ``stop_on_reply`` with an existing reply, etc.)
    are filtered out so the queue stays aligned with the send job.
    """
    if not campaign_lead_ids:
        return

    log.info(
        "reserve_slots_for_new_leads_bulk: campaign=%s leads=%d",
        campaign_id, len(campaign_lead_ids),
    )

    # ── Step 1: fetch campaign / inboxes / sequences once ────────────────────
    data = await _fetch_campaign_scheduling_data(session, campaign_id)
    if not data:
        return
    campaign, inboxes, sequences = data

    if getattr(campaign, "paused", False):
        log.info(
            "reserve_slots_for_new_leads_bulk: campaign %s is paused — skipping slot creation",
            campaign_id,
        )
        return

    if not inboxes:
        log.warning("reserve_slots_for_new_leads_bulk: no inboxes for campaign %s", campaign_id)
        return
    if not sequences:
        log.warning("reserve_slots_for_new_leads_bulk: no sequences for campaign %s — no slots created", campaign_id)
        return

    # ── Step 2: fetch CampaignLead rows schedulable under the same rules as
    #     ``recalculate_all_campaigns`` / the send job ───────────────────────
    _elig = campaign_lead_schedule_eligibility_clause()
    campaign_leads = []
    for _chunk in _chunked(campaign_lead_ids, IN_CLAUSE_CHUNK_SIZE):
        cl_result = await session.execute(
            select(CampaignLead)
            .join(Lead, CampaignLead.lead_id == Lead.id)
            .join(Campaign, Campaign.id == CampaignLead.campaign_id)
            .where(CampaignLead.id.in_(_chunk), _elig)
        )
        campaign_leads.extend(cl_result.scalars().all())

    if not campaign_leads:
        log.warning(
            "reserve_slots_for_new_leads_bulk: no schedulable CampaignLead rows for ids %s",
            campaign_lead_ids,
        )
        return
    if len(campaign_leads) < len(campaign_lead_ids):
        log.info(
            "reserve_slots_for_new_leads_bulk: skipped %d non-schedulable enrollment(s)",
            len(campaign_lead_ids) - len(campaign_leads),
        )

    # ── Step 3: pre-seed cache (bounded inbox set + window, SQL-aggregated) ──
    inbox_ids = [i[0] for i in inboxes]
    horizon_end = await queue_horizon_end(session, campaign)
    slot_cache: dict = await _preseed_slot_cache(
        session, inbox_ids, campaign, horizon_end=horizon_end
    )
    slot_cache[("_preseeded",)] = True  # signal: missing keys mean 0
    log.info(
        "reserve_slots_for_new_leads_bulk: pre-seeded cache with %d date entries",
        sum(1 for k in slot_cache if isinstance(k, tuple) and len(k) == 2 and isinstance(k[0], int)),
    )

    # ── Step 4: schedule each lead sharing the same cache ────────────────────
    # Fetch lead providers if provider matching is enabled
    match_provider = getattr(campaign, "match_lead_provider", False)
    lead_providers: dict[int, Optional[str]] = {}
    if match_provider:
        lead_ids_list = [cl.lead_id for cl in campaign_leads]
        if lead_ids_list:
            for _chunk in _chunked(lead_ids_list, IN_CLAUSE_CHUNK_SIZE):
                prov_result = await session.execute(
                    select(Lead.id, Lead.provider).where(Lead.id.in_(_chunk))
                )
                for row in prov_result.all():
                    lead_providers[row.id] = row.provider

    base_start = start_date or time_provider.today()
    is_asap = getattr(campaign, 'custom_sequence_mode', 'wait_for_all') == "asap"
    asap_sequences_by_lead = {}
    if is_asap:
        asap_sequences_by_lead = await _get_asap_ready_sequences_for_leads(
            session, campaign_id, campaign_leads, sequences
        )

    # Batch inbox-persistence lookup (kills the per-lead N+1 in the placement loop).
    preferred_inbox_by_cl = await _batch_preferred_inboxes(session, campaign_leads, [i[0] for i in inboxes])

    for cl in campaign_leads:
        effective_inboxes = _filter_inboxes_for_lead_provider(
            inboxes, lead_providers.get(cl.lead_id), match_provider
        )
        lead_sequences = asap_sequences_by_lead.get(cl.id, sequences) if is_asap else sequences
        preferred = preferred_inbox_by_cl.get(cl.id)
        if preferred is not None and effective_inboxes is not inboxes:
            if preferred not in {i[0] for i in effective_inboxes}:
                preferred = None
        await reserve_slots_for_lead(
            session, cl.id, campaign, effective_inboxes, lead_sequences,
            lead_id=cl.lead_id,
            start_date=base_start,
            last_sent_sequence_index=-1,  # brand-new leads: schedule everything
            forced_inbox_id=preferred,
            cache=slot_cache,
            horizon_end=horizon_end,
            skip_inbox_persistence_lookup=True,
        )

    # ── Step 5: single flush ──────────────────────────────────────────────────
    await session.flush()
    log.info(
        "reserve_slots_for_new_leads_bulk: done for campaign %s (%d leads)",
        campaign_id, len(campaign_leads),
    )




def _minute_bucket_expr(session: AsyncSession, column):
    """Truncate a timestamp to the minute in SQL (dialect-portable)."""
    dialect = ""
    try:
        if session.bind is not None:
            dialect = session.bind.dialect.name
    except Exception:
        dialect = ""
    if dialect == "postgresql":
        return func.date_trunc("minute", column)
    if dialect == "sqlite":
        return func.strftime("%Y-%m-%d %H:%M:00", column)
    return column


def _coerce_minute_bucket(raw) -> Optional[datetime]:
    """Normalise a SQL minute bucket back to a naive datetime."""
    if raw is None:
        return None
    if isinstance(raw, datetime):
        return raw.replace(second=0, microsecond=0, tzinfo=None)
    try:
        return datetime.strptime(str(raw), "%Y-%m-%d %H:%M:%S").replace(second=0, microsecond=0)
    except ValueError:
        try:
            return datetime.strptime(str(raw), "%Y-%m-%d %H:%M").replace(second=0, microsecond=0)
        except ValueError:
            return None


async def _preseed_slot_cache(
    session: AsyncSession,
    inbox_ids: List[int],
    campaign: Campaign,
    horizon_end: Optional[date] = None,
) -> dict:
    """Inbox capacity cache from future slots plus today's already-sent email.

    Bounded: only the inboxes in *inbox_ids* are read, only
    ``[today, today + horizon]`` (``horizon_end`` when given), and rows are
    aggregated per day/minute in SQL.  Memory stays proportional to the send
    grid, not to pending-slot count; a one-lead edit never reads the whole
    table.
    """
    slot_cache: dict = {}
    if not inbox_ids:
        slot_cache[("_preseeded",)] = True
        return slot_cache

    mode = await _scheduler_mode(session)
    _today_local = _campaign_now(campaign).date()
    end_date = horizon_end or _preseed_window_end(mode, campaign, _today_local)
    window_start_utc = _utc_bounds_for_campaign_day(_today_local, campaign)[0]
    window_end_utc = _utc_bounds_for_campaign_day(end_date, campaign)[1]

    _preseed_tz = _get_tz(getattr(campaign, "timezone", None))
    bucket = _minute_bucket_expr(session, QueueSlot.scheduled_date).label("bucket")

    # Aggregate counts per inbox + minute in SQL; track per-bucket max for chaining.
    for chunk in _chunked(inbox_ids, IN_CLAUSE_CHUNK_SIZE):
        preseed_result = await session.execute(
            select(
                QueueSlot.inbox_id,
                bucket,
                func.count(QueueSlot.id).label("slot_count"),
                func.max(QueueSlot.scheduled_date).label("max_dt"),
            )
            .where(
                QueueSlot.inbox_id.in_(chunk),
                QueueSlot.scheduled_date >= window_start_utc,
                QueueSlot.scheduled_date < window_end_utc,
            )
            .group_by(QueueSlot.inbox_id, bucket)
        )
        for row in preseed_result.all():
            bucket_dt = _coerce_minute_bucket(row.bucket)
            if bucket_dt is None:
                continue
            if _preseed_tz and ZoneInfo:
                dt_local = bucket_dt.replace(tzinfo=ZoneInfo("UTC")).astimezone(_preseed_tz).replace(tzinfo=None)
            else:
                dt_local = bucket_dt
            count_key = (row.inbox_id, dt_local.date())
            slot_cache[count_key] = slot_cache.get(count_key, 0) + row.slot_count
            time_key = ("times", row.inbox_id, dt_local.date())
            if time_key not in slot_cache:
                slot_cache[time_key] = set()
            slot_cache[time_key].add(dt_local.hour * 60 + dt_local.minute)
            max_dt_raw = row.max_dt
            if isinstance(max_dt_raw, datetime):
                max_dt = max_dt_raw.replace(tzinfo=None)
            else:
                max_dt = bucket_dt
            if _preseed_tz and ZoneInfo and isinstance(max_dt, datetime):
                max_dt_local = max_dt.replace(tzinfo=ZoneInfo("UTC")).astimezone(_preseed_tz).replace(tzinfo=None)
            else:
                max_dt_local = max_dt
            last_dt_key = ("last_dt", row.inbox_id, dt_local.date())
            if last_dt_key not in slot_cache or max_dt_local > slot_cache[last_dt_key]:
                slot_cache[last_dt_key] = max_dt_local

    for chunk in _chunked(inbox_ids, IN_CLAUSE_CHUNK_SIZE):
        today_sent_result = await session.execute(
            select(EmailLog.inbox_id, func.count(EmailLog.id).label("sent_count"))
            .where(
                EmailLog.inbox_id.in_(chunk),
                EmailLog.sent_at >= window_start_utc,
            )
            .group_by(EmailLog.inbox_id)
        )
        for row in today_sent_result.all():
            count_key = (row.inbox_id, _today_local)
            slot_cache[count_key] = slot_cache.get(count_key, 0) + row.sent_count

    slot_cache[("_preseeded",)] = True
    return slot_cache


async def _recalculate_queue_for_campaign_leads(
    session: AsyncSession,
    campaign: Campaign,
    inboxes: List[Tuple[int, int, int]],
    sequences: List[Sequence],
    campaign_leads: List[CampaignLead],
    *,
    log_prefix: str,
    slot_cache: Optional[dict] = None,
    horizon_end: Optional[date] = None,
) -> None:
    """Recalculate queue for a specific set of campaign leads in one campaign."""
    campaign_id = campaign.id
    mode = await _scheduler_mode(session)

    # Re-check eligibility at scheduling time: ineligible enrollments get
    # their slots cleared and nothing reserved.
    if campaign_leads:
        _ids = [cl.id for cl in campaign_leads]
        _elig = campaign_lead_schedule_eligibility_clause()
        eligible_ids: set = set()
        for _chunk in _chunked(_ids, IN_CLAUSE_CHUNK_SIZE):
            _res = await session.execute(
                select(CampaignLead.id)
                .join(Lead, CampaignLead.lead_id == Lead.id)
                .join(Campaign, Campaign.id == CampaignLead.campaign_id)
                .where(CampaignLead.id.in_(_chunk), _elig)
            )
            eligible_ids.update(_res.scalars().all())
        ineligible_ids = [cid for cid in _ids if cid not in eligible_ids]
        if ineligible_ids:
            for _chunk in _chunked(ineligible_ids, IN_CLAUSE_CHUNK_SIZE):
                await session.execute(delete(QueueSlot).where(QueueSlot.campaign_lead_id.in_(_chunk)))
            await session.flush()
        campaign_leads = [cl for cl in campaign_leads if cl.id in eligible_ids]

    # If the campaign is paused we should simply clear any existing slots for the
    # provided leads and skip reservation completely.  The send job ignores paused
    # campaigns, but holding onto slots would block capacity when the campaign is
    # resumed later.  Whoever toggles the pause state is responsible for
    # invoking a recalculation (routes now do this).
    if getattr(campaign, "paused", False):
        cl_ids = [cl.id for cl in campaign_leads]
        if cl_ids:
            for _chunk in _chunked(cl_ids, IN_CLAUSE_CHUNK_SIZE):
                await session.execute(
                    delete(QueueSlot).where(QueueSlot.campaign_lead_id.in_(_chunk))
                )
            await session.flush()
            log.info("%s: campaign %s paused; cleared slots for %d leads",
                     log_prefix, campaign_id, len(cl_ids))
        else:
            log.info("%s: campaign %s paused; no leads to clear", log_prefix, campaign_id)
        return

    if not inboxes:
        log.warning("%s: no inboxes for campaign %s", log_prefix, campaign_id)
        return

    if not campaign_leads:
        log.info("%s: no leads in campaign %s", log_prefix, campaign_id)
        return

    # ============================================================================
    # BULK QUERY OPTIMIZATION: Fetch all lead metadata upfront (eliminates N+1)
    # ============================================================================

    lead_ids = [cl.lead_id for cl in campaign_leads]

    # Query 1: Get max sequence_index and corresponding sent_at per lead
    last_sent_by_lead = {}  # lead_id -> max_sequence_index
    last_sent_date_by_lead = {}  # lead_id -> sent_at.date()
    for _chunk in _chunked(lead_ids, IN_CLAUSE_CHUNK_SIZE):
        email_log_query = await session.execute(
            select(
                EmailLog.lead_id,
                func.max(EmailLog.sequence_index).label('max_seq'),
                func.max(EmailLog.sent_at).label('last_sent_at')
            )
            .where(
                EmailLog.lead_id.in_(_chunk),
                EmailLog.campaign_id == campaign_id,
            )
            .group_by(EmailLog.lead_id)
        )
        for row in email_log_query.all():
            last_sent_by_lead[row.lead_id] = row.max_seq if row.max_seq is not None else -1
            if row.last_sent_at:
                last_sent_date_by_lead[row.lead_id] = _utc_to_campaign_date(row.last_sent_at, campaign)

    # Query 2: Get preferred inbox from EmailLog (most recent sent email per lead)
    preferred_inbox_from_log = {}  # lead_id -> inbox_id
    for _chunk in _chunked(lead_ids, IN_CLAUSE_CHUNK_SIZE):
        preferred_inbox_query = await session.execute(
            select(EmailLog.lead_id, EmailLog.inbox_id)
            .where(
                EmailLog.lead_id.in_(_chunk),
                EmailLog.campaign_id == campaign_id,
                EmailLog.inbox_id.isnot(None),
            )
            .distinct(EmailLog.lead_id)
            .order_by(EmailLog.lead_id, EmailLog.sent_at.desc())
        )
        for row in preferred_inbox_query.all():
            preferred_inbox_from_log[row.lead_id] = row.inbox_id

    # Query 3: Get preferred inbox from QueueSlot (for leads without sent emails)
    cl_ids = [cl.id for cl in campaign_leads]
    preferred_inbox_from_slot = {}  # cl.id -> inbox_id
    for _chunk in _chunked(cl_ids, IN_CLAUSE_CHUNK_SIZE):
        preferred_inbox_from_slot_query = await session.execute(
            select(QueueSlot.campaign_lead_id, QueueSlot.inbox_id)
            .where(QueueSlot.campaign_lead_id.in_(_chunk))
            .distinct(QueueSlot.campaign_lead_id)
            .order_by(QueueSlot.campaign_lead_id, QueueSlot.sequence_index.asc())
        )
        for row in preferred_inbox_from_slot_query.all():
            preferred_inbox_from_slot[row.campaign_lead_id] = row.inbox_id

    # Query 4: Lead providers (for provider-matched sending)
    match_provider = getattr(campaign, "match_lead_provider", False)
    lead_providers: dict[int, Optional[str]] = {}
    if match_provider and lead_ids:
        for _chunk in _chunked(lead_ids, IN_CLAUSE_CHUNK_SIZE):
            prov_result = await session.execute(
                select(Lead.id, Lead.provider).where(Lead.id.in_(_chunk))
            )
            for row in prov_result.all():
                lead_providers[row.id] = row.provider

    # ============================================================================
    # END BULK QUERIES
    # ============================================================================

    # Sort leads: those with sent emails first (to prioritize follow-ups), then new leads
    # This ensures follow-ups get their target dates before new leads fill capacity
    partially_sent_leads = [cl for cl in campaign_leads if cl.lead_id in last_sent_by_lead]
    new_leads = [cl for cl in campaign_leads if cl.lead_id not in last_sent_by_lead]

    # Process in priority order: partially-sent first, then new
    ordered_leads = partially_sent_leads + new_leads
    log.info(
        "%s: %d leads (%d partially-sent, %d new), %d sequences, %d inboxes",
        log_prefix,
        len(ordered_leads), len(partially_sent_leads), len(new_leads), len(sequences), len(inboxes)
    )

    available_inbox_ids = [inbox[0] for inbox in inboxes]
    inbox_ids = [i[0] for i in inboxes]

    # ========================================================================
    # PHASE 1: BULK DELETE old queue slots (single flush instead of N flushes)
    # ========================================================================
    total_deleted = 0

    # New leads: delete ALL their queue slots in one query
    new_lead_cl_ids = [cl.id for cl in new_leads]
    if new_lead_cl_ids:
        for _chunk in _chunked(new_lead_cl_ids, IN_CLAUSE_CHUNK_SIZE):
            del_result = await session.execute(
                delete(QueueSlot).where(QueueSlot.campaign_lead_id.in_(_chunk))
            )
            total_deleted += del_result.rowcount

    # Partially-sent leads: group by last_sent value for batch deletes
    by_last_sent: dict = {}
    for cl in partially_sent_leads:
        ls = last_sent_by_lead[cl.lead_id]
        by_last_sent.setdefault(ls, []).append(cl.id)

    for last_sent_val, cl_ids_batch in by_last_sent.items():
        for _chunk in _chunked(cl_ids_batch, IN_CLAUSE_CHUNK_SIZE):
            del_result = await session.execute(
                delete(QueueSlot).where(
                    QueueSlot.campaign_lead_id.in_(_chunk),
                    QueueSlot.sequence_index > last_sent_val,
                )
            )
            total_deleted += del_result.rowcount

    await session.flush()  # Single flush for all deletes
    log.info("%s: bulk-deleted %d old slots across %d leads", log_prefix, total_deleted, len(ordered_leads))

    # ========================================================================
    # PHASE 2: PRE-SEED CACHES (count + time, shared across chunks when given)
    # ========================================================================
    if slot_cache is None:
        # Callers may pass a UTC-based horizon a day past the campaign's own.
        window_end = _preseed_window_end(mode, campaign)
        slot_cache = await _preseed_slot_cache(
            session, inbox_ids, campaign,
            horizon_end=max(window_end, horizon_end or window_end),
        )
        log.info(
            "%s: pre-seeded cache with %d date entries",
            log_prefix,
            sum(1 for k in slot_cache if isinstance(k, tuple) and len(k) == 2 and isinstance(k[0], int)),
        )

    # ========================================================================
    # PHASE 3: RESERVE new slots for all leads (cache-only, zero DB queries)
    # ========================================================================
    if not sequences:
        log.info("%s: no sequences, nothing to reserve", log_prefix)
        log.info("%s: done for campaign %s", log_prefix, campaign_id)
        return

    # For ASAP mode, filter sequences per lead so only personalized sequences
    # with an override (or fallback) are scheduled.
    campaign_mode = getattr(campaign, 'custom_sequence_mode', 'wait_for_all')
    is_asap = campaign_mode == "asap"
    asap_sequences_by_lead: dict[int, list[Sequence]] = {}
    if is_asap:
        asap_sequences_by_lead = await _get_asap_ready_sequences_for_leads(
            session, campaign_id, ordered_leads, sequences, last_sent_by_lead
        )

    for cl in ordered_leads:
        last_sent = last_sent_by_lead.get(cl.lead_id, -1)

        # Determine preferred inbox from pre-fetched data
        preferred_inbox = None
        if cl.lead_id in preferred_inbox_from_log:
            ibx = preferred_inbox_from_log[cl.lead_id]
            if ibx in available_inbox_ids:
                preferred_inbox = ibx
        elif cl.id in preferred_inbox_from_slot:
            ibx = preferred_inbox_from_slot[cl.id]
            if ibx in available_inbox_ids:
                preferred_inbox = ibx

        start_date = last_sent_date_by_lead.get(cl.lead_id, _campaign_now(campaign).date())

        effective_inboxes = _filter_inboxes_for_lead_provider(
            inboxes, lead_providers.get(cl.lead_id), match_provider
        )
        # When provider filtering reduced the inbox set, the preferred inbox
        # from the history may no longer be in the filtered set — clear it so
        # reserve_slots_for_lead picks from the filtered candidates instead.
        if preferred_inbox is not None and effective_inboxes is not inboxes:
            effective_inbox_ids = {i[0] for i in effective_inboxes}
            if preferred_inbox not in effective_inbox_ids:
                preferred_inbox = None

        lead_sequences = asap_sequences_by_lead.get(cl.id, sequences) if is_asap else sequences
        await reserve_slots_for_lead(
            session, cl.id, campaign, effective_inboxes, lead_sequences,
            lead_id=cl.lead_id,
            start_date=start_date,
            last_sent_sequence_index=last_sent,
            forced_inbox_id=preferred_inbox,
            cache=slot_cache,
            horizon_end=horizon_end,
            skip_inbox_persistence_lookup=True,  # preferred inbox batch-loaded above
        )

    await session.flush()  # Single flush for all new slots
    log.info("%s: done for campaign %s", log_prefix, campaign_id)


async def recalculate_queue_after_sequence_change_for_leads(
    session: AsyncSession,
    campaign_lead_ids: List[int],
    horizon_end: Optional[date] = None,
) -> None:
    """
    Recalculate queue for an explicit list of campaign leads.

    Leads are processed in caller order.
    Adjacent leads with the same campaign_id are grouped together.
    This may result in multiple groups per campaign.
    """
    if not campaign_lead_ids:
        return

    log.info("recalculate_queue_for_leads: leads=%d", len(campaign_lead_ids))

    # Dedupe while preserving caller order
    unique_ids = list(dict.fromkeys(campaign_lead_ids))

    cl_by_id = {}  # cl.id -> CampaignLead
    for _chunk in _chunked(unique_ids, IN_CLAUSE_CHUNK_SIZE):
        cl_result = await session.execute(
            select(CampaignLead).where(CampaignLead.id.in_(_chunk))
        )
        for cl in cl_result.scalars().all():
            cl_by_id[cl.id] = cl

    ordered_campaign_leads = [
        cl_by_id[cl_id]
        for cl_id in unique_ids
        if cl_id in cl_by_id
    ]

    if not ordered_campaign_leads:
        log.warning("recalculate_queue_for_leads: no CampaignLead rows found")
        return

    missing_ids = [cl_id for cl_id in unique_ids if cl_id not in cl_by_id]
    if missing_ids:
        log.warning(
            "recalculate_queue_for_leads: %d campaign_lead ids not found",
            len(missing_ids),
        )

    # Group ONLY adjacent leads with the same campaign_id
    groups: list[tuple[int, list[CampaignLead]]] = []

    for cl in ordered_campaign_leads:
        if not groups or groups[-1][0] != cl.campaign_id:
            groups.append((cl.campaign_id, [cl]))
        else:
            groups[-1][1].append(cl)

    # Process each consecutive group independently
    for campaign_id, campaign_leads in groups:
        data = await _fetch_campaign_scheduling_data(session, campaign_id)
        if not data:
            continue

        campaign, inboxes, sequences = data
        await _recalculate_queue_for_campaign_leads(
            session,
            campaign=campaign,
            inboxes=inboxes,
            sequences=sequences,
            campaign_leads=campaign_leads,
            log_prefix="recalculate_queue_for_leads",
            horizon_end=horizon_end,
        )


async def recalculate_queue_round_robin(
    session: AsyncSession,
    campaign_lead_ids: List[int],
    batch_size: Optional[int] = None,
    horizon_end: Optional[date] = None,
) -> None:
    """Round-robin recalculation: distribute inbox capacity evenly across campaigns.

    Unlike the priority-based approach (which processes one campaign at a time
    and rebuilds a fresh cache for each), this function:

    1. Fetches all campaign data and builds ONE shared slot-count cache covering
       every inbox across every campaign.
    2. Calculates ``batch_size = total_daily_inbox_capacity // num_active_campaigns``
       (or uses the caller-supplied value) to determine how many leads from each
       campaign are scheduled before rotating to the next campaign.
    3. Interleaves lead scheduling in ``batch_size`` chunks per campaign, cycling
       through all campaigns (round-robin) until every lead is processed.  The
       shared cache persists across campaign switches so inbox load is visible to
       every reservation call — no cache invalidation occurs on rotation.
    4. Performs a single ``session.flush()`` at the very end.

    This ensures inbox capacity is spread evenly across campaigns and avoids the
    performance penalty of rebuilding the cache when switching campaigns.
    """
    if not campaign_lead_ids:
        return

    log.info("recalculate_queue_round_robin: %d campaign_lead ids", len(campaign_lead_ids))

    # Dedupe while preserving order
    unique_ids = list(dict.fromkeys(campaign_lead_ids))

    cl_by_id = {}  # cl.id -> CampaignLead
    for _chunk in _chunked(unique_ids, IN_CLAUSE_CHUNK_SIZE):
        cl_result = await session.execute(
            select(CampaignLead).where(CampaignLead.id.in_(_chunk))
        )
        for cl in cl_result.scalars().all():
            cl_by_id[cl.id] = cl
    ordered_cls = [cl_by_id[cl_id] for cl_id in unique_ids if cl_id in cl_by_id]

    if not ordered_cls:
        log.warning("recalculate_queue_round_robin: no CampaignLead rows found")
        return

    # Collect unique campaign IDs (preserving first-seen order from the caller)
    campaign_ids_ordered: List[int] = []
    for cl in ordered_cls:
        if cl.campaign_id not in campaign_ids_ordered:
            campaign_ids_ordered.append(cl.campaign_id)

    # Fetch scheduling data for all campaigns
    campaign_data: dict = {}  # campaign_id -> (campaign, inboxes, sequences)
    for cid in campaign_ids_ordered:
        data = await _fetch_campaign_scheduling_data(session, cid)
        if data:
            campaign_data[cid] = data

    active_campaign_ids = [cid for cid in campaign_ids_ordered if cid in campaign_data]
    if not active_campaign_ids:
        log.warning("recalculate_queue_round_robin: no valid campaign data found")
        return

    num_campaigns = len(active_campaign_ids)

    # Collect all unique inbox IDs across all active campaigns and total capacity
    all_inbox_ids: List[int] = []
    seen_inbox_ids: set = set()
    total_daily_capacity = 0
    for cid in active_campaign_ids:
        _, inboxes, _ = campaign_data[cid]
        for inbox_id, inbox_obj, _ in inboxes:
            if inbox_id not in seen_inbox_ids:
                seen_inbox_ids.add(inbox_id)
                all_inbox_ids.append(inbox_id)
                total_daily_capacity += compute_effective_daily_limit(inbox_obj)

    # Batch size: how many leads per campaign per rotation cycle
    if batch_size is None:
        batch_size = max(1, total_daily_capacity // num_campaigns)

    log.info(
        "recalculate_queue_round_robin: %d campaigns, %d unique inboxes, "
        "total_capacity=%d/day, batch_size=%d/campaign",
        num_campaigns, len(all_inbox_ids), total_daily_capacity, batch_size,
    )

    # Group leads by campaign (preserving per-campaign order)
    leads_by_campaign: dict = {cid: [] for cid in active_campaign_ids}
    for cl in ordered_cls:
        if cl.campaign_id in leads_by_campaign:
            leads_by_campaign[cl.campaign_id].append(cl)

    # ===========================================================================
    # PHASE 1: Pre-fetch email metadata for all campaigns' leads (bulk queries)
    # ===========================================================================
    last_sent_by_cl: dict = {}       # cl.id -> last_sent_sequence_index (int)
    last_sent_date_by_cl: dict = {}  # cl.id -> date of last sent email
    preferred_inbox_by_cl: dict = {} # cl.id -> preferred inbox_id
    lead_provider_by_lead_id: dict = {}  # lead_id -> provider string (for provider-matched filtering)

    for cid in active_campaign_ids:
        _, inboxes, _ = campaign_data[cid]
        cls_for_campaign = leads_by_campaign[cid]
        if not cls_for_campaign:
            continue

        lead_ids_c = [cl.lead_id for cl in cls_for_campaign]
        cl_ids_c = [cl.id for cl in cls_for_campaign]
        available_inbox_ids = [i[0] for i in inboxes]

        # Max sequence_index + last sent_at per lead
        lead_last_sent: dict = {}
        lead_last_date: dict = {}
        for _chunk in _chunked(lead_ids_c, IN_CLAUSE_CHUNK_SIZE):
            email_log_rows = await session.execute(
                select(
                    EmailLog.lead_id,
                    func.max(EmailLog.sequence_index).label("max_seq"),
                    func.max(EmailLog.sent_at).label("last_sent_at"),
                )
                .where(EmailLog.lead_id.in_(_chunk), EmailLog.campaign_id == cid)
                .group_by(EmailLog.lead_id)
            )
            for row in email_log_rows.all():
                lead_last_sent[row.lead_id] = row.max_seq if row.max_seq is not None else -1
                if row.last_sent_at:
                    lead_last_date[row.lead_id] = _utc_to_campaign_date(row.last_sent_at, campaign_data[cid][0])
        for cl in cls_for_campaign:
            last_sent_by_cl[cl.id] = lead_last_sent.get(cl.lead_id, -1)
            if cl.lead_id in lead_last_date:
                last_sent_date_by_cl[cl.id] = lead_last_date[cl.lead_id]

        # Preferred inbox from EmailLog (most recent sent email per lead)
        lead_pref_inbox = {}
        for _chunk in _chunked(lead_ids_c, IN_CLAUSE_CHUNK_SIZE):
            pref_log_rows = await session.execute(
                select(EmailLog.lead_id, EmailLog.inbox_id)
                .where(
                    EmailLog.lead_id.in_(_chunk),
                    EmailLog.campaign_id == cid,
                    EmailLog.inbox_id.isnot(None),
                )
                .distinct(EmailLog.lead_id)
                .order_by(EmailLog.lead_id, EmailLog.sent_at.desc())
            )
            for r in pref_log_rows.all():
                lead_pref_inbox[r.lead_id] = r.inbox_id

        # Preferred inbox from QueueSlot (fallback for uncontacted leads)
        cl_pref_inbox = {}
        for _chunk in _chunked(cl_ids_c, IN_CLAUSE_CHUNK_SIZE):
            pref_slot_rows = await session.execute(
                select(QueueSlot.campaign_lead_id, QueueSlot.inbox_id)
                .where(QueueSlot.campaign_lead_id.in_(_chunk))
                .distinct(QueueSlot.campaign_lead_id)
                .order_by(QueueSlot.campaign_lead_id, QueueSlot.sequence_index.asc())
            )
            for r in pref_slot_rows.all():
                cl_pref_inbox[r.campaign_lead_id] = r.inbox_id

        for cl in cls_for_campaign:
            pref = None
            if cl.lead_id in lead_pref_inbox:
                ibx = lead_pref_inbox[cl.lead_id]
                if ibx in available_inbox_ids:
                    pref = ibx
            elif cl.id in cl_pref_inbox:
                ibx = cl_pref_inbox[cl.id]
                if ibx in available_inbox_ids:
                    pref = ibx
            if pref is not None:
                preferred_inbox_by_cl[cl.id] = pref

        # Collect lead providers so phase 4 can apply provider-matched inbox filtering.
        campaign_c_obj, _, _ = campaign_data[cid]
        if getattr(campaign_c_obj, "match_lead_provider", False) and lead_ids_c:
            for _chunk in _chunked(lead_ids_c, IN_CLAUSE_CHUNK_SIZE):
                prov_rows = await session.execute(
                    select(Lead.id, Lead.provider).where(Lead.id.in_(_chunk))
                )
                for r in prov_rows.all():
                    lead_provider_by_lead_id[r.id] = r.provider

    # ===========================================================================
    # PHASE 2: Bulk delete old queue slots for ALL campaigns
    # ===========================================================================
    total_deleted = 0
    for cid in active_campaign_ids:
        cls_for_campaign = leads_by_campaign[cid]
        if not cls_for_campaign:
            continue

        brand_new = [cl for cl in cls_for_campaign if last_sent_by_cl.get(cl.id, -1) < 0]
        partially_sent = [cl for cl in cls_for_campaign if last_sent_by_cl.get(cl.id, -1) >= 0]

        if brand_new:
            for _chunk in _chunked([cl.id for cl in brand_new], IN_CLAUSE_CHUNK_SIZE):
                del_r = await session.execute(
                    delete(QueueSlot).where(QueueSlot.campaign_lead_id.in_(_chunk))
                )
                total_deleted += del_r.rowcount

        by_last_sent: dict = {}
        for cl in partially_sent:
            ls = last_sent_by_cl[cl.id]
            by_last_sent.setdefault(ls, []).append(cl.id)
        for last_sent_val, cl_ids_batch in by_last_sent.items():
            for _chunk in _chunked(cl_ids_batch, IN_CLAUSE_CHUNK_SIZE):
                del_r = await session.execute(
                    delete(QueueSlot).where(
                        QueueSlot.campaign_lead_id.in_(_chunk),
                        QueueSlot.sequence_index > last_sent_val,
                    )
                )
                total_deleted += del_r.rowcount

    await session.flush()
    log.info("recalculate_queue_round_robin: bulk-deleted %d old slots", total_deleted)

    # ===========================================================================
    # PHASE 3: Build ONE shared cache covering ALL inboxes from ALL campaigns
    # ===========================================================================
    shared_cache: dict = {}

    # Build inbox → campaign timezone mapping so stored UTC slot times are converted
    # to campaign-local minutes — consistent with what reserve_slots_for_lead writes.
    # Without this, timezone-aware campaigns compare local minutes against UTC minutes,
    # causing false "no conflict" results and potential inbox double-booking.
    inbox_to_tz: dict = {}
    inbox_to_campaign: dict = {}
    for cid in active_campaign_ids:
        campaign_c, inboxes_c, _ = campaign_data[cid]
        _tz = _get_tz(getattr(campaign_c, "timezone", None))
        for inbox_id_c, _, _ in inboxes_c:
            if inbox_id_c not in inbox_to_tz:
                inbox_to_tz[inbox_id_c] = _tz
                inbox_to_campaign[inbox_id_c] = cid

    horizon_end_rr = horizon_end
    _window_end_rr = horizon_end_rr or (time_provider.today() + timedelta(days=LEGACY_QUEUE_HORIZON_DAYS))
    if all_inbox_ids:
      for _chunk in _chunked(all_inbox_ids, IN_CLAUSE_CHUNK_SIZE):
        preseed_result = await session.execute(
            select(QueueSlot.inbox_id, QueueSlot.scheduled_date)
            .where(
                QueueSlot.inbox_id.in_(_chunk),
                # A day wider on each side: rows are bucketed by campaign-local day.
                QueueSlot.scheduled_date >= datetime.combine(time_provider.today() - timedelta(days=1), time(0, 0)),
                QueueSlot.scheduled_date < datetime.combine(_window_end_rr + timedelta(days=2), time(0, 0)),
            )
        )
        for row in preseed_result.all():
            dt = row.scheduled_date
            _tz = inbox_to_tz.get(row.inbox_id)
            if _tz and ZoneInfo:
                dt_local = dt.replace(tzinfo=ZoneInfo("UTC")).astimezone(_tz).replace(tzinfo=None)
            else:
                dt_local = dt
            day = dt_local.date() if isinstance(dt_local, datetime) else dt_local
            count_key = (row.inbox_id, day)
            shared_cache[count_key] = shared_cache.get(count_key, 0) + 1
            time_key = ("times", row.inbox_id, day)
            if time_key not in shared_cache:
                shared_cache[time_key] = set()
            shared_cache[time_key].add(dt_local.hour * 60 + dt_local.minute)
            # Track the latest actual datetime per inbox/day so new slots chain
            # off the real previous send time (including sub-minute jitter seconds)
            # rather than a minute-floored grid estimate.
            last_dt_key = ("last_dt", row.inbox_id, day)
            if last_dt_key not in shared_cache or dt_local > shared_cache[last_dt_key]:
                shared_cache[last_dt_key] = dt_local

        # Also account for today's already-sent emails (QueueSlots deleted post-send)
        chunk_ids = set(_chunk)
        for cid in active_campaign_ids:
            campaign_c, inboxes_c, _ = campaign_data[cid]
            _today = _campaign_now(campaign_c).date()
            # An inbox shared by campaigns is counted once, on its first one's day.
            own = [
                i[0] for i in inboxes_c
                if i[0] in chunk_ids and inbox_to_campaign.get(i[0]) == cid
            ]
            if not own:
                continue
            today_sent = await session.execute(
                select(EmailLog.inbox_id, func.count(EmailLog.id).label("sent_count"))
                .where(
                    EmailLog.inbox_id.in_(own),
                    EmailLog.sent_at >= _utc_bounds_for_campaign_day(_today, campaign_c)[0],
                )
                .group_by(EmailLog.inbox_id)
            )
            for row in today_sent.all():
                count_key = (row.inbox_id, _today)
                shared_cache[count_key] = shared_cache.get(count_key, 0) + row.sent_count

    shared_cache[("_preseeded",)] = True  # signal: missing keys → 0 slots
    log.info(
        "recalculate_queue_round_robin: shared cache pre-seeded — %d date entries, %d inboxes",
        sum(1 for k in shared_cache if isinstance(k, tuple) and len(k) == 2 and isinstance(k[0], int)),
        len(all_inbox_ids),
    )

    # ===========================================================================
    # PHASE 4: Interleaved reservation — batch_size leads per campaign per cycle
    # ===========================================================================
    campaign_queues: dict = {cid: list(leads_by_campaign[cid]) for cid in active_campaign_ids}

    # Pre-compute ASAP-mode filtered sequences per campaign per lead
    asap_sequences_by_campaign: dict[int, dict[int, list[Sequence]]] = {}
    for cid in active_campaign_ids:
        campaign_c, _, sequences_c = campaign_data[cid]
        if getattr(campaign_c, 'custom_sequence_mode', 'wait_for_all') == "asap":
            asap_sequences_by_campaign[cid] = await _get_asap_ready_sequences_for_leads(
                session, cid, leads_by_campaign[cid], sequences_c,
                {cl.lead_id: last_sent_by_cl.get(cl.id, -1) for cl in leads_by_campaign[cid]},
            )

    total_reserved = 0
    any_remaining = True
    while any_remaining:
        any_remaining = False
        for cid in active_campaign_ids:
            queue = campaign_queues[cid]
            if not queue:
                continue

            campaign, inboxes, sequences = campaign_data[cid]
            batch = queue[:batch_size]
            campaign_queues[cid] = queue[batch_size:]

            if campaign_queues[cid]:
                any_remaining = True

            match_provider = getattr(campaign, "match_lead_provider", False)
            is_asap_campaign = getattr(campaign, 'custom_sequence_mode', 'wait_for_all') == "asap"
            asap_seq_map = asap_sequences_by_campaign.get(cid, {})
            for cl in batch:
                last_sent = last_sent_by_cl.get(cl.id, -1)
                forced_inbox = preferred_inbox_by_cl.get(cl.id, None)
                start_date = last_sent_date_by_cl.get(cl.id, _campaign_now(campaign).date())

                effective_inboxes = _filter_inboxes_for_lead_provider(
                    inboxes, lead_provider_by_lead_id.get(cl.lead_id), match_provider
                )
                # If the preferred inbox was excluded by provider filtering, clear it so
                # reserve_slots_for_lead picks from the filtered set rather than locking
                # to an inbox that is no longer a candidate (which silently skips the lead).
                if forced_inbox is not None and effective_inboxes is not inboxes:
                    effective_inbox_ids = {i[0] for i in effective_inboxes}
                    if forced_inbox not in effective_inbox_ids:
                        forced_inbox = None

                lead_sequences = asap_seq_map.get(cl.id, sequences) if is_asap_campaign else sequences
                await reserve_slots_for_lead(
                    session, cl.id, campaign, effective_inboxes, lead_sequences,
                    lead_id=cl.lead_id,
                    start_date=start_date,
                    last_sent_sequence_index=last_sent,
                    forced_inbox_id=forced_inbox,
                    cache=shared_cache,  # shared — survives campaign rotation
                    horizon_end=horizon_end_rr,
                    skip_inbox_persistence_lookup=True,  # preferred inbox batch-loaded in phase 1
                )
                total_reserved += 1

    await session.flush()
    log.info(
        "recalculate_queue_round_robin: done — reserved slots for %d leads across %d campaigns "
        "(batch_size=%d, total_capacity=%d/day)",
        total_reserved, num_campaigns, batch_size, total_daily_capacity,
    )


# ── Rolling horizon ───────────────────────────────────────────────────────────


async def extend_queue_horizon(db: AsyncSession, horizon_days: Optional[int] = None) -> dict:
    """Top up the bounded rolling horizon for enrollments below it.

    Idempotent: adds only not-yet-materialised steps inside
    ``[today, today + horizon]``; already-scheduled slots are untouched, and a
    second call with no window movement is a no-op.  Placement reuses
    ``reserve_slots_for_lead`` — this is not a separate scheduling engine.
    Chunked keyset iteration keeps it safe past 32,767 enrollments.  Atomic:
    single commit at the end.  Legacy mode is a no-op: the classic engine has no
    horizon to extend.
    """
    mode = await _scheduler_mode(db)
    if _mode_is_legacy(mode):
        return {"ok": True, "skipped": "legacy", "added": 0}
    if horizon_days is not None:
        horizon = max(1, int(horizon_days))
    else:
        horizon = queue_horizon_days()

    try:
        return await _extend_queue_horizon_inner(db, mode, horizon)
    except Exception:
        await db.rollback()
        raise


async def _extend_queue_horizon_inner(
    db: AsyncSession,
    mode: str,
    horizon: int,
) -> dict:
    camp_result = await db.execute(select(Campaign).order_by(Campaign.priority, Campaign.id))
    campaigns = [c for c in camp_result.scalars().all() if not getattr(c, "paused", False)]

    total_added = 0
    scanned = 0
    _elig = campaign_lead_schedule_eligibility_clause()

    for campaign in campaigns:
        data = await _fetch_campaign_scheduling_data(db, campaign.id)
        if not data:
            continue
        _campaign, inboxes, sequences = data
        if not inboxes or not sequences:
            continue

        today = _campaign_now(campaign).date()
        window_end = today + timedelta(days=horizon)
        match_provider = getattr(campaign, "match_lead_provider", False)
        is_asap = getattr(campaign, "custom_sequence_mode", "wait_for_all") == "asap"

        # shared per-campaign slot cache from current committed + in-txn state
        slot_cache = await _preseed_slot_cache(
            db, [i[0] for i in inboxes], campaign, horizon_end=window_end
        )
        available_inbox_ids = [i[0] for i in inboxes]

        # batched sent + materialised state per campaign
        cursor = 0
        chunk_size = RECALC_CHUNK_SIZE
        while True:
            cl_result = await db.execute(
                select(CampaignLead)
                .join(Lead, CampaignLead.lead_id == Lead.id)
                .join(Campaign, Campaign.id == CampaignLead.campaign_id)
                .where(CampaignLead.campaign_id == campaign.id, _elig)
                .where(CampaignLead.id > cursor)
                .order_by(CampaignLead.id)
                .limit(chunk_size)
            )
            chunk = list(cl_result.scalars().all())
            if not chunk:
                break
            scanned += len(chunk)
            cl_ids = [cl.id for cl in chunk]
            lead_ids = [cl.lead_id for cl in chunk]

            sent_max_by_lead: dict = {}
            last_sent_date_by_lead: dict = {}
            pref_log_by_lead: dict = {}
            for _c in _chunked(lead_ids, IN_CLAUSE_CHUNK_SIZE):
                rows = await db.execute(
                    select(
                        EmailLog.lead_id,
                        func.max(EmailLog.sequence_index).label("max_seq"),
                        func.max(EmailLog.sent_at).label("last_sent_at"),
                    )
                    .where(EmailLog.lead_id.in_(_c), EmailLog.campaign_id == campaign.id)
                    .group_by(EmailLog.lead_id)
                )
                for r in rows.all():
                    sent_max_by_lead[r.lead_id] = r.max_seq if r.max_seq is not None else -1
                    if r.last_sent_at:
                        last_sent_date_by_lead[r.lead_id] = _utc_to_campaign_date(r.last_sent_at, campaign)
            for _c in _chunked(lead_ids, IN_CLAUSE_CHUNK_SIZE):
                rows = await db.execute(
                    select(EmailLog.lead_id, EmailLog.inbox_id)
                    .where(
                        EmailLog.lead_id.in_(_c),
                        EmailLog.campaign_id == campaign.id,
                        EmailLog.inbox_id.isnot(None),
                    )
                    .distinct(EmailLog.lead_id)
                    .order_by(EmailLog.lead_id, EmailLog.sent_at.desc())
                )
                for r in rows.all():
                    pref_log_by_lead[r.lead_id] = r.inbox_id

            lead_providers: dict = {}
            if match_provider:
                for _c in _chunked(lead_ids, IN_CLAUSE_CHUNK_SIZE):
                    rows = await db.execute(
                        select(Lead.id, Lead.provider).where(Lead.id.in_(_c))
                    )
                    lead_providers.update({r.id: r.provider for r in rows.all()})
            ready_by_cl: dict = {}
            if is_asap:
                ready_by_cl = await _get_asap_ready_sequences_for_leads(
                    db, campaign.id, chunk, sequences, sent_max_by_lead
                )

            mat_by_cl: dict = {}
            for _c in _chunked(cl_ids, IN_CLAUSE_CHUNK_SIZE):
                rows = await db.execute(
                    select(
                        QueueSlot.campaign_lead_id,
                        QueueSlot.sequence_index,
                        QueueSlot.scheduled_date,
                        QueueSlot.inbox_id,
                    )
                    .where(QueueSlot.campaign_lead_id.in_(_c))
                    .order_by(QueueSlot.sequence_index.desc())
                )
                for r in rows.all():
                    cur = mat_by_cl.get(r.campaign_lead_id)
                    if cur is None or r.sequence_index > cur["seq"]:
                        mat_by_cl[r.campaign_lead_id] = {
                            "seq": r.sequence_index,
                            "scheduled": r.scheduled_date,
                            "inbox_id": r.inbox_id,
                        }

            for cl in chunk:
                sent_max = sent_max_by_lead.get(cl.lead_id, -1)
                mat = mat_by_cl.get(cl.id)
                mat_max = mat["seq"] if mat else -1
                current_max_seq = max(sent_max, mat_max)
                lead_sequences = ready_by_cl.get(cl.id, sequences)
                if current_max_seq >= len(lead_sequences) - 1:
                    continue

                # "below horizon": remaining work starts inside the window only
                sched = None
                if mat is not None and mat["scheduled"] is not None:
                    sched = _utc_to_campaign_date(mat["scheduled"], campaign)
                    if sched > window_end:
                        continue

                if mat_max >= 0 and mat_max >= sent_max and sched is not None:
                    prev_date = sched
                elif last_sent_date_by_lead.get(cl.lead_id) is not None:
                    prev_date = last_sent_date_by_lead[cl.lead_id]
                else:
                    prev_date = today
                preferred = None
                if cl.lead_id in pref_log_by_lead and pref_log_by_lead[cl.lead_id] in available_inbox_ids:
                    preferred = pref_log_by_lead[cl.lead_id]
                elif mat is not None and mat.get("inbox_id") in available_inbox_ids:
                    preferred = mat["inbox_id"]

                effective_inboxes = _filter_inboxes_for_lead_provider(
                    inboxes, lead_providers.get(cl.lead_id), match_provider
                )
                if preferred is not None and preferred not in {i[0] for i in effective_inboxes}:
                    preferred = None

                await reserve_slots_for_lead(
                    db, cl.id, campaign, effective_inboxes, lead_sequences,
                    lead_id=cl.lead_id,
                    start_date=prev_date,
                    last_sent_sequence_index=current_max_seq,
                    forced_inbox_id=preferred,
                    cache=slot_cache,
                    horizon_end=window_end,
                    skip_inbox_persistence_lookup=True,
                )
                total_added += 1

            cursor = chunk[-1].id
            await db.flush()

    await db.flush()
    await db.commit()
    window_end = time_provider.today() + timedelta(days=horizon)
    log.info(
        "extend_queue_horizon: scanned=%d enrollments topped-up=%d window_end=%s mode=%s",
        scanned, total_added, window_end, mode,
    )
    return {
        "ok": True,
        "scanned": scanned,
        "topped_up": total_added,
        "window_end": window_end.isoformat(),
        "mode": mode,
    }


# ── Scoped, keyset-chunked campaign recalculation ─────────────────────────────

RECALC_CHUNK_SIZE = 500
RECALC_VARIANT_CHUNK_SIZE = 500


async def _delete_campaign_queue_slots(
    session: AsyncSession,
    campaign_id: int,
    batch_size: int,
) -> int:
    """Delete every queue slot for *campaign_id* in bounded id batches."""
    total = 0
    cursor = 0
    while True:
        result = await session.execute(
            select(QueueSlot.id)
            .join(CampaignLead, QueueSlot.campaign_lead_id == CampaignLead.id)
            .where(
                CampaignLead.campaign_id == campaign_id,
                QueueSlot.id > cursor,
            )
            .order_by(QueueSlot.id)
            .limit(batch_size)
        )
        ids = list(result.scalars().all())
        if not ids:
            break
        await session.execute(delete(QueueSlot).where(QueueSlot.id.in_(ids)))
        total += len(ids)
        cursor = ids[-1]
        await session.flush()
    return total


async def _eligible_campaign_leads_chunk(
    session: AsyncSession,
    campaign_id: int,
    cursor: int,
    batch_size: int,
    *,
    partial: bool,
) -> List[CampaignLead]:
    """One keyset page of schedulable enrollments, partials-first across two passes.

    ``partial=True`` selects leads with at least one sent email in this campaign
    (so their follow-ups are reserved before new leads fill capacity); the second
    pass selects the remaining new leads.  Ordering is deterministic on
    ``CampaignLead.id`` so retries visit the same rows in the same order.
    """
    _elig = campaign_lead_schedule_eligibility_clause()
    has_sent = exists(
        select(EmailLog.id).where(
            EmailLog.campaign_id == campaign_id,
            EmailLog.lead_id == CampaignLead.lead_id,
        )
    )
    stmt = (
        select(CampaignLead)
        .join(Lead, CampaignLead.lead_id == Lead.id)
        .join(Campaign, Campaign.id == CampaignLead.campaign_id)
        .where(CampaignLead.campaign_id == campaign_id, _elig)
        .where(has_sent if partial else ~has_sent)
        .where(CampaignLead.id > cursor)
        .order_by(CampaignLead.id)
        .limit(batch_size)
    )
    result = await session.execute(stmt)
    return list(result.scalars().all())


async def assign_variants_to_slots(
    session: AsyncSession,
    campaign_id: Optional[int] = None,
    chunk_size: int = RECALC_VARIANT_CHUNK_SIZE,
) -> int:
    """Pre-assign A/B variants to queue slots, scoped to one campaign when given.

    For each slot whose sequence has enabled variants, pick one at random
    (including the default, so default + N variants are N+1 equally likely
    options) and store its id.  Slots whose sequence has no enabled variants are
    cleared back to ``variant_id = NULL``.

    Slots are visited in keyset order on ``QueueSlot.id`` in bounded chunks so
    a full-queue rebuild never materialises every slot at once.
    """
    SeqAlias = aliased(Sequence)
    total_updates = 0
    cursor = 0
    while True:
        stmt = (
            select(QueueSlot, SeqAlias)
            .join(CampaignLead, QueueSlot.campaign_lead_id == CampaignLead.id)
            .join(Campaign, CampaignLead.campaign_id == Campaign.id)
            .join(
                SeqAlias,
                (SeqAlias.campaign_id == Campaign.id)
                & (SeqAlias.position == QueueSlot.sequence_index),
            )
            .options(selectinload(SeqAlias.variants))
            .where(QueueSlot.id > cursor)
            .order_by(QueueSlot.id)
            .limit(chunk_size)
        )
        if campaign_id is not None:
            stmt = stmt.where(CampaignLead.campaign_id == campaign_id)

        rows = (await session.execute(stmt)).all()
        if not rows:
            break

        updates = 0
        for slot, seq in rows:
            enabled_variants = [v for v in getattr(seq, "variants", []) if v.enabled]
            if not enabled_variants:
                if slot.variant_id is not None:
                    slot.variant_id = None
                    updates += 1
                continue
            chosen = random.choice([None] + enabled_variants)
            if chosen is None:
                if slot.variant_id is not None:
                    slot.variant_id = None
                    updates += 1
            elif slot.variant_id != chosen.id:
                slot.variant_id = chosen.id
                updates += 1
        total_updates += updates
        cursor = rows[-1][0].id
        if updates:
            await session.flush()
    return total_updates


async def recalculate_campaign(
    session: AsyncSession,
    campaign_id: int,
    batch_size: int = RECALC_CHUNK_SIZE,
) -> dict:
    """Recalculate one campaign's queue, keyset-chunked with a shared slot cache.

    In legacy mode this delegates to ``app.queue_classic`` so no caller can run
    v2 placement there.  Otherwise it mirrors the global ``clear-then-reserve``
    ordering scoped to a single campaign: delete this campaign's pending slots,
    pre-seed the slot cache from the remaining (other campaigns') load, then
    reserve eligible enrollments in two passes (partially-sent first, then new)
    while reusing one bounded cache.
    A missing campaign is a no-op so a stale job cannot corrupt data after a
    campaign is deleted.  Retries re-run idempotently because the routine clears
    then re-reserves from the same deterministic ordering.

    Atomic: nothing is committed before the rebuilt queue is ready; a failure
    rolls back so the campaign's previous slots stay intact and the job can be
    retried.
    """
    from app.queue_mode import MODE_LEGACY, get_mode

    if await get_mode(session) == MODE_LEGACY:
        from app.queue_classic import recalculate_campaign_classic

        return await recalculate_campaign_classic(session, campaign_id)

    try:
        return await _recalculate_campaign_inner(session, campaign_id, batch_size)
    except Exception:
        await session.rollback()
        raise


async def _recalculate_campaign_inner(
    session: AsyncSession,
    campaign_id: int,
    batch_size: int,
) -> dict:
    data = await _fetch_campaign_scheduling_data(session, campaign_id)
    if not data:
        log.info("recalculate_campaign: campaign %s not found; ignoring", campaign_id)
        return {"ok": True, "campaign_id": campaign_id, "slots": 0, "deleted": 0}

    campaign, inboxes, sequences = data
    inbox_ids = [i[0] for i in inboxes]

    if getattr(campaign, "paused", False) or not inboxes or not sequences:
        deleted = await _delete_campaign_queue_slots(session, campaign_id, batch_size)
        await session.flush()
        await session.commit()
        log.info(
            "recalculate_campaign: campaign=%s paused/empty; cleared %d slots",
            campaign_id, deleted,
        )
        return {"ok": True, "campaign_id": campaign_id, "slots": 0, "deleted": deleted}

    deleted = await _delete_campaign_queue_slots(session, campaign_id, batch_size)
    await session.flush()
    log.info("recalculate_campaign: campaign=%s cleared %d slots", campaign_id, deleted)

    mode = await _scheduler_mode(session)
    slot_cache = await _preseed_slot_cache(
        session, inbox_ids, campaign, horizon_end=_preseed_window_end(mode, campaign)
    )

    leads_processed = 0
    for partial in (True, False):
        cursor = 0
        while True:
            chunk = await _eligible_campaign_leads_chunk(
                session, campaign_id, cursor, batch_size, partial=partial
            )
            if not chunk:
                break
            await _recalculate_queue_for_campaign_leads(
                session,
                campaign=campaign,
                inboxes=inboxes,
                sequences=sequences,
                campaign_leads=chunk,
                log_prefix="recalculate_campaign",
                slot_cache=slot_cache,
                horizon_end=_horizon_end_for_mode(mode, campaign),
            )
            leads_processed += len(chunk)
            cursor = chunk[-1].id
            await session.flush()

    await assign_variants_to_slots(session, campaign_id=campaign_id)
    await session.flush()
    await session.commit()

    slot_count = await session.scalar(
        select(func.count(QueueSlot.id)).where(
            QueueSlot.campaign_lead_id.in_(
                select(CampaignLead.id).where(CampaignLead.campaign_id == campaign_id)
            )
        )
    )
    log.info(
        "recalculate_campaign: campaign=%s done — %d leads, %d slots",
        campaign_id, leads_processed, slot_count or 0,
    )
    return {
        "ok": True,
        "campaign_id": campaign_id,
        "slots": slot_count or 0,
        "deleted": deleted,
        "leads_processed": leads_processed,
    }
