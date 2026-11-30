"""PostgreSQL-backed durable background jobs.

A job is a database row, so a restart or deploy cannot lose queued work. One
worker per process claims rows with ``FOR UPDATE SKIP LOCKED``; multiple app
processes can therefore run workers without duplicating a job. Long handlers
extend ``lease_expires_at``; a crashed process leaves an expired lease that the
next worker reclaims.

The claim (``status='running'`` + attempt increment + lease) is committed before
the handler runs, so an exception in the handler cannot roll the attempt count
back and loop forever.  A successful handler commits its data and the terminal
``completed`` status in the same transaction.
"""
from __future__ import annotations

import asyncio
import contextlib
import inspect
import logging
import time
import weakref
from contextlib import asynccontextmanager
from datetime import timedelta
from typing import Any, Awaitable, Callable

from sqlalchemy import case, func, select, text, update
from sqlalchemy.ext.asyncio import AsyncSession

from app import time as time_provider
from app import database as _app_db
from app.models import BackgroundJob

log = logging.getLogger("quickly.durable_jobs")

LEASE_SECONDS = 90
HEARTBEAT_SECONDS = 20
RETRY_BASE_DELAY_SECONDS = 30
COMPLETED_RETENTION_DAYS = 7
PRUNE_INTERVAL_SECONDS = 3600
# Bounded drain per tick: claim and run jobs until the queue is empty, this
# many jobs have run, or the time budget is exhausted.
WORKER_MAX_JOBS_PER_TICK = 500
WORKER_TICK_TIME_BUDGET_SECONDS = 8.0

_last_prune_at: float | None = None

# One lock serializes every queue-recalculation job (global and campaign-scoped)
# so two workers in different processes cannot race on shared inbox slots.
RECALC_LOCK_KEY = "quickly:queue_recalculate"

# Job kind for the durable queue-invariant audit (app.queue_audit).
QUEUE_AUDIT_JOB_KIND = "queue_audit"
# Job kind for periodic queue-horizon extension (app.queue_logic.extend_queue_horizon).
QUEUE_HORIZON_EXTEND_JOB_KIND = "queue_horizon_extend"

# Per-event-loop lock so a scheduled tick and a kicked run can never overlap.
# Keyed by loop (weakly) so test suites with a fresh loop per test are safe.
_worker_locks: "weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, asyncio.Lock]" = (
    weakref.WeakKeyDictionary()
)


def _get_worker_lock() -> asyncio.Lock:
    loop = asyncio.get_running_loop()
    lock = _worker_locks.get(loop)
    if lock is None:
        lock = asyncio.Lock()
        _worker_locks[loop] = lock
    return lock

Handler = Callable[[AsyncSession, dict[str, Any]], Awaitable[None]]


async def enqueue_job(
    db: AsyncSession,
    kind: str,
    payload: dict[str, Any] | None = None,
    *,
    dedupe_key: str | None = None,
    max_attempts: int = 3,
) -> BackgroundJob | None:
    """Queue *kind* once per active ``dedupe_key``.

    Returns ``None`` when an identical job is already queued or running.  The
    advisory lock makes concurrent processes serialize on the same key before
    they check for an active row; the partial unique index is the final guard.

    When the active row is already *running*, this records ``rerun_requested``
    on it instead of silently dropping the state change, so the runner re-queues
    the row once after completion.  A queued (not yet started) row needs no
    flag: it has not captured any state yet, so a later run already sees the
    newest data.  The caller commits the returned row after its own data is
    committed.
    """
    payload = payload or {}
    if dedupe_key and db.bind is not None and db.bind.dialect.name == "postgresql":
        await db.execute(
            text("SELECT pg_advisory_xact_lock(hashtext(:key))"),
            {"key": dedupe_key},
        )
    if dedupe_key:
        existing_id = await db.scalar(
            select(BackgroundJob.id)
            .where(
                BackgroundJob.dedupe_key == dedupe_key,
                BackgroundJob.status.in_(("queued", "running")),
            )
            .with_for_update()
        )
        if existing_id is not None:
            # Coalesce.  A running row re-runs once after completion; a queued
            # row has captured nothing yet and needs no flag.
            await db.execute(
                update(BackgroundJob)
                .where(
                    BackgroundJob.id == existing_id,
                    BackgroundJob.status == "running",
                )
                .values(
                    rerun_requested=True,
                    updated_at=time_provider.now(),
                )
            )
            await db.flush()
            return None
    job = BackgroundJob(
        kind=kind,
        payload=payload,
        dedupe_key=dedupe_key,
        max_attempts=max_attempts,
        run_at=time_provider.now(),
    )
    db.add(job)
    await db.flush()
    return job


