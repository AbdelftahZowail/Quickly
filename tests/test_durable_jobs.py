"""Durable background-job core: dedupe, claim, lease, retry, and rollback.

These tests run on the SQLite test engine (``_claim_next_job`` takes the safe
non-``FOR UPDATE SKIP LOCKED`` path) and exercise the job state machine without
requiring a live Postgres server.
"""
import asyncio
from datetime import timedelta

import pytest
from sqlalchemy import select, func

from app import durable_jobs as dj
from app import time as time_provider
from app.models import BackgroundJob, Inbox


@pytest.mark.asyncio
async def test_enqueue_dedupes_active_jobs(session):
    first = await dj.enqueue_job_in_new_session(
        "test_kind", dedupe_key="k1", payload={"x": 1}
    )
    second = await dj.enqueue_job_in_new_session(
        "test_kind", dedupe_key="k1", payload={"x": 2}
    )
    assert first is not None
    assert second is None
    rows = (await session.execute(select(BackgroundJob))).scalars().all()
    assert len(rows) == 1


@pytest.mark.asyncio
async def test_enqueue_again_after_completion(session):
    first = await dj.enqueue_job_in_new_session(
        "test_kind", dedupe_key="k1", payload={}
    )
    # complete it manually
    async with dj._app_db.AsyncSessionLocal() as db:
        job = await db.get(BackgroundJob, first.id)
        job.status = "completed"
        job.finished_at = time_provider.now()
        await db.commit()

    second = await dj.enqueue_job_in_new_session(
        "test_kind", dedupe_key="k1", payload={}
    )
    assert second is not None
    assert second.id != first.id


@pytest.mark.asyncio
async def test_claim_marks_running_and_increments_attempts(session):
    await dj.enqueue_job_in_new_session("test_kind", dedupe_key="k1")
    async with dj._app_db.AsyncSessionLocal() as db:
        job = await dj._claim_next_job(db)
        await db.commit()
        assert job.status == "running"
        assert job.attempts == 1
        assert job.lease_expires_at is not None
        assert job.started_at is not None


@pytest.mark.asyncio
async def test_claim_reclaims_expired_lease_but_not_live_lease(session):
    now = time_provider.now()
    await dj.enqueue_job_in_new_session("test_kind", dedupe_key="k1")
    # mark the job running with an expired lease
    async with dj._app_db.AsyncSessionLocal() as db:
        job = await db.scalar(select(BackgroundJob))
        job.status = "running"
        job.lease_expires_at = now - timedelta(seconds=1)
        job.attempts = 1
        await db.commit()

    async with dj._app_db.AsyncSessionLocal() as db:
        claimed = await dj._claim_next_job(db)
        await db.commit()
        assert claimed is not None
        assert claimed.attempts == 2

    # a live lease must not be reclaimable
    async with dj._app_db.AsyncSessionLocal() as db:
        job = await db.get(BackgroundJob, claimed.id)
        job.lease_expires_at = now + timedelta(minutes=5)
        await db.commit()
    async with dj._app_db.AsyncSessionLocal() as db:
        again = await dj._claim_next_job(db)
        assert again is None


@pytest.mark.asyncio
async def test_claim_respects_future_run_at(session):
    await dj.enqueue_job_in_new_session("test_kind", dedupe_key="k1")
    async with dj._app_db.AsyncSessionLocal() as db:
        job = await db.scalar(select(BackgroundJob))
        job.status = "queued"
        job.run_at = time_provider.now() + timedelta(minutes=10)
        await db.commit()
    async with dj._app_db.AsyncSessionLocal() as db:
        assert await dj._claim_next_job(db) is None


