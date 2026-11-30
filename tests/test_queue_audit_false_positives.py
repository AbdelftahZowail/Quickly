"""Healthy-but-unusual installs must not look broken to the audit.

Each scenario is a legitimate state the scheduler is allowed to leave behind:
window edges, campaign timezones, ramp-up, exact min-gap, finished sequences,
personalized leads waiting for their custom email, paused enrollments and
weekend-only campaigns.  The audit must report no violations for them and the
fail-safe must never latch.
"""
from __future__ import annotations

from datetime import datetime, timedelta

import pytest
from sqlalchemy import select

from app import queue_audit
from app.app_settings import GLOBAL_RECALC_FINISHED_AT_KEY, put_setting
from app.models import QueueIncident
from app.queue_audit import handle_audit_job
from app.queue_mode import MODE_V2, get_mode
from tests.conftest import (
    make_campaign,
    make_campaign_inbox,
    make_campaign_lead,
    make_email_log,
    make_inbox,
    make_lead,
    make_queue_slot,
    make_sequence,
)


def _at_utc(days: int, hour: int, minute: int = 0) -> datetime:
    return (datetime.utcnow() + timedelta(days=days)).replace(
        hour=hour, minute=minute, second=0, microsecond=0
    )


async def _campaign(session, *, days=None, start="09:00", end="17:00", tz="UTC", **kwargs):
    campaign = await make_campaign(session, name="Healthy", **kwargs)
    campaign.sending_days = days if days is not None else [0, 1, 2, 3, 4, 5, 6]
    campaign.sending_hours_start = start
    campaign.sending_hours_end = end
    campaign.timezone = tz
    await session.flush()
    return campaign


async def _inbox(session, *, email="healthy@example.com", max_per_day=50, wait=0):
    inbox = await make_inbox(
        session, email=email, max_emails_per_day=max_per_day, wait_minutes_between=wait
    )
    await session.flush()
    return inbox


async def _fresh_rebuild(session):
    await put_setting(
        session, GLOBAL_RECALC_FINISHED_AT_KEY, datetime.utcnow().isoformat() + "Z"
    )


async def _assert_healthy(session, label: str) -> None:
    report = await queue_audit.run_audit(session)
    assert not report["violated"], f"{label} reported {report['codes']}"


@pytest.mark.asyncio
async def test_slot_at_the_window_edge_is_legal(session):
    """The dispatch gate accepts the closing minute; the audit must too."""
    campaign = await _campaign(session, start="09:00", end="17:00")
    inbox = await _inbox(session)
    await make_campaign_inbox(session, campaign.id, inbox.id)
    await make_sequence(session, campaign.id, position=0)
    lead = await make_lead(session, email="edge@example.com")
    cl = await make_campaign_lead(session, campaign.id, lead.id)
    await make_queue_slot(session, cl.id, inbox.id, 0, _at_utc(1, 17, 0))
    await _fresh_rebuild(session)

    await _assert_healthy(session, "window edge")


@pytest.mark.asyncio
async def test_slot_is_judged_in_the_campaign_timezone(session):
    """01:00 UTC is 10:00 in Tokyo: inside a 09:00-17:00 Tokyo window."""
    campaign = await _campaign(session, start="09:00", end="17:00", tz="Asia/Tokyo")
    inbox = await _inbox(session, email="tokyo@example.com")
    await make_campaign_inbox(session, campaign.id, inbox.id)
    await make_sequence(session, campaign.id, position=0)
    lead = await make_lead(session, email="tokyo-lead@example.com")
    cl = await make_campaign_lead(session, campaign.id, lead.id)
    await make_queue_slot(session, cl.id, inbox.id, 0, _at_utc(1, 1, 0))
    await _fresh_rebuild(session)

    await _assert_healthy(session, "campaign timezone")


@pytest.mark.asyncio
async def test_weekend_only_campaign_is_healthy(session):
    campaign = await _campaign(session, days=[5, 6])
    inbox = await _inbox(session, email="weekend@example.com")
    await make_campaign_inbox(session, campaign.id, inbox.id)
    await make_sequence(session, campaign.id, position=0)
    lead = await make_lead(session, email="weekend-lead@example.com")
    cl = await make_campaign_lead(session, campaign.id, lead.id)
    offset = next(d for d in range(1, 8) if (datetime.utcnow() + timedelta(days=d)).weekday() in (5, 6))
    await make_queue_slot(session, cl.id, inbox.id, 0, _at_utc(offset, 10))
    await _fresh_rebuild(session)

    await _assert_healthy(session, "weekend campaign")


@pytest.mark.asyncio
async def test_ramped_inbox_uses_its_effective_limit(session):
    campaign = await _campaign(session)
    inbox = await _inbox(session, email="ramp@example.com", max_per_day=500)
    inbox.ramp_up_enabled = True
    inbox.ramp_up_start = 1
    inbox.ramp_up_step_size = 1
    inbox.ramp_up_started_at = datetime.utcnow()
    await make_campaign_inbox(session, campaign.id, inbox.id)
    await make_sequence(session, campaign.id, position=0)
    lead = await make_lead(session, email="ramp-lead@example.com")
    cl = await make_campaign_lead(session, campaign.id, lead.id)
    await make_queue_slot(session, cl.id, inbox.id, 0, _at_utc(1, 10))
    await _fresh_rebuild(session)

    await _assert_healthy(session, "ramping inbox")