async def enqueue_job_in_new_session(
    kind: str,
    payload: dict[str, Any] | None = None,
    *,
    dedupe_key: str | None = None,
    max_attempts: int = 3,
) -> BackgroundJob | None:
    async with _app_db.AsyncSessionLocal() as db:
        job = await enqueue_job(
            db,
            kind,
            payload,
            dedupe_key=dedupe_key,
            max_attempts=max_attempts,
        )
        await db.commit()
        return job


async def _claim_next_job(session: AsyncSession) -> BackgroundJob | None:
    """Claim one runnable job, including a job whose worker lease expired.

    The claim is left uncommitted: the caller must ``commit()`` so the attempt
    increment and lease persist before the handler runs.
    """
    now = time_provider.now()
    lease_until = now + timedelta(seconds=LEASE_SECONDS)
    dialect = session.bind.dialect.name if session.bind else ""

    if dialect == "postgresql":
        result = await session.execute(
            text(
                """
                UPDATE background_job
                SET status = 'running',
                    attempts = attempts + 1,
                    started_at = :now,
                    lease_expires_at = :lease_until,
                    updated_at = :now
                WHERE id = (
                    SELECT id
                    FROM background_job
                    WHERE (status = 'queued' AND run_at <= :now)
                       OR (status = 'running'
                           AND (lease_expires_at IS NULL OR lease_expires_at <= :now))
                    ORDER BY CASE WHEN kind LIKE 'recalculate%' THEN 0 ELSE 1 END,
                             run_at, id
                    LIMIT 1
                    FOR UPDATE SKIP LOCKED
                )
                RETURNING id
                """
            ),
            {"now": now, "lease_until": lease_until},
        )
        job_id = result.scalar_one_or_none()
    else:
        job_id = await session.scalar(
            select(BackgroundJob.id)
            .where(
                (
                    (BackgroundJob.status == "queued")
                    & (BackgroundJob.run_at <= now)
                )
                | (
                    (BackgroundJob.status == "running")
                    & (
                        BackgroundJob.lease_expires_at.is_(None)
                        | (BackgroundJob.lease_expires_at <= now)
                    )
                )
            )
            .order_by(
                case((BackgroundJob.kind.like("recalculate%"), 0), else_=1),
                BackgroundJob.run_at,
                BackgroundJob.id,
            )
            .limit(1)
        )
        if job_id is None:
            return None
        result = await session.execute(
            update(BackgroundJob)
            .where(BackgroundJob.id == job_id)
            .values(
                status="running",
                attempts=BackgroundJob.attempts + 1,
                started_at=now,
                lease_expires_at=lease_until,
                updated_at=now,
            )
        )
        if not result.rowcount:
            return None

    if job_id is None:
        return None
    return await session.get(BackgroundJob, job_id)


async def _release_lease(job_id: int) -> None:
    """Extend the lease from outside the handler's transaction."""
    async with _app_db.AsyncSessionLocal() as db:
        await db.execute(
            update(BackgroundJob)
            .where(
                BackgroundJob.id == job_id,
                BackgroundJob.status == "running",
            )
            .values(
                lease_expires_at=time_provider.now()
                + timedelta(seconds=LEASE_SECONDS),
                updated_at=time_provider.now(),
            )
        )
        await db.commit()


