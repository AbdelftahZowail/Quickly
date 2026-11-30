"""Fail-safe: shadow mode, legacy trial scoring and the win-count latch.

Policy under test: the audit never repairs blindly.  In ``repair`` mode it runs
the full-horizon (legacy) rebuild in one transaction, keeps it only when the
queue health score improves, counts each accepted win, and latches the install
to legacy once those wins reach the threshold.  Incidents alone never latch.
"""
from __future__ import annotations

from datetime import datetime, timedelta

import pytest
from sqlalchemy import delete, func, select

from app.app_settings import GLOBAL_RECALC_FINISHED_AT_KEY, get_setting, put_setting
from app.models import BackgroundJob, QueueIncident, QueueSlot
from app.queue_audit import _trial_legacy_rebuild, handle_audit_job, run_audit
from app import queue_audit
from app.queue_mode import MODE_LEGACY, MODE_V2, get_mode
from tests.conftest import (
    make_campaign,
    make_campaign_inbox,
    make_campaign_lead,
    make_inbox,
    make_lead,
    make_queue_slot,
    make_sequence,
)


def _future_slot(days: int = 1) -> datetime:
    return (datetime.utcnow() + timedelta(days=days)).replace(
        hour=10, minute=0, second=0, microsecond=0
    )


async def _scenario(session, *, email="failsafe@example.com"):
    campaign = await make_campaign(session, name="Failsafe")
    campaign.sending_days = [0, 1, 2, 3, 4, 5, 6]
    campaign.sending_hours_start = "00:00"
    campaign.sending_hours_end = "23:59"
    campaign.timezone = "UTC"
    inbox = await make_inbox(session, email=email, max_emails_per_day=50, wait_minutes_between=0)
    await make_campaign_inbox(session, campaign.id, inbox.id)
    await make_sequence(session, campaign.id, position=0)
    lead = await make_lead(session, email=f"fs-{email}")
    cl = await make_campaign_lead(session, campaign.id, lead.id)
    await make_queue_slot(session, cl.id, inbox.id, 0, _future_slot())
    await put_setting(
        session, GLOBAL_RECALC_FINISHED_AT_KEY, datetime.utcnow().isoformat() + "Z"
    )
    return campaign, inbox, cl


async def _inject_violation(session, inbox, cl):
    """A slot on a paused inbox: a rule break the rebuild removes."""
    await session.execute(delete(QueueSlot))
    await make_queue_slot(session, cl.id, inbox.id, 0, _future_slot())
    inbox.paused = True
    await session.flush()


async def _slot_ids(session) -> list[int]:
    return list((await session.execute(select(QueueSlot.id).order_by(QueueSlot.id))).scalars().all())


def _repair_env(monkeypatch, **env):
    monkeypatch.setenv("QUICKLY_QUEUE_AUDIT_MODE", "repair")
    monkeypatch.setenv("QUICKLY_QUEUE_AUDIT_REPAIR_GRACE_MINUTES", "0")
    monkeypatch.setenv("QUICKLY_QUEUE_AUDIT_EMERGENCY_COOLDOWN_MINUTES", "0")
    for key, value in env.items():
        monkeypatch.setenv(key, str(value))


@pytest.mark.asyncio
async def test_shadow_mode_records_without_trial_or_switch(session, monkeypatch):
    monkeypatch.setenv("QUICKLY_QUEUE_AUDIT_MODE", "shadow")
    _campaign, inbox, cl = await _scenario(session)
    await _inject_violation(session, inbox, cl)
    before = await _slot_ids(session)

    await handle_audit_job(session, {})
    await session.commit()

    incident = await session.scalar(select(QueueIncident).order_by(QueueIncident.id.desc()))
    assert incident is not None
    assert incident.resolved is False
    assert "slot_inbox_paused" in incident.reason_codes
    assert incident.before_snapshot is not None
    assert await _slot_ids(session) == before, "shadow mode must not touch the queue"
    assert await get_mode(session) == MODE_V2