@pytest.mark.asyncio
async def test_min_gap_exactly_satisfied_is_healthy(session):
    campaign = await _campaign(session)
    inbox = await _inbox(session, email="gap@example.com", wait=60)
    await make_campaign_inbox(session, campaign.id, inbox.id)
    await make_sequence(session, campaign.id, position=0)
    first = await make_lead(session, email="gap-1@example.com")
    second = await make_lead(session, email="gap-2@example.com")
    cl1 = await make_campaign_lead(session, campaign.id, first.id)
    cl2 = await make_campaign_lead(session, campaign.id, second.id)
    await make_queue_slot(session, cl1.id, inbox.id, 0, _at_utc(1, 10))
    await make_queue_slot(session, cl2.id, inbox.id, 0, _at_utc(1, 11))
    await _fresh_rebuild(session)

    await _assert_healthy(session, "min gap")


@pytest.mark.asyncio
async def test_finished_sequence_needs_no_further_slot(session):
    campaign = await _campaign(session)
    inbox = await _inbox(session, email="finished@example.com")
    await make_campaign_inbox(session, campaign.id, inbox.id)
    await make_sequence(session, campaign.id, position=0)
    lead = await make_lead(session, email="finished-lead@example.com")
    cl = await make_campaign_lead(session, campaign.id, lead.id)
    await make_email_log(
        session, lead.id, campaign.id, inbox_id=inbox.id, sent_at=datetime.utcnow()
    )
    await _fresh_rebuild(session)

    await _assert_healthy(session, "finished sequence")


@pytest.mark.asyncio
async def test_personalized_lead_waiting_for_custom_email_is_not_missing(session):
    campaign = await _campaign(session, custom_sequence_mode="wait_for_all")
    inbox = await _inbox(session, email="custom@example.com")
    await make_campaign_inbox(session, campaign.id, inbox.id)
    await make_sequence(session, campaign.id, position=0, sequence_type="personalized")
    lead = await make_lead(session, email="custom-lead@example.com")
    cl = await make_campaign_lead(session, campaign.id, lead.id)
    cl.enrollment_status = "needs_custom_email"
    await session.flush()
    await _fresh_rebuild(session)

    await _assert_healthy(session, "needs custom email")


@pytest.mark.asyncio
async def test_paused_enrollment_is_not_missing(session):
    campaign = await _campaign(session)
    inbox = await _inbox(session, email="pausedlead@example.com")
    await make_campaign_inbox(session, campaign.id, inbox.id)
    await make_sequence(session, campaign.id, position=0)
    lead = await make_lead(session, email="paused-lead@example.com")
    cl = await make_campaign_lead(session, campaign.id, lead.id)
    cl.sending_paused = True
    await session.flush()
    await _fresh_rebuild(session)

    await _assert_healthy(session, "paused enrollment")


@pytest.mark.asyncio
async def test_busy_queue_is_not_flagged_as_inefficient(session, monkeypatch):
    """Capacity in use is the healthy state, even with demand still waiting."""
    monkeypatch.setenv("QUICKLY_QUEUE_AUDIT_EFFICIENCY_MIN_ENROLLMENTS", "3")
    monkeypatch.setenv("QUICKLY_QUEUE_AUDIT_EFFICIENCY_MIN_UTILIZATION", "50")
    campaign = await _campaign(session)
    inbox = await _inbox(session, email="busy@example.com", max_per_day=1)
    await make_campaign_inbox(session, campaign.id, inbox.id)
    await make_sequence(session, campaign.id, position=0)
    for offset in range(7):
        lead = await make_lead(session, email=f"busy-{offset}@example.com")
        cl = await make_campaign_lead(session, campaign.id, lead.id)
        await make_queue_slot(session, cl.id, inbox.id, 0, _at_utc(offset, 10))
    for extra in range(8, 12):
        lead = await make_lead(session, email=f"busy-{extra}@example.com")
        await make_campaign_lead(session, campaign.id, lead.id)
    await _fresh_rebuild(session)

    report = await queue_audit.run_audit(session)
    assert report["efficiency"]["volume_ok"] is True
    assert report["efficiency"]["utilization_pct"] >= 50
    assert "idle_capacity_with_demand" not in report["codes"]


@pytest.mark.asyncio
async def test_healthy_install_never_latches_over_many_audits(session, monkeypatch):
    """Ten audit cycles on a healthy queue must leave v2 and resolve incidents."""
    monkeypatch.delenv("QUICKLY_QUEUE_AUDIT_MODE", raising=False)
    monkeypatch.setenv("QUICKLY_QUEUE_AUDIT_REPAIR_GRACE_MINUTES", "0")
    campaign = await _campaign(session)
    inbox = await _inbox(session, email="stable@example.com")
    await make_campaign_inbox(session, campaign.id, inbox.id)
    await make_sequence(session, campaign.id, position=0)
    lead = await make_lead(session, email="stable-lead@example.com")
    cl = await make_campaign_lead(session, campaign.id, lead.id)
    await make_queue_slot(session, cl.id, inbox.id, 0, _at_utc(1, 10))
    await _fresh_rebuild(session)

    for _ in range(10):
        await handle_audit_job(session, {})
        await session.commit()

    assert await get_mode(session) == MODE_V2
    incidents = (await session.execute(select(QueueIncident))).scalars().all()
    assert [i for i in incidents if not i.resolved] == []