async def _finalize_job(session: AsyncSession, job_id: int) -> None:
    """Finish a run: complete, or re-queue once when a rerun was requested.

    One atomic UPDATE reads the committed ``rerun_requested`` flag, so a state
    change that arrived while this job was running triggers exactly one
    follow-up run instead of being silently dropped.  A rerun resets the retry
    budget because it is a fresh unit of work, not a retry of the prior run.
    """
    now = time_provider.now()
    flag = BackgroundJob.rerun_requested
    await session.execute(
        update(BackgroundJob)
        .where(BackgroundJob.id == job_id)
        .values(
            status=case((flag, "queued"), else_="completed"),
            rerun_requested=False,
            attempts=case((flag, 0), else_=BackgroundJob.attempts),
            run_at=case((flag, now), else_=BackgroundJob.run_at),
            finished_at=case((flag, None), else_=now),
            last_error="",
            lease_expires_at=None,
            updated_at=now,
        )
    )


async def _fail_job(job_id: int, error: str) -> None:
    """Record a failed attempt: retry with backoff or terminal failure."""
    async with _app_db.AsyncSessionLocal() as db:
        job = await db.get(BackgroundJob, job_id)
        if job is None:
            return
        now = time_provider.now()
        error = error[:4000]
        if job.attempts < job.max_attempts:
            backoff = RETRY_BASE_DELAY_SECONDS * (2 ** min(job.attempts - 1, 8))
            job.status = "queued"
            job.run_at = now + timedelta(seconds=backoff)
            job.lease_expires_at = None
            job.rerun_requested = False
            job.last_error = error
        else:
            job.status = "failed"
            job.finished_at = now
            job.lease_expires_at = None
            job.rerun_requested = False
            job.last_error = error
        job.updated_at = now
        await db.commit()
        log.info(
            "durable job %s id=%s attempts=%s status=%s",
            job.kind,
            job.id,
            job.attempts,
            job.status,
        )


async def _prune_finished_jobs() -> int:
    cutoff = time_provider.now() - timedelta(days=COMPLETED_RETENTION_DAYS)
    async with _app_db.AsyncSessionLocal() as db:
        result = await db.execute(
            BackgroundJob.__table__.delete().where(
                BackgroundJob.status.in_(("completed", "failed")),
                BackgroundJob.finished_at < cutoff,
            )
        )
        await db.commit()
        return result.rowcount or 0


async def _execute_job(job: BackgroundJob) -> str | None:
    """Run a claimed job's handler. Returns an error string, or ``None`` on success.

    The handler runs in its own transaction; a success commits the terminal
    status (``completed``, or ``queued`` when a rerun was requested) atomically
    with the handler's data so a committed job can never be left stranded in
    ``running``.
    """
    handler = HANDLERS.get(job.kind)
    if handler is None:
        return f"no handler for durable job kind {job.kind!r}"

    heartbeat = asyncio.create_task(_lease_heartbeat(job.id))
    try:
        async with _app_db.AsyncSessionLocal() as session:
            try:
                await handler(session, job.payload or {})
                await _finalize_job(session, job.id)
                await session.commit()
                return None
            except Exception as exc:
                await session.rollback()
                log.exception("durable job %s id=%s failed", job.kind, job.id)
                # Class name first: telemetry groups failures by exception type.
                return f"{type(exc).__name__}: {exc}"
    finally:
        heartbeat.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await heartbeat


async def _lease_heartbeat(job_id: int) -> None:
    while True:
        await asyncio.sleep(HEARTBEAT_SECONDS)
        try:
            await _release_lease(job_id)
        except Exception:
            # A transient DB error must not silence the heartbeat for the rest of
            # a long handler; retry on the next beat so the lease stays alive.
            log.warning("durable job id=%s heartbeat failed", job_id, exc_info=True)


async def run_durable_jobs_once(
    max_jobs: int | None = WORKER_MAX_JOBS_PER_TICK,
    time_budget_seconds: float | None = WORKER_TICK_TIME_BUDGET_SECONDS,
) -> int:
    """Drain a bounded batch: claim and run jobs until none remain.

    Stops when no runnable job is left, *max_jobs* have run, or
    *time_budget_seconds* has elapsed. A per-loop lock serializes callers so
    a scheduled tick and a kicked run never overlap; claims additionally use
    ``FOR UPDATE SKIP LOCKED`` across processes. Old finished rows are pruned
    on an hourly cadence.
    """
    async with _get_worker_lock():
        return await _run_durable_jobs_once_locked(max_jobs, time_budget_seconds)


