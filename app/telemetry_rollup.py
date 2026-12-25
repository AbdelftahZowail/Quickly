"""Read-only aggregation of local usage into the telemetry payload shape.

Everything is computed from this instance's own tables — no external calls.
Where the app stores current state rather than timestamped events, the value is
either derived by joining the event's own timestamp or sent as ``null`` rather
than guessed.
"""
from __future__ import annotations

import re
from datetime import date, datetime, timedelta, timezone

from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import (
    BackgroundJob,
    APIKey,
    Campaign,
    CampaignLead,
    EmailClick,
    EmailLog,
    EmailOpen,
    Inbox,
    Lead,
    LeadReply,
    QueueIncident,
    QueueSlot,
    Sequence,
    SequenceVariant,
    User,
    Webhook,
)
from app.settings_manager import settings

# interest_status values that are not real replies for reporting (matches
# /api/analytics/daily).
_NON_REPLY_INTERESTS = ("out_of_office", "auto_reply")


async def _scalar(db: AsyncSession, stmt, default=0):
    value = (await db.execute(stmt)).scalar()
    return default if value is None else value


async def _count(db: AsyncSession, model) -> int:
    return int(await _scalar(db, select(func.count()).select_from(model)))


async def _exists(db: AsyncSession, model) -> bool:
    return bool(await _count(db, model))


async def _min_dt(db: AsyncSession, column):
    return await _scalar(db, select(func.min(column)), None)


def _iso(value: datetime) -> str:
    return value.isoformat() + "Z"


_ERROR_TYPE_RE = re.compile(r"^([A-Z][A-Za-z0-9_.]{0,120}): ")


async def error_counts(db: AsyncSession, days: int = 7) -> list[dict]:
    """Exception-class counts for failed durable jobs and queue audits.

    Only the class name leaves the machine; messages are dropped because they
    embed SQL and lead data.
    """
    cutoff = datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(days=days)
    rows = (
        await db.execute(
            select(
                BackgroundJob.last_error,
                BackgroundJob.finished_at,
                BackgroundJob.updated_at,
            )
            .where(
                BackgroundJob.status == "failed",
                BackgroundJob.finished_at.is_not(None),
                BackgroundJob.finished_at >= cutoff,
            )
            .order_by(BackgroundJob.finished_at.desc())
            .limit(2000)
        )
    ).all()

    counts: dict[str, dict] = {}
    for error, finished_at, updated_at in rows:
        match = _ERROR_TYPE_RE.match((error or "").strip())
        if match is None:
            continue
        name = match.group(1)
        seen = finished_at or updated_at
        entry = counts.get(name)
        if entry is None:
            counts[name] = {"type": name, "count": 1, "last_seen": _iso(seen)}
            continue
        entry["count"] += 1
        if seen is not None and _iso(seen) > entry["last_seen"]:
            entry["last_seen"] = _iso(seen)

    incidents = (
        await db.execute(
            select(QueueIncident.created_at, QueueIncident.details)
            .where(or_(QueueIncident.created_at >= cutoff, QueueIncident.resolved.isnot(True)))
            .order_by(QueueIncident.created_at.desc())
            .limit(500)
        )
    ).all()
    for created_at, details in incidents:
        details = details or {}
        error_type = details.get("error_type")
        if not isinstance(error_type, str) or not error_type.isidentifier():
            continue
        # A crash that keeps happening updates one incident in place.
        try:
            seen = datetime.fromisoformat(str(details.get("last_seen_at")).removesuffix("Z"))
        except ValueError:
            seen = created_at
        if seen < cutoff:
            continue
        name = f"QueueAudit.{error_type}"
        entry = counts.setdefault(name, {"type": name, "count": 0, "last_seen": _iso(seen)})
        entry["count"] += 1
        entry["last_seen"] = max(entry["last_seen"], _iso(seen))

    return sorted(counts.values(), key=lambda item: -item["count"])[:20]


async def heartbeat_stats(db: AsyncSession) -> dict:
    from app.queue_mode import get_mode

    first_user = await _min_dt(db, User.created_at)
    uptime_days = max(0, (datetime.utcnow() - first_user).days) if first_user else 0
    return {
        "leads_count": await _count(db, Lead),
        "campaigns_count": await _count(db, Campaign),
        "inboxes_count": await _count(db, Inbox),
        "uptime_days": uptime_days,
        "queue_mode": await get_mode(db),
        "queue_incidents": int(
            await _scalar(
                db,
                select(func.count())
                .select_from(QueueIncident)
                .where(QueueIncident.resolved.is_(False)),
                0,
            )
        ),
    }


