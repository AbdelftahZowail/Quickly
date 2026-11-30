"""Bounded, deterministic slot scanning.

The scan dispatches at most ``SLOT_SCAN_BATCH`` due slots per tick, oldest
first, skipping paused campaigns/inboxes and slots that already have a live
task.  Slots stay in the database so a resumed campaign is picked up by the
next tick.
"""
import asyncio
from datetime import datetime, timedelta

import pytest
from sqlalchemy import select

from app import jobs as jobs_mod
from app.models import QueueSlot
from tests.conftest import (
    make_campaign,
    make_campaign_lead,
    make_inbox,
    make_lead,
    make_queue_slot,
    make_sequence,
)

NOW = datetime(2026, 3, 2, 12, 0)


class _SessionCtx:
    def __init__(self, session):
        self.session = session

    async def __aenter__(self):
        return self.session

    async def __aexit__(self, exc_type, exc, tb):
        return None


async def _scan(session, monkeypatch, now=NOW):
    dispatched: list[int] = []
    tasks = []

    async def fake_dispatch(slot_id, delay):
        dispatched.append(slot_id)

    def capture_task(coro):
        task = asyncio.get_running_loop().create_task(coro)
        tasks.append(task)
        return task

    monkeypatch.setattr(jobs_mod, "_dispatch_slot", fake_dispatch)
    monkeypatch.setattr(jobs_mod.asyncio, "create_task", capture_task)
    monkeypatch.setattr(jobs_mod, "AsyncSessionLocal", lambda: _SessionCtx(session))
    monkeypatch.setattr(jobs_mod.time_provider, "now", lambda: now)

    await jobs_mod.run_slot_scan_job()
    for task in tasks:
        await task
    return dispatched


async def _due_setup(session, *, tag="scan", campaign_paused=False, inbox_paused=False):
    inbox = await make_inbox(session, email=f"{tag}@test.com")
    if inbox_paused:
        inbox.paused = True
    campaign = await make_campaign(
        session,
        name=tag,
        sending_days=[0, 1, 2, 3, 4, 5, 6],
        sending_hours_start="00:00",
        sending_hours_end="23:59",
        paused=campaign_paused,
    )
    await make_sequence(session, campaign.id, position=0)
    await session.flush()
    return inbox, campaign


async def _add_slot(session, campaign, inbox, *, email, scheduled_date, position=1):
    lead = await make_lead(session, email=email)
    cl = await make_campaign_lead(session, campaign.id, lead.id)
    return await make_queue_slot(
        session,
        cl.id,
        inbox.id,
        scheduled_date=scheduled_date,
        position_in_day=position,
    )


@pytest.fixture(autouse=True)
def _clear_scan_state():
    jobs_mod._pending_slot_ids.clear()
    jobs_mod._overdue_scan_cursor = None
    yield
    jobs_mod._pending_slot_ids.clear()
    jobs_mod._overdue_scan_cursor = None


@pytest.mark.asyncio
async def test_scan_respects_batch_and_deterministic_order(session, monkeypatch):
    inbox, campaign = await _due_setup(session)
    later = await _add_slot(
        session, campaign, inbox, email="later@test.com",
        scheduled_date=NOW - timedelta(hours=2),
    )
    same_time_pos2 = await _add_slot(
        session, campaign, inbox, email="pos2@test.com",
        scheduled_date=NOW - timedelta(hours=3), position=2,
    )
    same_time_pos1 = await _add_slot(
        session, campaign, inbox, email="pos1@test.com",
        scheduled_date=NOW - timedelta(hours=3), position=1,
    )
    future = await _add_slot(
        session, campaign, inbox, email="future@test.com",
        scheduled_date=NOW + timedelta(minutes=2),
    )

    monkeypatch.setattr(jobs_mod, "SLOT_SCAN_BATCH", 2)
    dispatched = await _scan(session, monkeypatch)

    assert dispatched == [same_time_pos1.id, same_time_pos2.id]
    assert later.id not in dispatched
    assert future.id not in dispatched
    # The scan must not consume slots; later ticks need them.
    remaining = set(
        (await session.execute(select(QueueSlot.id))).scalars().all()
    )
    assert {later.id, same_time_pos1.id, same_time_pos2.id, future.id} <= remaining


@pytest.mark.asyncio
async def test_scan_skips_paused_but_keeps_slots_for_resume(session, monkeypatch):
    inbox, active_campaign = await _due_setup(session, tag="scan-active")
    paused_inbox, _ = await _due_setup(session, tag="scan-paused-inbox", inbox_paused=True)
    _, paused_campaign = await _due_setup(
        session, tag="scan-paused-campaign", campaign_paused=True
    )
    _, null_campaign = await _due_setup(session, tag="scan-null-campaign")
    null_campaign.paused = None
    await session.flush()

    active = await _add_slot(
        session, active_campaign, inbox, email="active@test.com",
        scheduled_date=NOW - timedelta(minutes=10),
    )
    null_flag = await _add_slot(
        session, null_campaign, inbox, email="null@test.com",
        scheduled_date=NOW - timedelta(minutes=9),
    )
    paused_campaign_slot = await _add_slot(
        session, paused_campaign, inbox, email="paused-campaign@test.com",
        scheduled_date=NOW - timedelta(minutes=8),
    )
    paused_inbox_slot = await _add_slot(
        session, active_campaign, paused_inbox, email="paused-inbox@test.com",
        scheduled_date=NOW - timedelta(minutes=7),
    )

    dispatched = await _scan(session, monkeypatch)
    assert dispatched == [active.id, null_flag.id]

    paused_campaign.paused = False
    dispatched = await _scan(session, monkeypatch, now=NOW + timedelta(minutes=1))
    assert paused_campaign_slot.id in dispatched
    assert paused_inbox_slot.id not in dispatched

    still_there = await session.scalar(
        select(QueueSlot.id).where(QueueSlot.id == paused_inbox_slot.id)
    )
    assert still_there == paused_inbox_slot.id


