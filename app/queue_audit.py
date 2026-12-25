"""Queue invariant audit, structural snapshots and emergency repair.

The audit is defensive: every query is bounded, it never raises into the
worker, and a failure becomes a recorded incident instead of a retry loop.
Shadow mode (default) records only; repair mode runs the classic rebuild as a
scored trial and keeps it only when the queue gets healthier.  Repeated trial
wins, or a failed global rebuild, latch the scheduler to the legacy engine —
see ``app.queue_mode`` and ``docs/QUEUE_FAILSAFE.md``.

Snapshots are structural and hashed with a salt derived from this install's
random telemetry id.  They contain no emails, names, subjects, bodies or
custom data.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import logging
import os
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from typing import Any

from sqlalchemy import and_, delete, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app import time as time_provider
from app.app_settings import (
    GLOBAL_RECALC_FINISHED_AT_KEY,
    QUEUE_AUDIT_LATCH_CLEARED_AT_KEY,
    QUEUE_AUDIT_LAST_REPAIR_AT_KEY,
    QUEUE_AUDIT_LEGACY_WINS_KEY,
    QUEUE_AUDIT_LEGACY_LATCHED_KEY,
    QUEUE_AUDIT_STATE_KEY,
    get_setting,
    put_setting,
)
from app.models import (
    BackgroundJob,
    Campaign,
    CampaignInbox,
    CampaignLead,
    CustomEmailOverride,
    EmailLog,
    Inbox,
    Lead,
    QueueIncident,
    QueueSlot,
    Sequence,
)
from app.queue_mode import LEGACY_AVAILABLE, MODE_LEGACY, MODE_V2, get_mode, set_mode

log = logging.getLogger("quickly.queue_audit")

AUDIT_JOB_KIND = "queue_audit"


def _interval_seconds() -> int:
    try:
        value = int(os.getenv("QUICKLY_QUEUE_AUDIT_INTERVAL_SECONDS", "") or 12 * 3600)
    except (TypeError, ValueError):
        value = 12 * 3600
    return max(60, min(value, 7 * 24 * 3600))


AUDIT_INTERVAL_SECONDS = _interval_seconds()

# Exact violation codes.  The telemetry allowlist reuses this tuple so a new
# code cannot leak an arbitrary string to the hub.
REASON_CODES = (
    "duplicate_slot",
    "slot_non_sending_day",
    "slot_outside_hours",
    "slot_in_past",
    "slot_inbox_unassigned",
    "slot_inbox_paused",
    "slot_campaign_paused",
    "over_capacity",
    "min_gap_violation",
    "missing_next_step",
    "half_inbox_underuse",
    "slot_beyond_horizon",
    "idle_capacity_with_demand",
    "sending_stalled",
    "global_rebuild_failed",
    "queue_audit_error",
    "mode_switched_to_legacy",
)
CRITICAL_CODES = frozenset(
    {
        "duplicate_slot",
        "over_capacity",
        "missing_next_step",
        "slot_inbox_unassigned",
        "global_rebuild_failed",
        "queue_audit_error",
    }
)

# Bounds.  A truncated scan disables the checks that need every slot (missing
# next step / half-inbox) so a partial view cannot invent a violation.
MAX_CAMPAIGNS = 5000
MAX_INBOXES = 5000
MAX_LINKS = 20000
MAX_SLOT_SCAN = 50000
STALL_HOURS = 24
STALL_GRACE_HOURS = 2
MAX_ELIGIBLE = 5000
MAX_SAMPLE = 5
MAX_SNAPSHOT_CAMPAIGNS = 200
MAX_SNAPSHOT_INBOXES = 200
MAX_SNAPSHOT_SLOTS = 5000
MAX_SNAPSHOT_SEQUENCES = 2000
MAX_BY_CODE = 16
MAX_DAYS = 8
INCIDENT_RETENTION_DAYS = 30
INCIDENT_MAX_ROWS = 500
INCIDENT_PRUNE_BATCH = 200


# ---------------------------------------------------------------------------
# Small helpers
# ---------------------------------------------------------------------------

def _env_int(name: str, default: int, minimum: int = 0, maximum: int | None = None) -> int:
    try:
        value = int(os.getenv(name, "") or default)
    except (TypeError, ValueError):
        value = default
    value = max(minimum, value)
    return min(value, maximum) if maximum is not None else value


def audit_mode() -> str:
    """``shadow`` (default) or ``repair``.  Shadow records and reports, never repairs."""
    raw = (os.getenv("QUICKLY_QUEUE_AUDIT_MODE", "") or "").strip().lower()
    return "repair" if raw == "repair" else "shadow"


def _horizon_days(mode: str) -> int:
    """The engine's reservation horizon: v2 rolling window or legacy full horizon."""
    override = _env_int("QUICKLY_QUEUE_AUDIT_HORIZON_DAYS", 0, 0, 3650)
    if override:
        return override

    from app.queue_logic import LEGACY_QUEUE_HORIZON_DAYS, queue_horizon_days

    return LEGACY_QUEUE_HORIZON_DAYS if mode == MODE_LEGACY else queue_horizon_days()


def _half_inbox_days() -> int:
    return _env_int("QUICKLY_QUEUE_AUDIT_HALF_INBOX_DAYS", 3, 1, 30)


def _past_grace_minutes() -> int:
    return _env_int("QUICKLY_QUEUE_AUDIT_PAST_GRACE_MINUTES", 30, 0, 24 * 60)


def _repair_cooldown_minutes() -> int:
    return _env_int("QUICKLY_QUEUE_AUDIT_EMERGENCY_COOLDOWN_MINUTES", 30, 0, 24 * 60)


def _repair_grace_minutes() -> int:
    """Violations seen while a rebuild is running or just finished are transient."""
    return _env_int("QUICKLY_QUEUE_AUDIT_REPAIR_GRACE_MINUTES", 15, 0, 24 * 60)


def _fallback_wins() -> int:
    """Legacy trial wins within the window that latch the install to legacy."""
    return _env_int("QUICKLY_QUEUE_AUDIT_FALLBACK_WINS", 3, 1, 20)


def _fallback_window_days() -> int:
    return _env_int("QUICKLY_QUEUE_AUDIT_FALLBACK_WINDOW_DAYS", 7, 1, 90)


def _efficiency_min_enrollments() -> int:
    """Below this eligible volume an idle queue is expected, not a finding."""
    return _env_int("QUICKLY_QUEUE_AUDIT_EFFICIENCY_MIN_ENROLLMENTS", 1000, 0, 10_000_000)


def _efficiency_min_utilization() -> int:
    return _env_int("QUICKLY_QUEUE_AUDIT_EFFICIENCY_MIN_UTILIZATION", 50, 1, 100)


def _efficiency_window_days() -> int:
    return _env_int("QUICKLY_QUEUE_AUDIT_EFFICIENCY_WINDOW_DAYS", 7, 1, 30)