async def _run_durable_jobs_once_locked(
    max_jobs: int | None, time_budget_seconds: float | None
) -> int:
    global _last_prune_at

    started = time.monotonic()
    processed = 0
    while max_jobs is None or processed < max_jobs:
        if time_budget_seconds is not None and processed > 0:
            if time.monotonic() - started >= time_budget_seconds:
                break
        async with _app_db.AsyncSessionLocal() as session:
            job = await _claim_next_job(session)
            if job is None:
                break
            await session.commit()

        error = await _execute_job(job)
        if error is not None:
            await _fail_job(job.id, error)
        processed += 1

    # The worker ticks every few seconds; scanning finished rows on every tick
    # would waste a write query per tick.  An hourly sweep is enough for a
    # seven-day retention window.
    now_monotonic = time.monotonic()
    if _last_prune_at is None or now_monotonic - _last_prune_at >= PRUNE_INTERVAL_SECONDS:
        _last_prune_at = now_monotonic
        await _prune_finished_jobs()
    return processed


async def run_durable_job_worker() -> int:
    return await run_durable_jobs_once()


def kick_durable_worker(background_tasks) -> None:
    """Drain a bounded batch immediately after the response is sent.

    Serialized by the same per-loop lock as the scheduled worker, so a kicked
    run can never overlap a tick.
    """
    background_tasks.add_task(run_durable_jobs_once)


async def count_running_without_lease(db: AsyncSession) -> int:
    """Jobs stuck in ``running`` with no lease; always 0 on a healthy system.

    The claim path sets ``lease_expires_at`` atomically with ``status='running'``
    and terminal transitions clear it, so this is a verification hook.
    """
    count = await db.scalar(
        select(func.count())
        .select_from(BackgroundJob)
        .where(
            BackgroundJob.status == "running",
            BackgroundJob.lease_expires_at.is_(None),
        )
    )
    return int(count or 0)


async def get_durable_job_backlog(db: AsyncSession) -> dict[str, int]:
    """Backlog metric for /api/system-health: active counts and total backlog."""
    rows = (
        await db.execute(
            select(BackgroundJob.status, func.count()).group_by(BackgroundJob.status)
        )
    ).all()
    counts = {status: int(count) for status, count in rows}
    queued = counts.get("queued", 0)
    running = counts.get("running", 0)
    return {
        "queued": queued,
        "running": running,
        "failed": counts.get("failed", 0),
        "completed": counts.get("completed", 0),
        "backlog": queued + running,
    }


@contextlib.asynccontextmanager
async def _queue_recalc_lock():
    """Serialize queue-recalculation jobs across workers and processes.

    A queue rebuild rewrites shared inbox capacity, so a global rebuild and a
    campaign rebuild (or two campaign rebuilds sharing an inbox) must never run
    concurrently.  On Postgres we hold a session-scoped advisory lock on a
    dedicated connection for the handler's whole lifetime — the handler commits
    checkpoints mid-way, so a transaction-scoped lock would be released too
    early.  On SQLite this is a no-op so the deterministic test suite needs no
    real locking.
    """
    engine = _app_db.engine
    if engine is None or engine.dialect.name != "postgresql":
        yield
        return
    async with engine.connect() as conn:
        await conn.execute(
            text("SELECT pg_advisory_lock(hashtext(:key))"),
            {"key": RECALC_LOCK_KEY},
        )
        await conn.commit()  # session-level lock persists; avoid idle-in-txn
        try:
            yield
        finally:
            try:
                await conn.execute(
                    text("SELECT pg_advisory_unlock(hashtext(:key))"),
                    {"key": RECALC_LOCK_KEY},
                )
                await conn.commit()
            finally:
                await conn.close()


async def _handle_recalculate_global(
    session: AsyncSession, payload: dict[str, Any]
) -> None:
    async with _queue_recalc_lock():
        from app.routers.schedule import recalculate_all_campaigns

        await recalculate_all_campaigns(session)