@pytest.mark.asyncio
async def test_repair_mode_applies_a_better_legacy_trial(session, monkeypatch):
    _repair_env(monkeypatch)
    _campaign, inbox, cl = await _scenario(session)
    await _inject_violation(session, inbox, cl)
    await session.commit()

    await handle_audit_job(session, {})
    await session.commit()

    incident = await session.scalar(select(QueueIncident).order_by(QueueIncident.id.desc()))
    trial = (incident.details or {}).get("trial") or {}
    assert trial.get("applied") is True, trial
    assert trial.get("error") is None
    assert trial["after"] < trial["before"], "a win must improve the score"
    assert (incident.details or {}).get("legacy_wins") == 1

    report = await run_audit(session)
    assert not report["violated"], report["codes"]
    assert await get_mode(session) == MODE_V2


@pytest.mark.asyncio
async def test_trial_is_rolled_back_when_it_does_not_improve(session, monkeypatch):
    _repair_env(monkeypatch)
    await _scenario(session)
    await session.commit()
    before_ids = await _slot_ids(session)
    report = await run_audit(session)
    assert not report["violated"]

    trial = await _trial_legacy_rebuild(session, report)
    await session.commit()

    assert trial["applied"] is False
    assert trial["after"] == trial["before"]
    assert await _slot_ids(session) == before_ids, "a rejected trial must not disturb the queue"


@pytest.mark.asyncio
async def test_legacy_wins_latch_once(session, monkeypatch):
    _repair_env(monkeypatch, QUICKLY_QUEUE_AUDIT_FALLBACK_WINS="2")
    campaign, inbox, cl = await _scenario(session)
    await session.commit()

    for _ in range(2):
        await _inject_violation(session, inbox, cl)
        await session.commit()
        await handle_audit_job(session, {})
        await session.commit()

    assert await get_mode(session) == MODE_LEGACY
    assert (await get_setting(session, "queue_audit_legacy_latched")) == "1"

    switches = [
        row
        for row in (await session.execute(select(QueueIncident))).scalars().all()
        if "mode_switched_to_legacy" in (row.reason_codes or [])
    ]
    assert len(switches) == 1
    assert (switches[0].details or {}).get("trigger") == "legacy_better"
    assert (switches[0].details or {}).get("legacy_wins") == 2

    # Still violating after the latch: no second switch, no further trials.
    await _inject_violation(session, inbox, cl)
    await session.commit()
    await handle_audit_job(session, {})
    await session.commit()
    switches_again = [
        row
        for row in (await session.execute(select(QueueIncident))).scalars().all()
        if "mode_switched_to_legacy" in (row.reason_codes or [])
    ]
    assert len(switches_again) == 1


@pytest.mark.asyncio
async def test_repair_in_flight_skips_trial_and_latch(session, monkeypatch):
    _repair_env(monkeypatch, QUICKLY_QUEUE_AUDIT_FALLBACK_WINS="1")
    _campaign, inbox, cl = await _scenario(session)
    session.add(
        BackgroundJob(
            kind="recalculate_global",
            payload={},
            status="queued",
            created_at=datetime.utcnow(),
        )
    )
    await _inject_violation(session, inbox, cl)
    await session.commit()
    before = await _slot_ids(session)

    for _ in range(3):
        await handle_audit_job(session, {})
        await session.commit()

    assert await get_mode(session) == MODE_V2
    assert await _slot_ids(session) == before, "a pending rebuild must not be duplicated by a trial"


@pytest.mark.asyncio
async def test_incidents_alone_do_not_latch(session, monkeypatch):
    _repair_env(monkeypatch)
    _campaign, inbox, cl = await _scenario(session)
    for code in ("over_capacity", "missing_next_step", "duplicate_slot", "slot_in_past"):
        session.add(
            QueueIncident(
                severity="warning",
                reason_codes=[code],
                mode=MODE_V2,
                resolved=False,
                created_at=datetime.utcnow(),
            )
        )
    await _inject_violation(session, inbox, cl)
    await session.commit()

    await handle_audit_job(session, {})
    await session.commit()

    assert await get_mode(session) == MODE_V2