@pytest.mark.asyncio
async def test_pending_slots_do_not_consume_the_batch(session, monkeypatch):
    inbox, campaign = await _due_setup(session)
    slots = [
        await _add_slot(
            session, campaign, inbox, email=f"pending{i}@test.com",
            scheduled_date=NOW - timedelta(minutes=30 - i),
        )
        for i in range(3)
    ]

    monkeypatch.setattr(jobs_mod, "SLOT_SCAN_BATCH", 2)
    jobs_mod._pending_slot_ids.update({slots[0].id, slots[1].id})

    dispatched = await _scan(session, monkeypatch)

    assert dispatched == [slots[2].id]


@pytest.mark.asyncio
async def test_overdue_scan_rotates_and_wraps_without_unbounded_reads(session, monkeypatch):
    inbox, campaign = await _due_setup(session)
    slots = [
        await _add_slot(
            session,
            campaign,
            inbox,
            email=f"backlog{i}@test.com",
            scheduled_date=NOW - timedelta(minutes=30 - i),
        )
        for i in range(5)
    ]
    monkeypatch.setattr(jobs_mod, "SLOT_SCAN_BATCH", 2)

    first = await _scan(session, monkeypatch)
    jobs_mod._pending_slot_ids.clear()
    second = await _scan(session, monkeypatch, now=NOW + timedelta(minutes=1))
    jobs_mod._pending_slot_ids.clear()
    third = await _scan(session, monkeypatch, now=NOW + timedelta(minutes=2))

    assert first == [slots[0].id, slots[1].id]
    assert second == [slots[2].id, slots[3].id]
    assert third == [slots[4].id, slots[0].id]


@pytest.mark.asyncio
async def test_upcoming_slots_are_not_starved_by_overdue_backlog(session, monkeypatch):
    inbox, campaign = await _due_setup(session)
    overdue = [
        await _add_slot(
            session,
            campaign,
            inbox,
            email=f"old{i}@test.com",
            scheduled_date=NOW - timedelta(minutes=30 - i),
        )
        for i in range(3)
    ]
    upcoming = await _add_slot(
        session,
        campaign,
        inbox,
        email="upcoming@test.com",
        scheduled_date=NOW + timedelta(seconds=30),
    )
    monkeypatch.setattr(jobs_mod, "SLOT_SCAN_BATCH", 2)

    dispatched = await _scan(session, monkeypatch)

    assert dispatched == [upcoming.id, overdue[0].id]


@pytest.mark.asyncio
async def test_dispatch_semaphore_caps_concurrent_sends(monkeypatch):
    """Queue rule #5: concurrent dispatches are capped by a semaphore."""
    active = 0
    peak = 0

    async def fake_send(slot_id, *a, **k):
        nonlocal active, peak
        active += 1
        peak = max(peak, active)
        await asyncio.sleep(0.01)
        active -= 1

    monkeypatch.setattr(jobs_mod, "send_slot_job", fake_send)
    monkeypatch.setattr(jobs_mod, "_send_dispatch_semaphore", asyncio.Semaphore(2))

    await asyncio.gather(*[jobs_mod._dispatch_slot(i, 0) for i in range(10)])

    assert peak <= 2


@pytest.mark.asyncio
async def test_per_inbox_send_lock_serializes_same_inbox(monkeypatch, session):
    """Queue rule #5: two parallel slots on one inbox cannot race capacity."""
    active = 0
    peak = 0

    async def fake_unlocked(slot_id):
        nonlocal active, peak
        active += 1
        peak = max(peak, active)
        await asyncio.sleep(0.01)
        active -= 1

    inbox = await make_inbox(session, email="lock@test.com")
    campaign = await make_campaign(session)
    await make_sequence(session, campaign.id, position=0)
    lead1 = await make_lead(session, email="l1@test.com")
    lead2 = await make_lead(session, email="l2@test.com")
    cl1 = await make_campaign_lead(session, campaign.id, lead1.id)
    cl2 = await make_campaign_lead(session, campaign.id, lead2.id)
    s1 = await make_queue_slot(session, cl1.id, inbox.id, scheduled_date=NOW, position_in_day=1)
    s2 = await make_queue_slot(session, cl2.id, inbox.id, scheduled_date=NOW, position_in_day=2)
    await session.flush()

    monkeypatch.setattr(jobs_mod, "_send_slot_job_unlocked", fake_unlocked)
    monkeypatch.setattr(jobs_mod, "AsyncSessionLocal", lambda: _SessionCtx(session))

    await asyncio.gather(jobs_mod.send_slot_job(s1.id), jobs_mod.send_slot_job(s2.id))

    assert peak == 1
