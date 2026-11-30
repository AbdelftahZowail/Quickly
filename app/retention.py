"""Bounded retention sweeps for high-volume event tables.

Retention is a product policy, so it is configurable and defaults to keeping a
conservative window. Deletes run in batches inside their own commits so a big
table cannot hold a long transaction or exhaust memory.
"""
from __future__ import annotations

import logging
import os
from datetime import timedelta

from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from app import time as time_provider
from app.models import EmailClick, EmailOpen, Notification

log = logging.getLogger("quickly.retention")


def _int_env(name: str, default: int, *, minimum: int = 0) -> int:
    """Parse an integer env var defensively; warn + fall back, never crash."""
    raw = os.getenv(name)
    if raw is None or raw.strip() == "":
        return default
    try:
        return max(minimum, int(raw.strip()))
    except ValueError:
        log.warning("invalid %s=%r; using default %s", name, raw, default)
        return default


def _days_env(name: str, default: int) -> int:
    return _int_env(name, default, minimum=0)


RETENTION_BATCH = _int_env("QUICKLY_RETENTION_BATCH", 5000, minimum=1)
TRACKING_RETENTION_DAYS = _days_env("QUICKLY_TRACKING_RETENTION_DAYS", 365)
NOTIFICATION_RETENTION_DAYS = _days_env("QUICKLY_NOTIFICATION_RETENTION_DAYS", 90)


async def _delete_older_than(db: AsyncSession, model, column, cutoff) -> int:
    total = 0
    while True:
        ids = (
            await db.execute(
                select(model.id).where(column < cutoff).order_by(model.id).limit(RETENTION_BATCH)
            )
        ).scalars().all()
        if not ids:
            break
        result = await db.execute(delete(model).where(model.id.in_(ids)))
        await db.commit()
        total += result.rowcount or 0
    return total


async def sweep_tracking_events(db: AsyncSession, *, now=None) -> dict[str, int]:
    if TRACKING_RETENTION_DAYS <= 0:
        return {"opens": 0, "clicks": 0}
    now = now or time_provider.utcnow()
    cutoff = now - timedelta(days=TRACKING_RETENTION_DAYS)
    opens = await _delete_older_than(db, EmailOpen, EmailOpen.opened_at, cutoff)
    clicks = await _delete_older_than(db, EmailClick, EmailClick.clicked_at, cutoff)
    return {"opens": opens, "clicks": clicks}


async def sweep_notifications(db: AsyncSession, *, now=None) -> dict[str, int]:
    if NOTIFICATION_RETENTION_DAYS <= 0:
        return {"notifications": 0}
    now = now or time_provider.utcnow()
    cutoff = now - timedelta(days=NOTIFICATION_RETENTION_DAYS)
    deleted = await _delete_older_than(db, Notification, Notification.created_at, cutoff)
    return {"notifications": deleted}


async def run_retention_sweep(db: AsyncSession, *, now=None) -> dict[str, int]:
    result = {
        **await sweep_tracking_events(db, now=now),
        **await sweep_notifications(db, now=now),
    }
    log.info("retention sweep: %s", result)
    return result


async def enqueue_retention_sweep_job() -> None:
    """Scheduler entry point: the sweep itself runs as a durable job.

    A module-level callable is required because the Postgres job store pickles
    scheduled jobs by reference.
    """
    from app.durable_jobs import enqueue_job_in_new_session

    await enqueue_job_in_new_session(
        "retention_sweep", dedupe_key="retention_sweep", max_attempts=1
    )