@pytest.mark.asyncio
async def test_failed_rebuild_latches(session, monkeypatch):
    _repair_env(monkeypatch)
    _campaign, inbox, cl = await _scenario(session)
    session.add(
        BackgroundJob(
            kind="recalculate_global",
            payload={},
            status="failed",
            created_at=datetime.utcnow(),
        )
    )
    await _inject_violation(session, inbox, cl)
    await session.commit()

    await handle_audit_job(session, {})
    await session.commit()

    assert await get_mode(session) == MODE_LEGACY
    assert (await get_setting(session, "queue_audit_legacy_latched")) == "1"


@pytest.mark.asyncio
async def test_legacy_mode_reports_but_never_trials(session, monkeypatch):
    from app.queue_mode import set_mode

    _repair_env(monkeypatch)
    await set_mode(session, MODE_LEGACY)
    _campaign, inbox, cl = await _scenario(session)
    await _inject_violation(session, inbox, cl)
    await session.commit()
    before = await _slot_ids(session)

    await handle_audit_job(session, {})
    await session.commit()

    incidents = (await session.execute(select(QueueIncident))).scalars().all()
    assert any("slot_inbox_paused" in (i.reason_codes or []) for i in incidents)
    assert await _slot_ids(session) == before
    assert await get_mode(session) == MODE_LEGACY


@pytest.mark.asyncio
async def test_long_follow_up_is_scored_under_the_legacy_horizon(session, monkeypatch):
    """The trial's own full-horizon slots must not count as v2 horizon violations.

    ``rebuild_classic`` materializes every step (up to 365 days).  Scoring that
    output with the v2 45-day window reports ``slot_beyond_horizon`` for slots
    the trial just created, so the score never improves and repair is dead for
    any campaign whose sequence runs past the window.
    """
    _repair_env(monkeypatch)
    campaign = await make_campaign(session, name="Long sequence")
    campaign.sending_days = [0, 1, 2, 3, 4, 5, 6]
    campaign.sending_hours_start = "00:00"
    campaign.sending_hours_end = "23:59"
    campaign.timezone = "UTC"
    active = await make_inbox(session, email="long-active@example.com", max_emails_per_day=50,
                              wait_minutes_between=0)
    paused = await make_inbox(session, email="long-paused@example.com", max_emails_per_day=50,
                              wait_minutes_between=0)
    paused.paused = True
    await make_campaign_inbox(session, campaign.id, active.id)
    await make_campaign_inbox(session, campaign.id, paused.id)
    await make_sequence(session, campaign.id, position=0)
    await make_sequence(session, campaign.id, position=1, wait_days_after_previous=60)
    lead = await make_lead(session, email="long-lead@example.com")
    cl = await make_campaign_lead(session, campaign.id, lead.id)
    # Corruption: the only slot sits on the paused inbox.
    await make_queue_slot(session, cl.id, paused.id, 0, _future_slot())
    await put_setting(
        session, GLOBAL_RECALC_FINISHED_AT_KEY, datetime.utcnow().isoformat() + "Z"
    )
    await session.commit()

    await handle_audit_job(session, {})
    await session.commit()

    incident = await session.scalar(select(QueueIncident).order_by(QueueIncident.id.desc()))
    trial = (incident.details or {}).get("trial") or {}
    assert trial.get("applied") is True, trial
    assert (incident.details or {}).get("legacy_wins") == 1

    horizon_end = datetime.utcnow().date() + timedelta(days=45)
    beyond = int(
        await session.scalar(
            select(func.count(QueueSlot.id)).where(
                QueueSlot.scheduled_date >= datetime.combine(horizon_end, datetime.min.time())
            )
        )
        or 0
    )
    assert beyond >= 1, "the classic trial keeps slots past the v2 horizon"
    assert await get_mode(session) == MODE_V2

    # The kept full-horizon slots are a storage-bound warning, not a new win.
    monkeypatch.setenv("QUICKLY_QUEUE_AUDIT_FALLBACK_WINS", "2")
    await handle_audit_job(session, {})
    await session.commit()
    assert await queue_audit.recent_legacy_wins(session) == 1
    assert await get_mode(session) == MODE_V2


