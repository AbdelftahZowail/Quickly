"""Real-Postgres serialization test for queue-recalculation jobs.

Skipped unless ``TEST_DATABASE_URL`` points at Postgres (the SQLite test suite
stays deterministic and lock-free).  Proves the session-scoped advisory lock in
``durable_jobs._queue_recalc_lock`` serializes two concurrent holders, which is
what stops a global rebuild and a campaign rebuild (or two campaign rebuilds
sharing an inbox) from racing on queue slots.
"""
import asyncio
import os

import pytest

pytestmark = pytest.mark.skipif(
    not os.environ.get("TEST_DATABASE_URL", "").startswith("postgres"),
    reason="requires a Postgres TEST_DATABASE_URL (advisory locks are Postgres-only)",
)


@pytest.mark.asyncio
async def test_queue_recalc_lock_serializes_concurrent_holders(engine):
    from app import durable_jobs as dj

    active: list[str] = []
    peak = 0

    async def holder(name: str) -> None:
        nonlocal peak
        async with dj._queue_recalc_lock():
            active.append(name)
            peak = max(peak, len(active))
            await asyncio.sleep(0.25)
            active.remove(name)

    await asyncio.gather(holder("a"), holder("b"))

    # The advisory lock must keep the two critical sections from overlapping.
    # Without it both holders enter at once and peak would be 2.
    assert peak == 1
    assert active == []


@pytest.mark.asyncio
async def test_global_and_campaign_recalc_do_not_race_on_slots(engine, session):
    """Two recalc jobs claimed by concurrent workers serialize on the lock.

    A global rebuild and a scoped campaign rebuild share one inbox; running them
    through two workers at once must leave a consistent, race-free queue (every
    enrollment has at most one slot per step and no inbox exceeds its limit).
    """
    import random

    from sqlalchemy import select, func

    from app import durable_jobs as dj
    from app.models import Campaign, Inbox, QueueSlot, CampaignLead
    from app.queue_logic import recalculate_campaign
    from app.routers.schedule import recalculate_all_campaigns
    from tests.conftest import (
        make_inbox,
        make_campaign,
        make_campaign_inbox,
        make_sequence,
        make_lead,
        make_campaign_lead,
    )

    inbox = await make_inbox(session, max_emails_per_day=2, wait_minutes_between=5)
    inbox.max_jitter_seconds = 0
    camp_a = await make_campaign(session, name="A", sending_days=[0, 1, 2, 3, 4])
    camp_b = await make_campaign(session, name="B", sending_days=[0, 1, 2, 3, 4])
    await make_campaign_inbox(session, camp_a.id, inbox.id)
    await make_campaign_inbox(session, camp_b.id, inbox.id)
    await make_sequence(session, camp_a.id, position=0)
    await make_sequence(session, camp_b.id, position=0)
    for i in range(3):
        la = await make_lead(session, email=f"ca{i}@t.com")
        await make_campaign_lead(session, camp_a.id, la.id)
        lb = await make_lead(session, email=f"cb{i}@t.com")
        await make_campaign_lead(session, camp_b.id, lb.id)

    # Workers run in separate sessions; commit the fixture data first.
    await session.commit()

    # Enqueue a global and a campaign job, then run two workers concurrently.
    await dj.enqueue_job_in_new_session("recalculate_global", dedupe_key="recalculate_global")
    await dj.enqueue_job_in_new_session(
        "recalculate_campaign",
        payload={"campaign_id": camp_a.id},
        dedupe_key=f"recalculate_campaign:{camp_a.id}",
    )
    await asyncio.gather(dj.run_durable_jobs_once(1), dj.run_durable_jobs_once(1))

    # Whatever order they ran in, the final queue must be race-free.
    total = await session.scalar(select(func.count(QueueSlot.id)))
    assert total == 6  # 3 + 3 leads, one step each

    # no enrollment has duplicate slots for the same step
    dup = await session.scalar(
        select(func.count())
        .select_from(
            select(QueueSlot.campaign_lead_id, QueueSlot.sequence_index)
            .group_by(QueueSlot.campaign_lead_id, QueueSlot.sequence_index)
            .having(func.count() > 1)
            .subquery()
        )
    )
    assert dup == 0

    # no inbox exceeds its daily limit on any date
    day_expr = func.date(QueueSlot.scheduled_date)
    over = await session.execute(
        select(day_expr, func.count())
        .where(QueueSlot.inbox_id == inbox.id)
        .group_by(day_expr)
        .having(func.count() > inbox.max_emails_per_day)
    )
    assert over.first() is None


@pytest.mark.asyncio
async def test_concurrent_workers_claim_each_job_exactly_once(engine, monkeypatch):
    """``FOR UPDATE SKIP LOCKED`` must hand every job to exactly one worker.

    Three workers race for six jobs.  A duplicate claim would run a handler
    twice; a lost claim would leave a row queued after the workers stop.
    """
    from sqlalchemy import select, func

    from app import durable_jobs as dj
    from app.models import BackgroundJob

    seen: list[int] = []

    async def _record(db, payload):
        seen.append(payload["n"])
        await asyncio.sleep(0.05)

    monkeypatch.setitem(dj.HANDLERS, "pg_claim_kind", _record)
    for n in range(6):
        await dj.enqueue_job_in_new_session(
            "pg_claim_kind", payload={"n": n}, dedupe_key=f"pg-claim-{n}"
        )

    processed = await asyncio.gather(
        dj.run_durable_jobs_once(3),
        dj.run_durable_jobs_once(3),
        dj.run_durable_jobs_once(3),
    )

    assert sum(processed) == 6
    assert sorted(seen) == list(range(6))

    async with dj._app_db.AsyncSessionLocal() as db:
        completed = await db.scalar(
            select(func.count())
            .select_from(BackgroundJob)
            .where(BackgroundJob.status == "completed")
        )
        assert completed == 6


@pytest.mark.asyncio
async def test_expired_lease_is_reclaimed_after_worker_crash(engine, monkeypatch):
    """A crashed worker's row is picked up once its lease expires.

    A live lease stays untouched; an expired one is reclaimed, the attempt
    counter advances, and the job completes without a duplicate run.
    """
    from datetime import timedelta

    from sqlalchemy import select

    from app import durable_jobs as dj
    from app import time as time_provider
    from app.models import BackgroundJob

    calls: list[int] = []

    async def _record(db, payload):
        calls.append(payload["n"])

    monkeypatch.setitem(dj.HANDLERS, "pg_reclaim_kind", _record)
    queued = await dj.enqueue_job_in_new_session(
        "pg_reclaim_kind", payload={"n": 1}, dedupe_key="pg-reclaim"
    )

    # The worker claimed the row and died: status running, lease still live.
    async with dj._app_db.AsyncSessionLocal() as db:
        row = await db.get(BackgroundJob, queued.id)
        row.status = "running"
        row.attempts = 1
        row.started_at = time_provider.now()
        row.lease_expires_at = time_provider.now() + timedelta(seconds=60)
        await db.commit()

    assert await dj.run_durable_jobs_once(1) == 0
    assert calls == []

    # The lease expires; the next worker must reclaim exactly once.
    async with dj._app_db.AsyncSessionLocal() as db:
        row = await db.get(BackgroundJob, queued.id)
        row.lease_expires_at = time_provider.now() - timedelta(seconds=1)
        await db.commit()

    assert await dj.run_durable_jobs_once(1) == 1
    assert calls == [1]

    async with dj._app_db.AsyncSessionLocal() as db:
        row = await db.get(BackgroundJob, queued.id)
        assert row.status == "completed"
        assert row.attempts == 2