def _parse_iso(raw: str | None) -> datetime | None:
    if not raw:
        return None
    try:
        value = datetime.fromisoformat(str(raw).replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return None
    if value.tzinfo is not None:
        value = value.astimezone(timezone.utc).replace(tzinfo=None)
    return value


def _iso(value: datetime) -> str:
    return value.replace(microsecond=0).isoformat() + "Z"


def _tz(name: str | None):
    try:
        from zoneinfo import ZoneInfo

        return ZoneInfo(name) if name else None
    except Exception:
        return None


def _campaign_local(utc_dt: datetime, campaign) -> datetime:
    """Naive wall clock in the campaign timezone (UTC fallback)."""
    tz = _tz(getattr(campaign, "timezone", None))
    if tz is None:
        return utc_dt
    try:
        return utc_dt.replace(tzinfo=timezone.utc).astimezone(tz).replace(tzinfo=None)
    except Exception:
        return utc_dt


def _slot_in_sending_window(scheduled_utc: datetime, campaign) -> bool:
    """The dispatch gate's own predicate, so the audit cannot drift from it."""
    from app.jobs import _in_sending_window

    return _in_sending_window(scheduled_utc, campaign)


def _hash_id(salt: str, value) -> str:
    return hmac.new(
        salt.encode("utf-8"), str(value).encode("utf-8"), hashlib.sha256
    ).hexdigest()[:12]


def _day_bucket(offset: int) -> str:
    if offset < 0:
        return "past"
    if offset == 0:
        return "today"
    if offset <= 7:
        return f"d{offset}"
    return "later"


def _slot_sample(salt: str, row, offset: int) -> dict:
    return {
        "lead_hash": _hash_id(salt, getattr(row, "campaign_lead_id", "")),
        "campaign_hash": _hash_id(salt, getattr(row, "campaign_id", "")),
        "sequence_index": int(getattr(row, "sequence_index", 0) or 0),
        "inbox_hash": _hash_id(salt, getattr(row, "inbox_id", "")),
        "day_offset": int(offset),
        "position": int(getattr(row, "position_in_day", 0) or 0),
        "status": getattr(row, "enrollment_status", None),
        "interest": getattr(row, "interest_status", None),
    }


def _duplicate_slot_count(rows) -> int:
    """Number of (campaign_lead, sequence_index) keys holding more than one slot."""
    counts: dict[tuple, int] = defaultdict(int)
    for row in rows:
        counts[(row.campaign_lead_id, row.sequence_index)] += 1
    return sum(1 for value in counts.values() if value > 1)


# ---------------------------------------------------------------------------
# Audit state (bounded ring used by telemetry and the health endpoint)
# ---------------------------------------------------------------------------

async def read_audit_state(db: AsyncSession) -> dict:
    raw = await get_setting(db, QUEUE_AUDIT_STATE_KEY)
    try:
        parsed = json.loads(raw) if raw else {}
    except (TypeError, ValueError):
        parsed = {}
    days = parsed.get("days") if isinstance(parsed.get("days"), dict) else {}
    clean_days: dict[str, dict] = {}
    for key in sorted(str(k) for k in days)[-MAX_DAYS:]:
        row = days.get(key)
        if not isinstance(row, dict):
            continue
        by_code = row.get("by_code") if isinstance(row.get("by_code"), dict) else {}
        clean_days[key] = {
            "runs": int(row.get("runs") or 0),
            "violations": int(row.get("violations") or 0),
            "repairs": int(row.get("repairs") or 0),
            "by_code": {
                code: int(n)
                for code, n in list(by_code.items())[:MAX_BY_CODE]
                if code in REASON_CODES
            },
        }
    return {
        "last_run_at": parsed.get("last_run_at"),
        "last_result": parsed.get("last_result"),
        "days": clean_days,
    }


async def _write_audit_state(db: AsyncSession, state: dict) -> None:
    await put_setting(db, QUEUE_AUDIT_STATE_KEY, json.dumps(state, sort_keys=True))


async def _record_audit_state(db: AsyncSession, report: dict) -> None:
    state = await read_audit_state(db)
    day = time_provider.utcnow().date().isoformat()
    row = state["days"].get(day) or {"runs": 0, "violations": 0, "repairs": 0, "by_code": {}}
    row["runs"] += 1
    if report.get("violated"):
        row["violations"] += 1
        for code, count in (report.get("violations") or {}).items():
            if code in REASON_CODES:
                row["by_code"][code] = row["by_code"].get(code, 0) + int(count)
        row["by_code"] = dict(list(row["by_code"].items())[:MAX_BY_CODE])
    state["days"] = {k: state["days"][k] for k in sorted(state["days"])[-MAX_DAYS:]}
    state["days"][day] = row
    state["last_run_at"] = report.get("generated_at")
    state["last_result"] = "violations" if report.get("violated") else "ok"
    await _write_audit_state(db, state)


async def _bump_repairs(db: AsyncSession, count: int = 1) -> None:
    """Count kept trials only: a rejected trial changed nothing."""
    state = await read_audit_state(db)
    day = time_provider.utcnow().date().isoformat()
    row = state["days"].get(day) or {"runs": 0, "violations": 0, "repairs": 0, "by_code": {}}
    row["repairs"] += int(count)
    state["days"][day] = row
    await _write_audit_state(db, state)


# ---------------------------------------------------------------------------
# Audit
# ---------------------------------------------------------------------------

def _add(report: dict, code: str, count: int = 1) -> None:
    report["violations"][code] = report["violations"].get(code, 0) + int(count)


async def run_audit(
    session: AsyncSession,
    *,
    record_state: bool = True,
    horizon_days: int | None = None,
) -> dict:
    """Check queue invariants.  Never raises; errors become a violation code.

    ``horizon_days`` overrides the mode-derived window.  The legacy trial uses
    it to score its own output with the horizon that engine materializes.
    ``record_state=False`` keeps a trial's audit out of the run counters.
    With ``record_state`` a crash rolls the session back, so callers must not
    hold uncommitted work.
    """
    try:
        return await _run_audit(
            session, record_state=record_state, horizon_days=horizon_days
        )
    except Exception as exc:
        log.exception("queue audit failed")
        if record_state:
            # PostgreSQL rejects every later statement in a failed transaction.
            await session.rollback()
        now = time_provider.utcnow()
        report = {
            "ok": False,
            "violated": True,
            "severity": "critical",
            "total": 1,
            "violations": {"queue_audit_error": 1},
            "codes": ["queue_audit_error"],
            "error_type": type(exc).__name__,
            "truncated": False,
            "generated_at": _iso(now),
        }
        if record_state:
            try:
                await _record_audit_state(session, report)
            except Exception:
                log.debug("queue audit: could not record error state", exc_info=True)
        return report


async def _run_audit(
    session: AsyncSession,
    *,
    record_state: bool = True,
    horizon_days: int | None = None,
) -> dict:
    from app.queue_logic import compute_effective_daily_limit

    now = time_provider.utcnow()
    today = now.date()
    if horizon_days is None:
        horizon_days = _horizon_days(await get_mode(session))
    horizon = int(horizon_days)
    half_days = _half_inbox_days()
    past_cutoff = now - timedelta(minutes=_past_grace_minutes())

    report: dict[str, Any] = {
        "ok": True,
        "violated": False,
        "severity": "ok",
        "total": 0,
        "violations": {},
        "codes": [],
        "truncated": False,
        "generated_at": _iso(now),
    }

    campaigns = (
        await session.execute(select(Campaign).order_by(Campaign.id).limit(MAX_CAMPAIGNS))
    ).scalars().all()
    inboxes = (
        await session.execute(select(Inbox).order_by(Inbox.id).limit(MAX_INBOXES))
    ).scalars().all()
    links = (
        await session.execute(
            select(CampaignInbox.campaign_id, CampaignInbox.inbox_id).limit(MAX_LINKS)
        )
    ).all()

    campaigns_by_id = {c.id: c for c in campaigns}
    inboxes_by_id = {i.id: i for i in inboxes}
    links_by_campaign: dict[int, set[int]] = defaultdict(set)
    campaigns_by_inbox: dict[int, set[int]] = defaultdict(set)
    for campaign_id, inbox_id in links:
        links_by_campaign[campaign_id].add(inbox_id)
        campaigns_by_inbox[inbox_id].add(campaign_id)

    total_slots = int(
        await session.scalar(select(func.count(QueueSlot.id))) or 0
    )
    slot_rows = (
        await session.execute(
            select(
                QueueSlot.id,
                QueueSlot.campaign_lead_id,
                QueueSlot.inbox_id,
                QueueSlot.sequence_index,
                QueueSlot.scheduled_date,
                QueueSlot.position_in_day,
                CampaignLead.campaign_id,
                CampaignLead.lead_id,
                CampaignLead.enrollment_status,
                CampaignLead.interest_status,
            )
            .join(CampaignLead, CampaignLead.id == QueueSlot.campaign_lead_id)
            .order_by(QueueSlot.id)
            .limit(MAX_SLOT_SCAN)
        )
    ).all()
    truncated = (
        len(slot_rows) >= MAX_SLOT_SCAN
        or total_slots > len(slot_rows)
        or len(campaigns) >= MAX_CAMPAIGNS
        or len(inboxes) >= MAX_INBOXES
        or len(links) >= MAX_LINKS
    )
    report["truncated"] = truncated
    # A partial link map cannot prove an inbox is unassigned.
    links_complete = len(links) < MAX_LINKS

    # Pending load and slot placement checks.
    used_by_inbox_day: dict[tuple[int, Any], int] = defaultdict(int)
    slots_by_inbox_day: dict[tuple[int, Any], list] = defaultdict(list)
    pending_keys: set[tuple[int, int]] = set()

    for row in slot_rows:
        campaign = campaigns_by_id.get(row.campaign_id)
        if campaign is None:
            continue
        local_dt = _campaign_local(row.scheduled_date, campaign)
        local_day = local_dt.date()
        offset = (local_day - today).days
        pending_keys.add((row.campaign_lead_id, row.sequence_index))

        if not _slot_in_sending_window(row.scheduled_date, campaign):
            sending_days = campaign.sending_days if campaign.sending_days is not None else []
            if local_dt.weekday() not in sending_days:
                _add(report, "slot_non_sending_day")
            else:
                _add(report, "slot_outside_hours")
        if row.scheduled_date < past_cutoff:
            _add(report, "slot_in_past")
        if links_complete and row.inbox_id not in links_by_campaign.get(campaign.id, set()):
            _add(report, "slot_inbox_unassigned")
        inbox = inboxes_by_id.get(row.inbox_id)
        if inbox is not None and inbox.paused:
            _add(report, "slot_inbox_paused")
        if getattr(campaign, "paused", False):
            _add(report, "slot_campaign_paused")
        if offset > horizon:
            _add(report, "slot_beyond_horizon")

        if local_day >= today:
            used_by_inbox_day[(row.inbox_id, local_day)] += 1
            slots_by_inbox_day[(row.inbox_id, local_day)].append(row.scheduled_date)

    duplicate_count = _duplicate_slot_count(slot_rows)
    if duplicate_count:
        _add(report, "duplicate_slot", duplicate_count)

    for (inbox_id, day), used in used_by_inbox_day.items():
        inbox = inboxes_by_id.get(inbox_id)
        if inbox is None:
            continue
        limit = compute_effective_daily_limit(inbox, day)
        if used > limit:
            _add(report, "over_capacity")

    for (inbox_id, _day), times in slots_by_inbox_day.items():
        inbox = inboxes_by_id.get(inbox_id)
        if inbox is None or not inbox.wait_minutes_between or len(times) < 2:
            continue
        ordered = sorted(times)
        gap = timedelta(minutes=int(inbox.wait_minutes_between))
        for previous, current in zip(ordered, ordered[1:]):
            if current - previous < gap:
                _add(report, "min_gap_violation")

    failed_rebuilds = int(
        await session.scalar(
            select(func.count(BackgroundJob.id)).where(
                BackgroundJob.kind == "recalculate_global",
                BackgroundJob.status == "failed",
                BackgroundJob.created_at >= now - timedelta(hours=24),
            )
        )
        or 0
    )
    if failed_rebuilds:
        _add(report, "global_rebuild_failed")
    if total_slots and await _sending_stalled(session, now):
        _add(report, "sending_stalled")

    # Eligible enrollments whose next step has no pending slot while capacity
    # exists somewhere on their campaign.  Skipped on a truncated slot scan.
    missing_by_campaign: dict[int, int] = defaultdict(int)
    if not truncated:
        sequence_positions: dict[int, set[int]] = defaultdict(set)
        sequence_waits: dict[tuple[int, int], int] = {}
        for campaign_id, position, wait_days in (
            await session.execute(
                select(
                    Sequence.campaign_id,
                    Sequence.position,
                    Sequence.wait_days_after_previous,
                ).limit(MAX_LINKS)
            )
        ).all():
            sequence_positions[campaign_id].add(int(position))
            sequence_waits[(campaign_id, int(position))] = int(wait_days or 0)

        # "Send ASAP" campaigns hold an unwritten personalized step back.
        asap_ids = {c.id for c in campaigns if c.custom_sequence_mode == "asap"}
        waits_for_email = {
            (campaign_id, int(position)): sequence_id
            for sequence_id, campaign_id, position in (
                await session.execute(
                    select(Sequence.id, Sequence.campaign_id, Sequence.position)
                    .where(Sequence.sequence_type == "personalized")
                    .limit(MAX_LINKS)
                )
            ).all()
            if campaign_id in asap_ids
        }

        active_campaign_ids = [
            c.id
            for c in campaigns
            if not getattr(c, "paused", False) and links_by_campaign.get(c.id)
        ]
        if active_campaign_ids:
            from app.campaign_lead_status import campaign_lead_schedule_eligibility_clause

            eligible_rows = (
                await session.execute(
                    select(
                        CampaignLead.id,
                        CampaignLead.campaign_id,
                        CampaignLead.lead_id,
                        CampaignLead.enrollment_status,
                        CampaignLead.interest_status,
                        func.coalesce(func.max(EmailLog.sequence_index), -1).label("last_sent"),
                        func.max(EmailLog.sent_at).label("last_sent_at"),
                    )
                    .select_from(CampaignLead)
                    .join(Lead, Lead.id == CampaignLead.lead_id)
                    .join(Campaign, Campaign.id == CampaignLead.campaign_id)
                    .outerjoin(
                        EmailLog,
                        and_(
                            EmailLog.lead_id == CampaignLead.lead_id,
                            EmailLog.campaign_id == CampaignLead.campaign_id,
                        ),
                    )
                    .where(
                        CampaignLead.campaign_id.in_(active_campaign_ids),
                        campaign_lead_schedule_eligibility_clause(),
                    )
                    .group_by(
                        CampaignLead.id,
                        CampaignLead.campaign_id,
                        CampaignLead.lead_id,
                        CampaignLead.enrollment_status,
                        CampaignLead.interest_status,
                    )
                    .order_by(CampaignLead.id)
                    .limit(MAX_ELIGIBLE)
                )
            ).all()

            capacity_cache: dict[int, bool] = {}
            for row in eligible_rows:
                next_index = int(row.last_sent) + 1
                if next_index not in sequence_positions.get(row.campaign_id, set()):
                    continue
                if (row.id, next_index) in pending_keys:
                    continue
                if not _next_step_within_horizon(
                    row, next_index, sequence_waits, campaigns_by_id, today, horizon
                ):
                    continue
                if row.campaign_id not in capacity_cache:
                    capacity_cache[row.campaign_id] = _capacity_available(
                        row.campaign_id,
                        links_by_campaign,
                        inboxes_by_id,
                        used_by_inbox_day,
                        today,
                        compute_effective_daily_limit,
                        7,
                    )
                if not capacity_cache[row.campaign_id]:
                    continue
                sequence_id = waits_for_email.get((row.campaign_id, next_index))
                if sequence_id is not None and not await session.scalar(
                    select(CustomEmailOverride.id)
                    .where(
                        CustomEmailOverride.campaign_lead_id == row.id,
                        CustomEmailOverride.sequence_id == sequence_id,
                    )
                    .limit(1)
                ):
                    continue
                missing_by_campaign[row.campaign_id] += 1
                _add(report, "missing_next_step")

        # Half-inbox: assigned inbox with no load for N days while its campaign
        # has waiting demand and another inbox is saturated.
        demand_campaigns = {cid for cid, count in missing_by_campaign.items() if count > 0}
        if demand_campaigns:
            saturated = _saturated_inboxes(
                inboxes_by_id, used_by_inbox_day, today, half_days, compute_effective_daily_limit
            )
            if saturated:
                for inbox_id, campaign_ids in campaigns_by_inbox.items():
                    inbox = inboxes_by_id.get(inbox_id)
                    if inbox is None or inbox.paused:
                        continue
                    if not (campaign_ids & demand_campaigns):
                        continue
                    window_load = sum(
                        used_by_inbox_day.get((inbox_id, today + timedelta(days=offset)), 0)
                        for offset in range(half_days)
                    )
                    if window_load == 0:
                        _add(report, "half_inbox_underuse")

    active_inbox_ids: set[int] = set()
    for _campaign in campaigns:
        if not getattr(_campaign, "paused", False):
            active_inbox_ids |= links_by_campaign.get(_campaign.id, set())
    report["efficiency"] = await _efficiency_metrics(
        session,
        inboxes=inboxes,
        active_inbox_ids=active_inbox_ids,
        used_by_inbox_day=used_by_inbox_day,
        today=today,
        effective_limit=compute_effective_daily_limit,
        unscheduled_due=sum(missing_by_campaign.values()) if not truncated else 0,
        truncated=truncated,
    )
    if report["efficiency"]["bad"]:
        _add(report, "idle_capacity_with_demand")

    codes = sorted(report["violations"])
    report["codes"] = codes
    report["total"] = sum(int(v) for v in report["violations"].values())
    report["violated"] = bool(codes)
    report["ok"] = not codes
    report["severity"] = (
        "critical"
        if any(code in CRITICAL_CODES for code in codes)
        else ("warning" if codes else "ok")
    )
    if record_state:
        await _record_audit_state(session, report)
    return report


async def _sending_stalled(session: AsyncSession, now) -> bool:
    """Due slots on active campaigns and inboxes, yet nothing sent for a day."""
    since = now - timedelta(hours=STALL_HOURS)
    grace = timedelta(hours=STALL_GRACE_HOURS)
    sent = await session.scalar(
        select(EmailLog.id).where(EmailLog.sent_at >= since).limit(1)
    )
    if sent is not None:
        return False
    due = (
        await session.execute(
            select(
                QueueSlot.scheduled_date, Campaign.timezone, Campaign.sending_hours_end
            )
            .join(CampaignLead, CampaignLead.id == QueueSlot.campaign_lead_id)
            .join(Campaign, Campaign.id == CampaignLead.campaign_id)
            .join(Inbox, Inbox.id == QueueSlot.inbox_id)
            .where(
                QueueSlot.scheduled_date >= since,
                QueueSlot.scheduled_date < now - grace,
                Campaign.paused.isnot(True),
                Inbox.paused.isnot(True),
            )
            .order_by(QueueSlot.scheduled_date)
            .limit(500)
        )
    ).all()
    # A slot that ran out of window before the grace passed waits for tomorrow.
    return any(
        _window_open_for(scheduled, tz_name, end, grace) for scheduled, tz_name, end in due
    )


def _window_open_for(scheduled, tz_name, sending_hours_end, needed: timedelta) -> bool:
    from app.queue_logic import _get_tz, _parse_time

    tz = _get_tz(tz_name)
    local = scheduled
    if tz is not None:
        local = scheduled.replace(tzinfo=timezone.utc).astimezone(tz).replace(tzinfo=None)
    return local + needed <= datetime.combine(local.date(), _parse_time(sending_hours_end or "17:00"))


async def _efficiency_metrics(
    session: AsyncSession,
    *,
    inboxes: list,
    active_inbox_ids: set[int],
    used_by_inbox_day: dict[tuple[int, Any], int],
    today,
    effective_limit,
    unscheduled_due: int,
    truncated: bool,
) -> dict:
    """Capacity actually in use versus the work waiting for it.

    Low utilization is only a finding when there is enough volume for the queue
    to be busy; a small install legitimately has idle capacity.
    """
    from app.campaign_lead_status import campaign_lead_schedule_eligibility_clause

    window_days = _efficiency_window_days()
    capacity = 0
    for offset in range(window_days):
        day = today + timedelta(days=offset)
        for inbox in inboxes:
            if inbox.id not in active_inbox_ids or getattr(inbox, "paused", False):
                continue
            capacity += int(effective_limit(inbox, day))
    placed = sum(
        int(used_by_inbox_day.get((inbox.id, today + timedelta(days=offset)), 0))
        for offset in range(window_days)
        for inbox in inboxes
        if inbox.id in active_inbox_ids
    )
    eligible = int(
        await session.scalar(
            select(func.count(CampaignLead.id))
            .select_from(CampaignLead)
            .join(Lead, Lead.id == CampaignLead.lead_id)
            .join(Campaign, Campaign.id == CampaignLead.campaign_id)
            .where(campaign_lead_schedule_eligibility_clause())
        )
        or 0
    )
    utilization = int(round(100 * placed / capacity)) if capacity else 100
    volume_ok = not truncated and eligible >= _efficiency_min_enrollments()
    return {
        "window_days": window_days,
        "capacity": capacity,
        "placed": placed,
        "utilization_pct": utilization,
        "unscheduled_due": int(unscheduled_due),
        "eligible_enrollments": eligible,
        "volume_ok": bool(volume_ok),
        "bad": bool(
            volume_ok
            and unscheduled_due > 0
            and utilization < _efficiency_min_utilization()
        ),
    }


def _next_step_within_horizon(
    row: Any,
    next_index: int,
    sequence_waits: dict[tuple[int, int], int],
    campaigns_by_id: dict[int, Any],
    today: Any,
    horizon: int,
) -> bool:
    """Only steps the engine should have reserved count as missing.

    Under the rolling horizon a follow-up beyond the window is deliberately
    unscheduled, so it must not be reported.
    """
    last_sent_at = getattr(row, "last_sent_at", None)
    if last_sent_at is None:
        return True

    from app.queue_logic import next_business_date

    campaign = campaigns_by_id.get(row.campaign_id)
    sending_days = (campaign.sending_days if campaign is not None else None) or [0, 1, 2, 3, 4]
    due = next_business_date(
        last_sent_at.date(), sending_days, sequence_waits.get((row.campaign_id, next_index), 0)
    )
    return (due - today).days <= horizon


def _capacity_available(
    campaign_id: int,
    links_by_campaign: dict[int, set[int]],
    inboxes_by_id: dict[int, Inbox],
    used_by_inbox_day: dict[tuple[int, Any], int],
    today,
    effective_limit,
    days: int,
) -> bool:
    for inbox_id in links_by_campaign.get(campaign_id, set()):
        inbox = inboxes_by_id.get(inbox_id)
        if inbox is None or inbox.paused:
            continue
        for offset in range(days):
            day = today + timedelta(days=offset)
            if used_by_inbox_day.get((inbox_id, day), 0) < effective_limit(inbox, day):
                return True
    return False


def _saturated_inboxes(
    inboxes_by_id: dict[int, Inbox],
    used_by_inbox_day: dict[tuple[int, Any], int],
    today,
    days: int,
    effective_limit,
) -> set[int]:
    saturated: set[int] = set()
    for offset in range(days):
        day = today + timedelta(days=offset)
        for inbox_id, inbox in inboxes_by_id.items():
            if inbox.paused:
                continue
            used = used_by_inbox_day.get((inbox_id, day), 0)
            if used >= effective_limit(inbox, day) and used > 0:
                saturated.add(inbox_id)
    return saturated


# ---------------------------------------------------------------------------
# Structural snapshot (hashed, no PII)
# ---------------------------------------------------------------------------

async def _audit_salt(session: AsyncSession) -> str:
    try:
        from app.telemetry import get_instance_id

        return await get_instance_id(session)
    except Exception:
        return "quickly-queue-audit"


async def build_snapshot(session: AsyncSession, report: dict | None = None) -> dict:
    """Bounded, hashed view of queue structure.  Safe to store and send."""
    from app.queue_logic import compute_effective_daily_limit

    salt = await _audit_salt(session)
    now = time_provider.utcnow()
    today = now.date()

    campaigns = (
        await session.execute(
            select(Campaign).order_by(Campaign.id).limit(MAX_SNAPSHOT_CAMPAIGNS)
        )
    ).scalars().all()
    inboxes = (
        await session.execute(
            select(Inbox).order_by(Inbox.id).limit(MAX_SNAPSHOT_INBOXES)
        )
    ).scalars().all()
    campaign_ids = [c.id for c in campaigns]

    links = (
        await session.execute(
            select(CampaignInbox.campaign_id, CampaignInbox.inbox_id)
            .where(CampaignInbox.campaign_id.in_(campaign_ids))
            .limit(MAX_LINKS)
        )
    ).all()
    inboxes_by_campaign: dict[int, int] = defaultdict(int)
    for campaign_id, _inbox_id in links:
        inboxes_by_campaign[campaign_id] += 1

    sequences = (
        await session.execute(
            select(Sequence.campaign_id, Sequence.position, Sequence.wait_days_after_previous)
            .where(Sequence.campaign_id.in_(campaign_ids))
            .order_by(Sequence.campaign_id, Sequence.position)
            .limit(MAX_SNAPSHOT_SEQUENCES)
        )
    ).all()
    step_waits: dict[int, list[int]] = defaultdict(list)
    for campaign_id, _position, wait in sequences:
        step_waits[campaign_id].append(int(wait or 0))

    status_rows = (
        await session.execute(
            select(CampaignLead.campaign_id, CampaignLead.enrollment_status, func.count())
            .where(CampaignLead.campaign_id.in_(campaign_ids))
            .group_by(CampaignLead.campaign_id, CampaignLead.enrollment_status)
            .limit(MAX_SNAPSHOT_CAMPAIGNS * 8)
        )
    ).all()
    status_counts: dict[int, dict[str, int]] = defaultdict(dict)
    for campaign_id, status, count in status_rows:
        status_counts[campaign_id][str(status or "unknown")] = int(count)

    interest_rows = (
        await session.execute(
            select(CampaignLead.campaign_id, CampaignLead.interest_status, func.count())
            .where(CampaignLead.campaign_id.in_(campaign_ids))
            .group_by(CampaignLead.campaign_id, CampaignLead.interest_status)
            .limit(MAX_SNAPSHOT_CAMPAIGNS * 8)
        )
    ).all()
    interest_counts: dict[int, dict[str, int]] = defaultdict(dict)
    for campaign_id, interest, count in interest_rows:
        interest_counts[campaign_id][str(interest or "none")] = int(count)

    paused_rows = (
        await session.execute(
            select(CampaignLead.campaign_id, func.count())
            .where(
                CampaignLead.campaign_id.in_(campaign_ids),
                CampaignLead.sending_paused.is_(True),
            )
            .group_by(CampaignLead.campaign_id)
        )
    ).all()
    paused_by_campaign = {campaign_id: int(count) for campaign_id, count in paused_rows}

    lead_providers = {
        str(provider or "none"): int(count)
        for provider, count in (
            await session.execute(
                select(Lead.provider, func.count()).group_by(Lead.provider).limit(50)
            )
        ).all()
    }

    from app.campaign_lead_status import campaign_lead_schedule_eligibility_clause

    eligible_enrollments = int(
        await session.scalar(
            select(func.count(CampaignLead.id))
            .select_from(CampaignLead)
            .join(Lead, Lead.id == CampaignLead.lead_id)
            .join(Campaign, Campaign.id == CampaignLead.campaign_id)
            .where(
                CampaignLead.campaign_id.in_(campaign_ids),
                campaign_lead_schedule_eligibility_clause(),
            )
        )
        or 0
    )
    durable_backlog = int(
        await session.scalar(
            select(func.count(BackgroundJob.id)).where(
                BackgroundJob.status.in_(("queued", "running"))
            )
        )
        or 0
    )
    finished_at = _parse_iso(await get_setting(session, GLOBAL_RECALC_FINISHED_AT_KEY))
    mode = await get_mode(session)
    from app.queue_logic import LEGACY_QUEUE_HORIZON_DAYS, queue_horizon_days

    horizon_days = LEGACY_QUEUE_HORIZON_DAYS if mode == MODE_LEGACY else queue_horizon_days()
    efficiency = (report or {}).get("efficiency") or {}

    slot_rows = (
        await session.execute(
            select(
                QueueSlot.id,
                QueueSlot.campaign_lead_id,
                QueueSlot.inbox_id,
                QueueSlot.sequence_index,
                QueueSlot.scheduled_date,
                QueueSlot.position_in_day,
                CampaignLead.campaign_id,
                CampaignLead.enrollment_status,
                CampaignLead.interest_status,
            )
            .join(CampaignLead, CampaignLead.id == QueueSlot.campaign_lead_id)
            .order_by(QueueSlot.id)
            .limit(MAX_SNAPSHOT_SLOTS)
        )
    ).all()
    campaigns_by_id = {c.id: c for c in campaigns}
    inboxes_by_id = {i.id: i for i in inboxes}

    by_bucket: dict[str, int] = defaultdict(int)
    by_sequence: dict[int, int] = defaultdict(int)
    used_by_inbox_bucket: dict[int, dict[str, int]] = defaultdict(lambda: defaultdict(int))
    sample: list[dict] = []
    for row in slot_rows:
        campaign = campaigns_by_id.get(row.campaign_id)
        if campaign is None:
            continue
        local_day = _campaign_local(row.scheduled_date, campaign).date()
        offset = (local_day - today).days
        bucket = _day_bucket(offset)
        by_bucket[bucket] += 1
        by_sequence[int(row.sequence_index)] += 1
        used_by_inbox_bucket[row.inbox_id][bucket] += 1
        if len(sample) < MAX_SAMPLE:
            sample.append(_slot_sample(salt, row, offset))
    by_sequence = dict(sorted(by_sequence.items(), key=lambda item: item[0])[:50])

    total_slots = int(await session.scalar(select(func.count(QueueSlot.id))) or 0)
    duplicate_count = _duplicate_slot_count(slot_rows)
    report_counts = (report or {}).get("violations") or {}

    return {
        "generated_at": _iso(now),
        "counts": {
            "campaigns": int(await session.scalar(select(func.count(Campaign.id))) or 0),
            "inboxes": int(await session.scalar(select(func.count(Inbox.id))) or 0),
            "slots": total_slots,
            "campaign_leads": int(
                await session.scalar(select(func.count(CampaignLead.id))) or 0
            ),
        },
        "campaigns": [
            {
                "campaign_hash": _hash_id(salt, campaign.id),
                "sending_days": [int(day) for day in (campaign.sending_days or [])],
                "sending_hours_start": campaign.sending_hours_start,
                "sending_hours_end": campaign.sending_hours_end,
                "timezone": campaign.timezone if _tz(campaign.timezone) else "UTC",
                "priority": int(campaign.priority or 0),
                "paused": bool(campaign.paused),
                "wait_minutes_between": int(campaign.wait_minutes_between or 0),
                "custom_sequence_mode": campaign.custom_sequence_mode,
                "stop_on_reply": bool(getattr(campaign, "stop_on_reply", True)),
                "match_lead_provider": bool(getattr(campaign, "match_lead_provider", False)),
                "add_unsubscribe_header": bool(
                    getattr(campaign, "add_unsubscribe_header", True)
                ),
                "step_waits": step_waits.get(campaign.id, [])[:50],
                "status_counts": status_counts.get(campaign.id, {}),
                "interest_counts": interest_counts.get(campaign.id, {}),
                "sending_paused_count": paused_by_campaign.get(campaign.id, 0),
                "inbox_count": inboxes_by_campaign.get(campaign.id, 0),
            }
            for campaign in campaigns
        ],
        "inboxes": [
            {
                "inbox_hash": _hash_id(salt, inbox.id),
                "provider": inbox.provider,
                "paused": bool(inbox.paused),
                "capacity": int(inbox.max_emails_per_day or 0),
                "effective_capacity_today": int(
                    compute_effective_daily_limit(inbox, today)
                ),
                "min_gap_minutes": int(inbox.wait_minutes_between or 0),
                "max_jitter_seconds": int(getattr(inbox, "max_jitter_seconds", 0) or 0),
                "ramp_up_enabled": bool(getattr(inbox, "ramp_up_enabled", False)),
                "ramp_up_start": int(getattr(inbox, "ramp_up_start", 0) or 0),
                "ramp_up_step_size": int(getattr(inbox, "ramp_up_step_size", 0) or 0),
                "ramp_up_period_days": int(getattr(inbox, "ramp_up_period_days", 0) or 0),
                "ramp_up_age_days": (
                    (now - inbox.ramp_up_started_at).days
                    if getattr(inbox, "ramp_up_started_at", None) is not None
                    else None
                ),
                "used_by_day_bucket": dict(used_by_inbox_bucket.get(inbox.id, {})),
            }
            for inbox in inboxes
        ],
        "queue": {
            "mode": mode,
            "horizon_days": int(horizon_days),
            "audit_truncated": bool((report or {}).get("truncated")),
            "repair_pending": bool((report or {}).get("repair_pending")),
            "global_recalc_age_hours": (
                round((now - finished_at).total_seconds() / 3600, 1)
                if finished_at is not None
                else None
            ),
            "durable_backlog": durable_backlog,
            "eligible_enrollments": eligible_enrollments,
            "lead_providers": lead_providers,
            "capacity_window": int((efficiency or {}).get("capacity") or 0),
            "placed_window": int((efficiency or {}).get("placed") or 0),
            "utilization_pct": int((efficiency or {}).get("utilization_pct") or 0),
            "unscheduled_due": int((efficiency or {}).get("unscheduled_due") or 0),
            "volume_ok": bool((efficiency or {}).get("volume_ok")),
        },
        "slots": {
            "total": total_slots,
            "scanned": len(slot_rows),
            "by_day_bucket": dict(by_bucket),
            "by_sequence_index": by_sequence,
            "duplicates": duplicate_count,
            "missing_next_step": int(report_counts.get("missing_next_step", 0)),
        },
        "sample": sample,
    }


async def _prune_incidents(session: AsyncSession) -> None:
    cutoff = time_provider.utcnow() - timedelta(days=INCIDENT_RETENTION_DAYS)
    old_ids = (
        await session.execute(
            select(QueueIncident.id)
            .where(QueueIncident.created_at < cutoff)
            .order_by(QueueIncident.created_at)
            .limit(INCIDENT_PRUNE_BATCH)
        )
    ).scalars().all()
    if old_ids:
        await session.execute(delete(QueueIncident).where(QueueIncident.id.in_(old_ids)))

    total = int(await session.scalar(select(func.count(QueueIncident.id))) or 0)
    excess = min(max(total - INCIDENT_MAX_ROWS, 0), INCIDENT_PRUNE_BATCH)
    if excess:
        excess_ids = (
            await session.execute(
                select(QueueIncident.id)
                .order_by(QueueIncident.created_at.asc())
                .limit(excess)
            )
        ).scalars().all()
        if excess_ids:
            await session.execute(
                delete(QueueIncident).where(QueueIncident.id.in_(excess_ids))
            )


async def _upsert_incident(
    session: AsyncSession, report: dict, mode: str, snapshot: dict
) -> QueueIncident:
    codes = set(report["codes"])
    error = {"error_type": report["error_type"]} if report.get("error_type") else {}
    open_incidents = (
        await session.execute(
            select(QueueIncident)
            .where(QueueIncident.resolved.is_(False))
            .order_by(QueueIncident.created_at.desc())
            .limit(20)
        )
    ).scalars().all()
    for incident in open_incidents:
        if set(incident.reason_codes or []) == codes:
            incident.severity = report["severity"]
            incident.mode = mode
            incident.after_snapshot = snapshot
            incident.details = {
                **(incident.details or {}),
                "last_seen_at": report["generated_at"],
                "counts": report["violations"],
                **error,
            }
            await session.flush()
            return incident

    incident = QueueIncident(
        severity=report["severity"],
        reason_codes=report["codes"],
        before_snapshot=snapshot,
        after_snapshot=None,
        mode=mode,
        resolved=False,
        app_version=_app_version(),
        details={
            "first_seen_at": report["generated_at"],
            "counts": report["violations"],
            **error,
        },
    )
    session.add(incident)
    await session.flush()
    return incident


async def _resolve_open_incidents(session: AsyncSession, snapshot: dict) -> int:
    open_incidents = (
        await session.execute(
            select(QueueIncident)
            .where(QueueIncident.resolved.is_(False))
            .order_by(QueueIncident.created_at.desc())
            .limit(50)
        )
    ).scalars().all()
    now = time_provider.utcnow()
    for incident in open_incidents:
        incident.resolved = True
        incident.resolved_at = now
        incident.after_snapshot = snapshot
        incident.details = {**(incident.details or {}), "resolved_at": _iso(now)}
    if open_incidents:
        await session.flush()
    return len(open_incidents)


def _app_version() -> str:
    try:
        from app.telemetry import app_version

        return app_version()[:64]
    except Exception:
        return "unknown"


def _health_score(report: dict) -> tuple:
    """Lower is better: broken rules, then demand left unscheduled, then slots placed.

    ``sending_stalled`` is excluded: a rebuild moves overdue slots without
    fixing why they did not send.  ``slot_beyond_horizon`` is excluded: it
    is the storage bound of whichever engine wrote the queue, and the classic
    trial writes the full legacy horizon by design.  Counting it would make a
    trial look better than the queue it replaced and manufacture wins.
    """
    violations = report.get("violations") or {}
    rule_violations = sum(
        int(count)
        for code, count in violations.items()
        if code not in ("slot_beyond_horizon", "sending_stalled")
    )
    efficiency = report.get("efficiency") or {}
    return (
        rule_violations,
        int(efficiency.get("unscheduled_due") or 0),
        -int(efficiency.get("placed") or 0),
    )


async def _repair_pending(session: AsyncSession) -> bool:
    """True while a rebuild is queued/running, or has just finished.

    A mutation enqueues a rebuild; until it runs the queue legitimately still
    shows the old placement.  Acting on that is what made the latch trip on a
    healthy install.
    """
    active = int(
        await session.scalar(
            select(func.count(BackgroundJob.id)).where(
                BackgroundJob.kind.in_(("recalculate_global", "recalculate_campaign")),
                BackgroundJob.status.in_(("queued", "running")),
            )
        )
        or 0
    )
    if active:
        return True

    grace = timedelta(minutes=_repair_grace_minutes())
    if not grace:
        return False
    finished = _parse_iso(await get_setting(session, GLOBAL_RECALC_FINISHED_AT_KEY))
    return finished is not None and time_provider.utcnow() - finished < grace


async def _trial_due(session: AsyncSession) -> bool:
    last = _parse_iso(await get_setting(session, QUEUE_AUDIT_LAST_REPAIR_AT_KEY))
    if last is None:
        return True
    return time_provider.utcnow() - last >= timedelta(minutes=_repair_cooldown_minutes())


async def _trial_legacy_rebuild(session: AsyncSession, before: dict) -> dict:
    """Run the full-horizon rebuild, keep it only when it scores better.

    The rebuild happens in one transaction: readers keep the current queue until
    the commit, and a rejected trial rolls back instead of rebuilding twice.
    The result is scored with the legacy horizon: the classic engine
    materializes every step, so v2's shorter window would count the trial's own
    legal slots as violations and reject every repair.
    """
    from app.queue_classic import rebuild_classic
    from app.queue_logic import LEGACY_QUEUE_HORIZON_DAYS

    result = {
        "applied": False,
        "before": list(_health_score(before)),
        "after": None,
        "slots": None,
        "error": None,
    }
    await session.commit()

    try:
        stats = await rebuild_classic(session, commit=False)
        after = await run_audit(
            session, record_state=False, horizon_days=LEGACY_QUEUE_HORIZON_DAYS
        )
        improved = _health_score(after) < _health_score(before)
        result["after"] = list(_health_score(after))
        result["slots"] = stats.get("total_slots")
        result["applied"] = bool(improved)
        if improved:
            await session.commit()
        else:
            await session.rollback()
    except Exception as exc:
        await session.rollback()
        log.exception("queue audit: legacy trial failed")
        result["error"] = type(exc).__name__

    return result


def _win_stamps(raw: str | None) -> list[str]:
    try:
        stamps = json.loads(raw) if raw else []
    except (TypeError, ValueError):
        return []
    return [stamp for stamp in stamps if isinstance(stamp, str)]


async def recent_legacy_wins(session: AsyncSession) -> int:
    """Wins inside the rolling window; the latch threshold counts these."""
    cutoff = time_provider.utcnow() - timedelta(days=_fallback_window_days())
    wins = 0
    for stamp in _win_stamps(await get_setting(session, QUEUE_AUDIT_LEGACY_WINS_KEY)):
        parsed = _parse_iso(stamp)
        if parsed is not None and parsed >= cutoff:
            wins += 1
    return wins


async def _record_legacy_win(session: AsyncSession) -> int:
    cutoff = time_provider.utcnow() - timedelta(days=_fallback_window_days())
    stamps = [
        stamp
        for stamp in _win_stamps(await get_setting(session, QUEUE_AUDIT_LEGACY_WINS_KEY))
        if (parsed := _parse_iso(stamp)) is not None and parsed >= cutoff
    ]
    stamps.append(_iso(time_provider.utcnow()))
    await put_setting(session, QUEUE_AUDIT_LEGACY_WINS_KEY, json.dumps(stamps[-50:]))
    return len(stamps)


async def _repair_failed(session: AsyncSession) -> bool:
    """A recent failed rebuild with no later success is proof the repair path is broken.

    Bounded like the ``global_rebuild_failed`` audit code (24 h) and by the
    operator's last clear, so a stale failure cannot re-latch an install that
    was just switched back to v2.
    """
    now = time_provider.utcnow()
    last_failed = await session.scalar(
        select(func.max(BackgroundJob.created_at)).where(
            BackgroundJob.kind == "recalculate_global",
            BackgroundJob.status == "failed",
            BackgroundJob.created_at >= now - timedelta(hours=24),
        )
    )
    if last_failed is None:
        return False
    last_completed = await session.scalar(
        select(func.max(BackgroundJob.finished_at)).where(
            BackgroundJob.kind == "recalculate_global",
            BackgroundJob.status == "completed",
            BackgroundJob.finished_at.is_not(None),
        )
    )
    if last_completed is not None and last_completed >= last_failed:
        return False
    cleared_at = _parse_iso(await get_setting(session, QUEUE_AUDIT_LATCH_CLEARED_AT_KEY))
    return cleared_at is None or last_failed > cleared_at


async def record_mode_switch(
    session: AsyncSession,
    from_mode: str,
    to_mode: str,
    *,
    source: str,
    snapshot: dict | None = None,
) -> QueueIncident:
    """Record a mode change as an info event (never counted as unresolved)."""
    now = time_provider.utcnow()
    event = QueueIncident(
        severity="info",
        reason_codes=["mode_switched_to_legacy"] if to_mode == MODE_LEGACY else [],
        before_snapshot=snapshot,
        after_snapshot=None,
        mode=to_mode,
        resolved=True,
        resolved_at=now,
        app_version=_app_version(),
        details={"event": "mode_switch", "from": from_mode, "to": to_mode, "source": source},
    )
    session.add(event)
    await session.flush()
    return event


async def _maybe_fallback(
    session: AsyncSession,
    mode: str,
    snapshot: dict,
    incident: QueueIncident,
    trial: dict | None,
) -> bool:
    """Latch to legacy once the trials prove it is the better engine here."""
    if mode != MODE_V2 or not LEGACY_AVAILABLE:
        return False
    if (await get_setting(session, QUEUE_AUDIT_LEGACY_LATCHED_KEY) or "") == "1":
        return False

    wins = await recent_legacy_wins(session)
    if wins >= _fallback_wins():
        trigger = "legacy_better"
    elif await _repair_failed(session):
        trigger = "repair_failed"
    else:
        return False

    await set_mode(session, MODE_LEGACY)
    await put_setting(session, QUEUE_AUDIT_LEGACY_LATCHED_KEY, "1")
    switch = await record_mode_switch(
        session, mode, MODE_LEGACY, source="audit_fallback", snapshot=snapshot
    )
    switch.details = {
        **(switch.details or {}),
        "trigger": trigger,
        "legacy_wins": wins,
        "reason_codes": list(incident.reason_codes or []),
        "trial": trial,
    }
    await session.flush()
    log.warning(
        "queue audit: latched to legacy engine (trigger=%s wins=%s)",
        trigger,
        wins,
    )
    return True


async def enqueue_audit_job() -> None:
    """Queue one durable audit run.  Fail-open: a scheduler tick never raises."""
    try:
        from app.durable_jobs import enqueue_job_in_new_session

        await enqueue_job_in_new_session(
            AUDIT_JOB_KIND,
            dedupe_key="queue_audit",
            max_attempts=2,
        )
    except Exception:
        log.warning("queue audit: could not enqueue audit job", exc_info=True)


async def handle_audit_job(session: AsyncSession, payload: dict[str, Any]) -> None:
    """Durable handler: audit, record, repair in v2/repair mode, then fall back."""
    try:
        mode = await get_mode(session)
        report = await run_audit(session)

        if report.get("violated"):
            repair_pending = await _repair_pending(session)
            report["repair_pending"] = repair_pending
            snapshot = await build_snapshot(session, report)
            incident = await _upsert_incident(session, report, mode, snapshot)
            incident_id = incident.id
            await _prune_incidents(session)

            trial = None
            if (
                mode == MODE_V2
                and not repair_pending
                and audit_mode() == "repair"
                and await _trial_due(session)
            ):
                trial = await _trial_legacy_rebuild(session, report)
                incident = await session.get(QueueIncident, incident_id)
                wins = await recent_legacy_wins(session)
                if trial["applied"]:
                    wins = await _record_legacy_win(session)
                    await _bump_repairs(session)
                await put_setting(
                    session, QUEUE_AUDIT_LAST_REPAIR_AT_KEY, _iso(time_provider.utcnow())
                )
                incident.details = {
                    **(incident.details or {}),
                    "trial": trial,
                    "legacy_wins": wins,
                }
                await session.flush()

            if mode == MODE_V2 and not repair_pending:
                await _maybe_fallback(session, mode, snapshot, incident, trial)
        else:
            snapshot = await build_snapshot(session, report)
            await _resolve_open_incidents(session, snapshot)
            await _prune_incidents(session)

        await session.flush()
    except Exception as exc:
        # The worker commits after this returns; swallow so an audit bug cannot
        # become a failing job that retries forever.
        log.exception("queue audit job failed")
        try:
            await session.rollback()
            now = time_provider.utcnow()
            session.add(
                QueueIncident(
                    severity="critical",
                    reason_codes=["queue_audit_error"],
                    mode=await get_mode(session),
                    resolved=False,
                    app_version=_app_version(),
                    details={"error_type": type(exc).__name__, "last_seen_at": _iso(now)},
                )
            )
            await session.flush()
        except Exception:
            log.debug("queue audit: could not record job failure", exc_info=True)