@pytest.mark.asyncio
async def test_old_failed_rebuild_cannot_relatch_after_operator_clear(session, monkeypatch):
    """Clearing the latch to v2 must not be undone by the failure that caused it."""
    _repair_env(monkeypatch)
    _campaign, inbox, cl = await _scenario(session)
    session.add(
        BackgroundJob(
            kind="recalculate_global",
            payload={},
            status="failed",
            created_at=datetime.utcnow() - timedelta(days=90),
            finished_at=datetime.utcnow() - timedelta(days=90),
            last_error="OperationalError: boom",
        )
    )
    await put_setting(session, "queue_audit_legacy_latched", "0")
    await put_setting(
        session, "queue_audit_latch_cleared_at", datetime.utcnow().isoformat() + "Z"
    )
    await _inject_violation(session, inbox, cl)
    await session.commit()

    await handle_audit_job(session, {})
    await session.commit()

    assert await get_mode(session) == MODE_V2
    assert await get_setting(session, "queue_audit_legacy_latched") != "1"


@pytest.mark.asyncio
async def test_rejected_trial_is_not_counted_as_a_repair(session, monkeypatch):
    """``repairs`` is shown as "repaired itself", so only kept trials count."""
    _repair_env(monkeypatch)
    _campaign, inbox, cl = await _scenario(session)
    await _inject_violation(session, inbox, cl)
    await session.commit()

    async def _rejected(_session, before):
        return {
            "applied": False,
            "before": list(queue_audit._health_score(before)),
            "after": list(queue_audit._health_score(before)),
            "slots": 0,
            "error": None,
        }

    monkeypatch.setattr(queue_audit, "_trial_legacy_rebuild", _rejected)
    await handle_audit_job(session, {})
    await session.commit()

    state = await queue_audit.read_audit_state(session)
    today = datetime.utcnow().date().isoformat()
    assert (state["days"].get(today) or {}).get("repairs", 0) == 0
    assert await get_setting(session, "queue_audit_last_repair_at")


@pytest.mark.asyncio
async def test_corrupt_win_stamps_never_latch(session, monkeypatch):
    _repair_env(monkeypatch, QUICKLY_QUEUE_AUDIT_FALLBACK_WINS="1")
    monkeypatch.setenv("QUICKLY_QUEUE_AUDIT_MODE", "shadow")
    _campaign, inbox, cl = await _scenario(session)
    await put_setting(
        session, "queue_audit_legacy_wins", '["not-a-timestamp", "also-bad"]'
    )
    await _inject_violation(session, inbox, cl)
    await session.commit()

    assert await queue_audit.recent_legacy_wins(session) == 0
    await handle_audit_job(session, {})
    await session.commit()

    assert await get_mode(session) == MODE_V2


@pytest.mark.asyncio
async def test_rejected_trial_survives_the_rollback_and_records_its_score(session, monkeypatch):
    """A real rejected trial rolls the session back; the incident must still update."""
    _repair_env(monkeypatch)
    _campaign, inbox, cl = await _scenario(session)
    # A recent terminal rebuild failure is a violation the classic rebuild
    # cannot fix, so the trial ties and is rolled back.
    session.add(
        BackgroundJob(
            kind="recalculate_global",
            payload={},
            status="failed",
            created_at=datetime.utcnow(),
            finished_at=datetime.utcnow(),
            last_error="OperationalError: boom",
        )
    )
    await session.commit()
    before = await _slot_ids(session)

    await handle_audit_job(session, {})
    await session.commit()

    incidents = (await session.execute(select(QueueIncident))).scalars().all()
    incident = next(
        row for row in incidents if "global_rebuild_failed" in (row.reason_codes or [])
    )
    trial = (incident.details or {}).get("trial") or {}
    assert trial.get("applied") is False, trial
    assert trial.get("after") == trial.get("before")
    assert await _slot_ids(session) == before
    # No later successful rebuild: the failed path is proof enough to latch.
    assert await get_mode(session) == MODE_LEGACY