@pytest.mark.asyncio
async def test_retry_backoff_then_terminal_failure(session, monkeypatch):
    async def _boom(db, payload):
        raise RuntimeError("handler exploded")

    monkeypatch.setitem(dj.HANDLERS, "test_kind", _boom)
    await dj.enqueue_job_in_new_session("test_kind", dedupe_key="k1", max_attempts=3)

    # run once -> attempt 1 fails -> requeued with backoff
    assert await dj.run_durable_jobs_once(1) == 1
    async with dj._app_db.AsyncSessionLocal() as db:
        job = await db.scalar(select(BackgroundJob))
        assert job.status == "queued"
        assert job.attempts == 1
        assert job.run_at > time_provider.now()
        assert "handler exploded" in job.last_error

    # force the backoff to elapse and run to terminal failure
    async with dj._app_db.AsyncSessionLocal() as db:
        job = await db.scalar(select(BackgroundJob))
        job.run_at = time_provider.now() - timedelta(seconds=1)
        await db.commit()

    assert await dj.run_durable_jobs_once(1) == 1  # attempt 2 fails -> queued
    async with dj._app_db.AsyncSessionLocal() as db:
        job = await db.scalar(select(BackgroundJob))
        job.run_at = time_provider.now() - timedelta(seconds=1)
        await db.commit()

    assert await dj.run_durable_jobs_once(1) == 1  # attempt 3 fails -> failed
    async with dj._app_db.AsyncSessionLocal() as db:
        job = await db.scalar(select(BackgroundJob))
        assert job.status == "failed"
        assert job.attempts == 3
        assert job.finished_at is not None

    # a failed job must not be re-claimed
    assert await dj.run_durable_jobs_once(1) == 0


@pytest.mark.asyncio
async def test_handler_exception_rolls_back_data(session, monkeypatch):
    async def _write_then_boom(db, payload):
        inbox = Inbox(email="rollback@test.com")
        db.add(inbox)
        await db.flush()
        raise RuntimeError("boom")

    monkeypatch.setitem(dj.HANDLERS, "test_kind", _write_then_boom)
    await dj.enqueue_job_in_new_session("test_kind", dedupe_key="k1", max_attempts=1)

    assert await dj.run_durable_jobs_once(1) == 1

    # the handler's write must have been rolled back; job must be failed, not running
    async with dj._app_db.AsyncSessionLocal() as db:
        job = await db.scalar(select(BackgroundJob))
        assert job.status == "failed"
        assert job.attempts == 1
        inbox_count = await db.scalar(select(func.count()).select_from(Inbox))
        assert inbox_count == 0


@pytest.mark.asyncio
async def test_successful_handler_is_completed_and_not_rerun(session, monkeypatch):
    calls = []

    async def _ok(db, payload):
        calls.append(1)

    monkeypatch.setitem(dj.HANDLERS, "test_kind", _ok)
    await dj.enqueue_job_in_new_session("test_kind", dedupe_key="k1")

    assert await dj.run_durable_jobs_once(1) == 1
    assert calls == [1]

    async with dj._app_db.AsyncSessionLocal() as db:
        job = await db.scalar(select(BackgroundJob))
        assert job.status == "completed"
        assert job.finished_at is not None
        assert job.last_error == ""

    # no runnable jobs remain, so a second tick executes nothing
    assert await dj.run_durable_jobs_once(1) == 0
    assert calls == [1]


@pytest.mark.asyncio
async def test_queued_row_survives_session_recreation(session):
    """A queued row persists in the database, not the session that enqueued it."""
    await dj.enqueue_job_in_new_session("test_kind", dedupe_key="k1")

    # simulate a restart: read the row from a brand-new session
    async with dj._app_db.AsyncSessionLocal() as db:
        job = await db.scalar(select(BackgroundJob))
        assert job is not None
        assert job.status == "queued"
        assert job.dedupe_key == "k1"

    # and it can still be claimed afterwards
    async with dj._app_db.AsyncSessionLocal() as db:
        claimed = await dj._claim_next_job(db)
        await db.commit()
        assert claimed.id == job.id