async def _handle_recalculate_campaign(
    session: AsyncSession, payload: dict[str, Any]
) -> None:
    async with _queue_recalc_lock():
        from app.queue_mode import MODE_LEGACY, get_mode

        campaign_id = payload.get("campaign_id")
        if campaign_id is None:
            raise RuntimeError("recalculate_campaign payload missing campaign_id")
        if await get_mode(session) == MODE_LEGACY:
            from app.queue_classic import recalculate_campaign_classic

            await recalculate_campaign_classic(session, int(campaign_id))
            return

        from app.queue_logic import recalculate_campaign

        await recalculate_campaign(session, int(campaign_id))


async def _handle_webhook_delivery(
    session: AsyncSession, payload: dict[str, Any]
) -> None:
    from app.webhooks import deliver_webhook_payload

    await deliver_webhook_payload(session, payload)


async def _handle_notification_dispatch(
    session: AsyncSession, payload: dict[str, Any]
) -> None:
    from app.notifications import dispatch_notification

    await dispatch_notification(
        session,
        str(payload.get("event_type") or ""),
        payload.get("data") or {},
    )


async def _handle_retention_sweep(
    session: AsyncSession, payload: dict[str, Any]
) -> None:
    from app.retention import run_retention_sweep

    await run_retention_sweep(session)


async def _handle_queue_audit(session: AsyncSession, payload: dict[str, Any]) -> None:
    """Run the queue-invariant audit. app.queue_audit is imported lazily so the
    worker registers before that module lands."""
    from app.queue_audit import handle_audit_job

    await handle_audit_job(session, payload)


async def _handle_queue_horizon_extend(
    session: AsyncSession, payload: dict[str, Any]
) -> None:
    """Extend the queue horizon; skip/log when the hook is absent or mode is legacy."""
    try:
        from app.queue_mode import MODE_LEGACY, get_mode
        from app.queue_logic import extend_queue_horizon

        if await get_mode(session) == MODE_LEGACY:
            return
    except ImportError:
        log.warning(
            "app.queue_logic.extend_queue_horizon unavailable; skipping queue horizon extend"
        )
        return
    except Exception:
        log.warning("queue horizon extend import failed", exc_info=True)
        return

    result = extend_queue_horizon(session)
    if inspect.isawaitable(result):
        await result


def queue_audit_interval_seconds() -> int:
    """Audit cadence from app.queue_audit.AUDIT_INTERVAL_SECONDS (lazy; default 43200)."""
    try:
        from app.queue_audit import AUDIT_INTERVAL_SECONDS

        return max(1, int(AUDIT_INTERVAL_SECONDS))
    except Exception:
        log.warning("app.queue_audit.AUDIT_INTERVAL_SECONDS unavailable; using 600s")
        return 600


async def enqueue_queue_audit_job() -> None:
    """Scheduler entry point for the durable queue-audit job.

    Module-level callable (Postgres job store pickles by reference); the audit
    module is imported lazily inside so scheduling works before it exists.
    """
    try:
        from app.queue_audit import enqueue_audit_job
    except Exception:
        log.warning("app.queue_audit unavailable; skipping queue audit enqueue", exc_info=True)
        return
    try:
        await enqueue_audit_job()
    except Exception:
        log.warning("queue audit enqueue failed", exc_info=True)


async def enqueue_queue_horizon_extend_job() -> None:
    """Scheduler entry point: enqueue a periodic durable queue-horizon extension."""
    await enqueue_job_in_new_session(
        QUEUE_HORIZON_EXTEND_JOB_KIND,
        dedupe_key=QUEUE_HORIZON_EXTEND_JOB_KIND,
    )