async def _daily_counts(db: AsyncSession, column, start: datetime, end: datetime) -> dict:
    rows = (
        await db.execute(
            select(func.date(column).label("day"), func.count().label("n"))
            .where(column >= start, column < end)
            .group_by(func.date(column))
        )
    ).all()
    # PostgreSQL returns datetime.date here; SQLite's CAST(... AS DATE) returns
    # a string. Normalize both forms so the same payload is produced in tests,
    # development, and production.
    return {
        (row.day if isinstance(row.day, date) else datetime.fromisoformat(str(row.day)).date()): int(row.n)
        for row in rows
    }


async def daily_counters(db: AsyncSession, days: int = 7) -> list[dict]:
    """Per-day outcome counters for the last *days* days (today included)."""
    today = datetime.now(timezone.utc).date()
    start = datetime.combine(today - timedelta(days=days - 1), datetime.min.time())
    end = datetime.combine(today + timedelta(days=1), datetime.min.time())

    sent = await _daily_counts(db, EmailLog.sent_at, start, end)
    opened = await _daily_counts(db, EmailOpen.opened_at, start, end)
    clicked = await _daily_counts(db, EmailClick.clicked_at, start, end)

    # Replies per day, plus how many of those leads currently carry each AI
    # label. The label is current state, not a historical event, so this reads
    # as "replies that day whose lead is now labelled X".
    reply_rows = (
        await db.execute(
            select(
                func.date(LeadReply.replied_at).label("day"),
                func.count().label("total"),
                func.count()
                .filter(CampaignLead.interest_status == "interested")
                .label("positive"),
                func.count()
                .filter(CampaignLead.interest_status == "not_interested")
                .label("negative"),
            )
            .join(
                CampaignLead,
                (LeadReply.lead_id == CampaignLead.lead_id)
                & (LeadReply.campaign_id == CampaignLead.campaign_id),
            )
            .where(
                LeadReply.replied_at >= start,
                LeadReply.replied_at < end,
                or_(
                    CampaignLead.interest_status.is_(None),
                    CampaignLead.interest_status.notin_(_NON_REPLY_INTERESTS),
                ),
            )
            .group_by(func.date(LeadReply.replied_at))
        )
    ).all()
    def _day(value) -> date:
        return value if isinstance(value, date) else datetime.fromisoformat(str(value)).date()

    replies = {_day(row.day): int(row.total) for row in reply_rows}
    positive = {_day(row.day): int(row.positive) for row in reply_rows}
    negative = {_day(row.day): int(row.negative) for row in reply_rows}

    classifier_on = bool(
        await _scalar(
            db,
            select(func.count())
            .select_from(CampaignLead)
            .where(CampaignLead.interest_status.is_not(None)),
            0,
        )
    )

    rows: list[dict] = []
    day = today - timedelta(days=days - 1)
    while day <= today:
        rows.append(
            {
                "date": day.isoformat(),
                "emails_sent": sent.get(day, 0),
                "opened": opened.get(day, 0),
                "clicked": clicked.get(day, 0),
                "replies": replies.get(day, 0),
                "replies_positive": positive.get(day, 0) if classifier_on else None,
                "replies_negative": negative.get(day, 0) if classifier_on else None,
                # The app flips enrollment_status with no timestamp, so a
                # per-day bounce/unsubscribe count cannot be derived honestly.
                "bounced": None,
                "unsubscribes": None,
                # No per-day send-failure counter exists yet.
                "send_failures": None,
            }
        )
        day += timedelta(days=1)
    return rows