@pytest.mark.asyncio
async def test_missing_handler_fails_job(session):
    await dj.enqueue_job_in_new_session("no_such_kind", dedupe_key="k1", max_attempts=1)
    assert await dj.run_durable_jobs_once(1) == 1
    async with dj._app_db.AsyncSessionLocal() as db:
        job = await db.scalar(select(BackgroundJob))
        assert job.status == "failed"
        assert "no handler" in job.last_error


@pytest.mark.asyncio
async def test_retention_prunes_old_finished_jobs(session, monkeypatch):
    now = time_provider.now()
    await dj.enqueue_job_in_new_session("test_kind", dedupe_key="k1", max_attempts=1)
    async with dj._app_db.AsyncSessionLocal() as db:
        job = await db.scalar(select(BackgroundJob))
        job.status = "failed"
        job.finished_at = now - timedelta(days=dj.COMPLETED_RETENTION_DAYS + 1)
        await db.commit()

    pruned = await dj._prune_finished_jobs()
    assert pruned == 1
    async with dj._app_db.AsyncSessionLocal() as db:
        assert await db.scalar(select(func.count()).select_from(BackgroundJob)) == 0


@pytest.mark.asyncio
async def test_enqueue_during_running_requests_rerun(session, monkeypatch):
    """A state change that lands mid-flight must not be dropped.

    Enqueueing the same dedupe key while the job is RUNNING sets
    ``rerun_requested``; after the in-flight run completes, the row is re-queued
    and executed exactly once more.
    """
    started = asyncio.Event()
    release = asyncio.Event()
    calls = []

    async def _slow(db, payload):
        calls.append(1)
        started.set()
        await release.wait()

    monkeypatch.setitem(dj.HANDLERS, "test_kind", _slow)
    await dj.enqueue_job_in_new_session("test_kind", dedupe_key="k1")

    task = asyncio.create_task(dj.run_durable_jobs_once(1))
    await started.wait()  # handler is now mid-flight (status='running')

    # a newer state change arrives while the first run is still going
    second = await dj.enqueue_job_in_new_session("test_kind", dedupe_key="k1")
    assert second is None  # coalesced, not a new row

    async with dj._app_db.AsyncSessionLocal() as db:
        job = await db.scalar(select(BackgroundJob))
        assert job.status == "running"
        assert job.rerun_requested is True

    release.set()
    await task  # first run finishes and re-queues for the requested rerun

    async with dj._app_db.AsyncSessionLocal() as db:
        job = await db.scalar(select(BackgroundJob))
        assert job.status == "queued"  # pending rerun, not completed
        assert job.rerun_requested is False
        assert calls == [1]

    # the rerun executes once more and then completes for good
    assert await dj.run_durable_jobs_once(1) == 1
    async with dj._app_db.AsyncSessionLocal() as db:
        job = await db.scalar(select(BackgroundJob))
        assert job.status == "completed"
        assert job.rerun_requested is False
    assert calls == [1, 1]


@pytest.mark.asyncio
async def test_global_recalc_rerun_while_running(session):
    """A pause/unpause or inbox change (global recalc) arriving mid-flight requests a rerun."""
    from starlette.background import BackgroundTasks

    from app.routers.schedule import enqueue_global_recalculate

    await dj.enqueue_job_in_new_session("recalculate_global", dedupe_key="recalculate_global")
    async with dj._app_db.AsyncSessionLocal() as db:
        job = await db.scalar(select(BackgroundJob))
        job.status = "running"
        await db.commit()

    await enqueue_global_recalculate(BackgroundTasks())

    async with dj._app_db.AsyncSessionLocal() as db:
        job = await db.scalar(select(BackgroundJob))
        assert job.status == "running"
        assert job.rerun_requested is True