async def _handle_csv_import(session: AsyncSession, payload: dict[str, Any]) -> None:
    """Import a staged CSV, committing and checkpointing every batch.

    The job row carries ``row_offset``; a retry after a crash re-reads the file
    and skips the committed prefix, so the import resumes instead of restarting
    and a replayed batch cannot enroll a lead twice.
    """
    from pathlib import Path

    from app.csv_import import CsvLeadReader, delete_staged_import, process_csv_import
    from app.models import Campaign

    # Work on a copy: *payload* is the JSON value loaded with the job row, and
    # mutating it in place makes SQLAlchemy compare the new value against the
    # already-mutated old one, so the UPDATE is silently skipped.
    payload = dict(payload)
    campaign_id = payload.get("campaign_id")
    staged_path = payload.get("staged_path")
    campaign = (
        await session.get(Campaign, int(campaign_id)) if campaign_id is not None else None
    )

    job_id = payload.get("job_id")
    job = await session.get(BackgroundJob, int(job_id)) if job_id is not None else None

    # A crash between the final commit and staged-file removal can retry a
    # fully imported job; committed progress proves no rows remain, so finish
    # instead of retrying against a missing file.
    if payload.get("finalized"):
        if staged_path:
            delete_staged_import(staged_path)
        await session.commit()
        # The verification task is launched after the final commit, so a crash
        # between the two leaves its batch pending; recover it on the retry.
        if payload.get("verify_emails") and campaign is not None:
            from app.csv_import import pending_verification_lead_ids
            from app.routers.campaigns import _run_background_verification

            pending_ids = await pending_verification_lead_ids(session, campaign.id)
            if pending_ids:
                asyncio.create_task(_run_background_verification(pending_ids))
        return

    if campaign is None or not staged_path or not Path(staged_path).exists():
        delete_staged_import(staged_path)
        raise RuntimeError("staged CSV missing or campaign no longer exists")

    base = {
        key: int(payload.get(key) or 0)
        for key in ("added", "already_enrolled", "duplicates_in_batch", "errors")
    }
    base_duplicates = list(payload.get("duplicate_leads") or [])

    async def checkpoint(rows_done: int, stats: dict[str, Any]) -> None:
        payload["row_offset"] = rows_done
        for key in base:
            payload[key] = base[key] + int(stats.get(key) or 0)
        payload["duplicate_leads"] = (
            base_duplicates + list(stats.get("duplicate_leads") or [])
        )[:100]
        if job is not None:
            job.payload = dict(payload)
        await session.commit()

    with open(staged_path, "r", encoding="utf-8-sig", newline="") as fh:
        reader = CsvLeadReader(fh)
        result = await process_csv_import(
            session,
            campaign=campaign,
            reader=reader,
            skip_duplicates=bool(payload.get("skip_duplicates", True)),
            verify_emails=bool(payload.get("verify_emails", False)),
            start_row=int(payload.get("row_offset") or 0),
            checkpoint=checkpoint,
        )

    payload["row_offset"] = result["rows_done"]
    for key in base:
        payload[key] = base[key] + int(result.get(key) or 0)
    payload["duplicate_leads"] = (
        base_duplicates + list(result["duplicate_leads"])
    )[:100]
    # Committed progress proves a fully imported job; a retry after a crash
    # between here and staged-file removal must not retry against a missing file.
    payload["finalized"] = True
    if job is not None:
        job.payload = dict(payload)
    # Commit the final payload/progress BEFORE removing the staged file.
    await session.commit()
    delete_staged_import(staged_path)

    # Verification and provider lookups are best-effort follow-ups; launched
    # only after the import and its progress are committed, so a lost task
    # never loses leads.
    from app.routers.campaigns import (
        _detect_providers_background,
        _run_background_verification,
    )

    if result["verification_lead_ids"]:
        asyncio.create_task(
            _run_background_verification(result["verification_lead_ids"])
        )
    if result["needs_bg"]:
        asyncio.create_task(_detect_providers_background(result["needs_bg"]))


HANDLERS: dict[str, Handler] = {
    "recalculate_global": _handle_recalculate_global,
    "recalculate_campaign": _handle_recalculate_campaign,
    "webhook_delivery": _handle_webhook_delivery,
    "notification_dispatch": _handle_notification_dispatch,
    "retention_sweep": _handle_retention_sweep,
    "csv_import": _handle_csv_import,
    QUEUE_AUDIT_JOB_KIND: _handle_queue_audit,
    QUEUE_HORIZON_EXTEND_JOB_KIND: _handle_queue_horizon_extend,
}