async def activation_events(db: AsyncSession) -> list[dict]:
    """One-time milestones. Re-sent each payload; the hub de-duplicates."""
    events: list[dict] = []

    def add(name: str, occurred_at, provider: str | None = None) -> None:
        if not occurred_at:
            return
        event = {"name": name, "occurred_at": _iso(occurred_at)}
        if provider:
            event["provider"] = provider
        events.append(event)

    add("setup_completed", await _min_dt(db, User.created_at))

    first_inbox = (
        await db.execute(
            select(Inbox.created_at, Inbox.provider).order_by(Inbox.created_at).limit(1)
        )
    ).first()
    if first_inbox:
        add("first_inbox_connected", first_inbox.created_at, first_inbox.provider)

    add("first_lead_imported", await _min_dt(db, Lead.created_at))
    add("first_campaign_created", await _min_dt(db, Campaign.created_at))
    add("first_email_sent", await _min_dt(db, EmailLog.sent_at))
    add("first_reply_received", await _min_dt(db, LeadReply.replied_at))

    first_classified = await _scalar(
        db,
        select(func.min(LeadReply.replied_at))
        .join(
            CampaignLead,
            (LeadReply.lead_id == CampaignLead.lead_id)
            & (LeadReply.campaign_id == CampaignLead.campaign_id),
        )
        .where(CampaignLead.interest_status.is_not(None)),
        None,
    )
    add("first_ai_classification", first_classified)

    add("first_webhook", await _min_dt(db, Webhook.created_at))
    return events


async def feature_flags(db: AsyncSession) -> list[dict]:
    flags: list[dict] = []

    def add(name: str, used: bool) -> None:
        if used:
            flags.append({"name": name, "used": True})

    classifier_used = bool(
        await _scalar(
            db,
            select(func.count())
            .select_from(CampaignLead)
            .where(CampaignLead.interest_status.is_not(None)),
            0,
        )
    )
    add("ai_classifier", classifier_used)
    add("sequences", await _exists(db, Sequence))
    add("ab_variants", await _exists(db, SequenceVariant))
    add("scheduling", await _exists(db, QueueSlot))
    add("test_mode", bool(settings.test_mode))
    add("webhooks", await _exists(db, Webhook))
    add("api_keys", await _exists(db, APIKey))
    return flags


SNAPSHOT_CAMPAIGN_LIMIT = 8
SNAPSHOT_INBOX_LIMIT = 8
SNAPSHOT_SAMPLE_LIMIT = 5
SNAPSHOT_INCIDENT_LIMIT = 2

# Whitelisted snapshot fields: an unexpected key can never be forwarded.
SNAPSHOT_COUNT_FIELDS = ("campaigns", "inboxes", "slots", "campaign_leads")
SNAPSHOT_CAMPAIGN_FIELDS = (
    "campaign_hash",
    "sending_days",
    "sending_hours_start",
    "sending_hours_end",
    "timezone",
    "priority",
    "paused",
    "wait_minutes_between",
    "custom_sequence_mode",
    "stop_on_reply",
    "match_lead_provider",
    "add_unsubscribe_header",
    "step_waits",
    "status_counts",
    "interest_counts",
    "sending_paused_count",
    "inbox_count",
)
SNAPSHOT_INBOX_FIELDS = (
    "inbox_hash",
    "provider",
    "paused",
    "capacity",
    "effective_capacity_today",
    "min_gap_minutes",
    "max_jitter_seconds",
    "ramp_up_enabled",
    "ramp_up_start",
    "ramp_up_step_size",
    "ramp_up_period_days",
    "ramp_up_age_days",
    "used_by_day_bucket",
)

SNAPSHOT_QUEUE_FIELDS = (
    "mode",
    "horizon_days",
    "audit_truncated",
    "repair_pending",
    "global_recalc_age_hours",
    "durable_backlog",
    "eligible_enrollments",
    "lead_providers",
    "capacity_window",
    "placed_window",
    "utilization_pct",
    "unscheduled_due",
    "volume_ok",
)
SNAPSHOT_SLOT_FIELDS = (
    "total",
    "scanned",
    "by_day_bucket",
    "by_sequence_index",
    "duplicates",
    "missing_next_step",
)
SNAPSHOT_SAMPLE_FIELDS = (
    "lead_hash",
    "campaign_hash",
    "sequence_index",
    "inbox_hash",
    "day_offset",
    "position",
    "status",
    "interest",
)


def _pick(row, fields) -> dict:
    return {field: row[field] for field in fields if field in row}