@pytest.mark.asyncio
async def test_campaign_recalc_rerun_while_running(session):
    """A scoped campaign recalc (sequence/enrollment change) landing mid-flight requests a rerun."""
    from starlette.background import BackgroundTasks

    from app.routers.schedule import enqueue_campaigns_recalculate

    await dj.enqueue_job_in_new_session(
        "recalculate_campaign",
        payload={"campaign_id": 1},
        dedupe_key="recalculate_campaign:1",
    )
    async with dj._app_db.AsyncSessionLocal() as db:
        job = await db.scalar(select(BackgroundJob))
        job.status = "running"
        await db.commit()

    await enqueue_campaigns_recalculate([1], BackgroundTasks())

    async with dj._app_db.AsyncSessionLocal() as db:
        job = await db.scalar(select(BackgroundJob))
        assert job.status == "running"
        assert job.rerun_requested is True


@pytest.mark.asyncio
async def test_queue_recalc_lock_is_noop_on_sqlite(session):
    """The cross-worker lock is advisory-only; on SQLite it must not block or error."""
    async with dj._queue_recalc_lock():
        pass


@pytest.mark.asyncio
async def test_heartbeat_survives_a_transient_db_error(monkeypatch):
    """One failed lease refresh must not silence the heartbeat for the whole run."""
    calls: list[int] = []

    async def flaky(job_id: int) -> None:
        calls.append(job_id)
        if len(calls) == 1:
            raise RuntimeError("transient db error")

    monkeypatch.setattr(dj, "_release_lease", flaky)
    monkeypatch.setattr(dj, "HEARTBEAT_SECONDS", 0.01)

    task = asyncio.create_task(dj._lease_heartbeat(7))
    for _ in range(100):
        if len(calls) >= 2:
            break
        await asyncio.sleep(0.01)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    assert len(calls) >= 2


# ---------------------------------------------------------------------------
# Requirement 1: durable queue_audit + queue_horizon_extend registration
# ---------------------------------------------------------------------------

def test_queue_audit_and_horizon_extend_kinds_registered():
    assert dj.QUEUE_AUDIT_JOB_KIND == "queue_audit"
    assert "queue_audit" in dj.HANDLERS
    assert dj.QUEUE_HORIZON_EXTEND_JOB_KIND == "queue_horizon_extend"
    assert "queue_horizon_extend" in dj.HANDLERS


@pytest.mark.asyncio
async def test_queue_audit_job_calls_handler_lazily(session, monkeypatch):
    import app.queue_audit as queue_audit

    calls: list[tuple] = []

    async def _fake_handle(db, payload):
        calls.append((db, payload))

    monkeypatch.setattr(queue_audit, "handle_audit_job", _fake_handle)
    await dj.enqueue_job_in_new_session("queue_audit", payload={"x": 1}, dedupe_key="audit")
    assert await dj.run_durable_jobs_once(1) == 1
    assert len(calls) == 1
    assert calls[0][1] == {"x": 1}


@pytest.mark.asyncio
async def test_scheduler_enqueues_queue_audit_via_lazy_module(session, monkeypatch):
    import app.queue_audit as queue_audit

    called = []

    async def _fake_enqueue():
        called.append(1)

    monkeypatch.setattr(queue_audit, "enqueue_audit_job", _fake_enqueue)
    await dj.enqueue_queue_audit_job()
    assert called == [1]


@pytest.mark.asyncio
async def test_scheduler_queue_audit_skips_when_module_unavailable(session, monkeypatch):
    import builtins

    real_import = builtins.__import__

    def _no_queue_audit(name, *args, **kwargs):
        if name == "app.queue_audit" or name.startswith("app.queue_audit"):
            raise ImportError("no module named app.queue_audit")
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", _no_queue_audit)
    await dj.enqueue_queue_audit_job()  # must not raise


@pytest.mark.asyncio
async def test_queue_horizon_extend_calls_extend_queue_horizon(session, monkeypatch):
    import app.queue_logic as queue_logic

    calls: list = []

    async def _fake_extend(db):
        calls.append(db)

    monkeypatch.setattr(queue_logic, "extend_queue_horizon", _fake_extend, raising=False)
    await dj.enqueue_job_in_new_session("queue_horizon_extend", dedupe_key="horizon")
    assert await dj.run_durable_jobs_once(1) == 1
    assert len(calls) == 1


@pytest.mark.asyncio
async def test_queue_horizon_extend_skips_when_unavailable(session, monkeypatch):
    import app.queue_logic as queue_logic

    monkeypatch.delattr(queue_logic, "extend_queue_horizon", raising=False)
    await dj.enqueue_job_in_new_session("queue_horizon_extend", dedupe_key="horizon")
    assert await dj.run_durable_jobs_once(1) == 1
    async with dj._app_db.AsyncSessionLocal() as db:
        job = await db.scalar(select(BackgroundJob))
        assert job.status == "completed"  # skipped, not failed


@pytest.mark.asyncio
async def test_scheduler_enqueues_queue_horizon_extend(session):
    await dj.enqueue_queue_horizon_extend_job()
    async with dj._app_db.AsyncSessionLocal() as db:
        job = await db.scalar(select(BackgroundJob))
        assert job.kind == "queue_horizon_extend"
        assert job.status == "queued"


# ---------------------------------------------------------------------------
# Requirement 2: bounded drain, no overlapping runs, backlog metric
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_worker_drains_500_webhook_jobs_in_a_bounded_run(session, monkeypatch):
    seen: list[int] = []

    async def _noop(db, payload):
        seen.append(payload["n"])

    monkeypatch.setitem(dj.HANDLERS, "webhook_delivery", _noop)

    async with dj._app_db.AsyncSessionLocal() as db:
        for n in range(500):
            await dj.enqueue_job(
                db, "webhook_delivery", {"n": n}, dedupe_key=f"wh-{n}", max_attempts=1
            )
        await db.commit()

    processed = await dj.run_durable_job_worker()
    assert processed == 500
    assert sorted(seen) == list(range(500))

    async with dj._app_db.AsyncSessionLocal() as db:
        completed = await db.scalar(
            select(func.count())
            .select_from(BackgroundJob)
            .where(BackgroundJob.status == "completed")
        )
        assert completed == 500


@pytest.mark.asyncio
async def test_worker_respects_job_budget(session, monkeypatch):
    async def _noop(db, payload):
        return None

    monkeypatch.setitem(dj.HANDLERS, "test_kind", _noop)
    async with dj._app_db.AsyncSessionLocal() as db:
        for n in range(10):
            await dj.enqueue_job(db, "test_kind", {"n": n}, dedupe_key=f"k-{n}")
        await db.commit()

    processed = await dj.run_durable_jobs_once(max_jobs=3)
    assert processed == 3
    # remainder still runnable
    assert await dj.run_durable_jobs_once(max_jobs=None) == 7


@pytest.mark.asyncio
async def test_worker_runs_do_not_overlap(session, monkeypatch):
    active = 0
    peak = 0

    async def _slow(db, payload):
        nonlocal active, peak
        active += 1
        peak = max(peak, active)
        await asyncio.sleep(0.01)
        active -= 1

    monkeypatch.setitem(dj.HANDLERS, "test_kind", _slow)
    async with dj._app_db.AsyncSessionLocal() as db:
        for n in range(4):
            await dj.enqueue_job(db, "test_kind", {"n": n}, dedupe_key=f"k-{n}")
        await db.commit()

    await asyncio.gather(
        dj.run_durable_jobs_once(1),
        dj.run_durable_jobs_once(1),
        dj.run_durable_jobs_once(1),
        dj.run_durable_jobs_once(1),
    )
    assert peak == 1


@pytest.mark.asyncio
async def test_kicked_run_does_not_overlap_scheduled_run(session, monkeypatch):
    active = 0
    peak = 0

    async def _slow(db, payload):
        nonlocal active, peak
        active += 1
        peak = max(peak, active)
        await asyncio.sleep(0.01)
        active -= 1

    monkeypatch.setitem(dj.HANDLERS, "test_kind", _slow)
    await dj.enqueue_job_in_new_session("test_kind", dedupe_key="k1")

    from starlette.background import BackgroundTasks

    bg = BackgroundTasks()
    dj.kick_durable_worker(bg)
    scheduled = asyncio.create_task(dj.run_durable_jobs_once())
    await asyncio.gather(scheduled, _run_bg(bg))
    assert peak == 1