def _compact_snapshot(snapshot) -> dict | None:
    """Bounded structural projection of an incident snapshot.

    Snapshots are hashed at creation (install-salted ids, no emails, names,
    subjects, bodies or custom data); this keeps only whitelisted fields and
    truncates the lists for the wire.
    """
    if not isinstance(snapshot, dict):
        return None
    campaigns = [row for row in (snapshot.get("campaigns") or []) if isinstance(row, dict)]
    inboxes = [row for row in (snapshot.get("inboxes") or []) if isinstance(row, dict)]
    sample = [row for row in (snapshot.get("sample") or []) if isinstance(row, dict)]
    slots = snapshot.get("slots") if isinstance(snapshot.get("slots"), dict) else {}
    counts = snapshot.get("counts") if isinstance(snapshot.get("counts"), dict) else {}
    queue = snapshot.get("queue") if isinstance(snapshot.get("queue"), dict) else {}
    return {
        "generated_at": snapshot.get("generated_at"),
        "counts": _pick(counts, SNAPSHOT_COUNT_FIELDS),
        "campaigns": [_pick(row, SNAPSHOT_CAMPAIGN_FIELDS) for row in campaigns[:SNAPSHOT_CAMPAIGN_LIMIT]],
        "inboxes": [_pick(row, SNAPSHOT_INBOX_FIELDS) for row in inboxes[:SNAPSHOT_INBOX_LIMIT]],
        "slots": _pick(slots, SNAPSHOT_SLOT_FIELDS),
        "queue": _pick(queue, SNAPSHOT_QUEUE_FIELDS),
        "sample": [_pick(row, SNAPSHOT_SAMPLE_FIELDS) for row in sample[:SNAPSHOT_SAMPLE_LIMIT]],
    }


def _incident_view(incident: QueueIncident, include_structure: bool = False) -> dict:
    """Telemetry-safe projection: codes, timestamps and a bounded structure sample."""
    from app.queue_audit import REASON_CODES

    codes = [
        code
        for code in (incident.reason_codes or [])
        if isinstance(code, str) and code in REASON_CODES
    ][:8]
    view = {
        "created_at": _iso(incident.created_at),
        "severity": incident.severity,
        "reason_codes": codes,
        "resolved": bool(incident.resolved),
        "mode": incident.mode,
    }
    if include_structure:
        view["before"] = _compact_snapshot(incident.before_snapshot)
        view["after"] = _compact_snapshot(incident.after_snapshot)
    return view


async def queue_audit_stats(db: AsyncSession) -> dict:
    """Queue mode, audit counters and the last incidents (bounded)."""
    from app.queue_audit import REASON_CODES, read_audit_state
    from app.queue_mode import get_mode

    state = await read_audit_state(db)
    cutoff = (datetime.now(timezone.utc).date() - timedelta(days=6)).isoformat()
    runs = violations = repairs = 0
    by_code: dict[str, int] = {}
    for day, row in state.get("days", {}).items():
        if day < cutoff:
            continue
        runs += int(row.get("runs") or 0)
        violations += int(row.get("violations") or 0)
        repairs += int(row.get("repairs") or 0)
        for code, count in (row.get("by_code") or {}).items():
            if code in REASON_CODES:
                by_code[code] = by_code.get(code, 0) + int(count)
    by_code = {code: by_code[code] for code in sorted(by_code)[:16]}

    unresolved = int(
        await _scalar(
            db,
            select(func.count())
            .select_from(QueueIncident)
            .where(QueueIncident.resolved.is_(False)),
            0,
        )
    )
    recent = (
        await db.execute(
            select(QueueIncident)
            .order_by(QueueIncident.created_at.desc(), QueueIncident.id.desc())
            .limit(50)
        )
    ).scalars().all()
    mode_switched = [
        {
            "at": _iso(incident.created_at),
            "from": (incident.details or {}).get("from"),
            "to": (incident.details or {}).get("to"),
        }
        for incident in recent
        if (incident.details or {}).get("event") == "mode_switch"
    ][:5]

    return {
        "mode": await get_mode(db),
        "audit": {
            "runs": runs,
            "violations": violations,
            "repairs": repairs,
            "last_audit_at": state.get("last_run_at"),
            "last_result": state.get("last_result"),
            "by_code": by_code,
        },
        "unresolved_incidents": unresolved,
        "incidents": [
            _incident_view(incident, include_structure=index < SNAPSHOT_INCIDENT_LIMIT)
            for index, incident in enumerate(recent[:5])
        ],
        "mode_switched": mode_switched,
    }