async def _run_bg(bg):
    for task in bg.tasks:
        await task()


@pytest.mark.asyncio
async def test_get_durable_job_backlog(session):
    await dj.enqueue_job_in_new_session("test_kind", dedupe_key="k1")
    await dj.enqueue_job_in_new_session("test_kind", dedupe_key="k2")
    async with dj._app_db.AsyncSessionLocal() as db:
        backlog = await dj.get_durable_job_backlog(db)
    assert backlog["queued"] == 2
    assert backlog["backlog"] == 2
    assert backlog["running"] == 0


# ---------------------------------------------------------------------------
# Requirement 5: shutdown reclaims a long-running job via lease, no unleased running
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_shutdown_with_long_handler_leaves_no_running_without_lease(session, monkeypatch):
    started = asyncio.Event()

    async def _long(db, payload):
        started.set()
        await asyncio.sleep(3600)

    monkeypatch.setitem(dj.HANDLERS, "recalculate_global", _long)
    await dj.enqueue_job_in_new_session("recalculate_global", dedupe_key="recalculate_global")

    task = asyncio.create_task(dj.run_durable_jobs_once(1))
    await started.wait()
    task.cancel()  # shutdown cancels in-flight work; must not block exit
    with pytest.raises(asyncio.CancelledError):
        await task

    async with dj._app_db.AsyncSessionLocal() as db:
        assert await dj.count_running_without_lease(db) == 0
        running = (
            await db.execute(select(BackgroundJob).where(BackgroundJob.status == "running"))
        ).scalars().all()
        assert len(running) == 1
        assert running[0].lease_expires_at is not None

    # Once the lease expires the row is reclaimed and run to completion.
    async def _ok(db, payload):
        return None

    monkeypatch.setitem(dj.HANDLERS, "recalculate_global", _ok)
    async with dj._app_db.AsyncSessionLocal() as db:
        job = await db.scalar(select(BackgroundJob))
        job.lease_expires_at = time_provider.now() - timedelta(seconds=1)
        await db.commit()

    assert await dj.run_durable_jobs_once(1) == 1
    async with dj._app_db.AsyncSessionLocal() as db:
        job = await db.scalar(select(BackgroundJob))
        assert job.status == "completed"
        assert await dj.count_running_without_lease(db) == 0


@pytest.mark.asyncio
async def test_shutdown_scheduler_wait_false_does_not_block(session, monkeypatch):
    from datetime import datetime, timezone

    from apscheduler.schedulers.asyncio import AsyncIOScheduler

    started = asyncio.Event()

    async def _long(db, payload):
        started.set()
        await asyncio.sleep(3600)

    monkeypatch.setitem(dj.HANDLERS, "test_kind", _long)
    await dj.enqueue_job_in_new_session("test_kind", dedupe_key="k1")

    sched = AsyncIOScheduler()
    sched.add_job(
        dj.run_durable_job_worker,
        "interval",
        seconds=60,
        id="durable_jobs",
        max_instances=1,
        next_run_time=datetime.now(timezone.utc),
    )
    sched.start()
    await started.wait()

    sched.shutdown(wait=False)  # must return immediately, not await the long job
    await asyncio.sleep(0.05)

    async with dj._app_db.AsyncSessionLocal() as db:
        assert await dj.count_running_without_lease(db) == 0


def test_queue_audit_interval_reads_module_constant(monkeypatch):
    import app.queue_audit as queue_audit

    monkeypatch.setattr(queue_audit, "AUDIT_INTERVAL_SECONDS", 123, raising=False)
    assert dj.queue_audit_interval_seconds() == 123
    # falls back to 600 if the constant is unavailable
    monkeypatch.delattr(queue_audit, "AUDIT_INTERVAL_SECONDS", raising=False)
    assert dj.queue_audit_interval_seconds() == 600
