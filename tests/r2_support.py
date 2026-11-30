"""Shared plumbing for the round-2 queue verification harness.

These helpers deliberately import app modules lazily: the harness must import
cleanly on the current tree (where the rewritten queue engine does not exist
yet) and report the missing interface instead of a collection error.
"""
from __future__ import annotations

import importlib
import os
from datetime import datetime, timedelta

import asyncpg
import pytest
from sqlalchemy import func, select, text
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

DEFAULT_PG_URL = (
    "postgresql+asyncpg://postgres:postgres@127.0.0.1:5461/quickly_r2_tests"
)

# Rewritten-engine entry points, most specific first.  The current tree only
# has the last one.
REBUILD_CANDIDATES = (
    ("app.queue_engine", "recalculate_global"),
    ("app.queue_engine", "rebuild_global"),
    ("app.queue_engine", "rebuild_global_queue"),
    ("app.queue_engine", "run_global_rebuild"),
    ("app.queue_logic", "recalculate_global"),
    ("app.queue_logic", "rebuild_global_queue"),
    ("app.queue_logic", "rebuild_queue"),
    ("app.queue_logic", "run_global_rebuild"),
    ("app.routers.schedule", "recalculate_all_campaigns"),
)

AUDIT_CANDIDATES = ("run_audit", "audit_queue", "audit_once")


def r2_pg_url() -> str:
    raw = (
        os.getenv("QUICKLY_R2_TEST_URL")
        or os.getenv("R2_DATABASE_URL")
        or DEFAULT_PG_URL
    ).strip()
    if raw.startswith("postgres://"):
        raw = raw.replace("postgres://", "postgresql+asyncpg://", 1)
    elif raw.startswith("postgresql://"):
        raw = raw.replace("postgresql://", "postgresql+asyncpg://", 1)
    return raw


def dsn_for_asyncpg(url: str | None = None) -> str:
    return make_url(url or r2_pg_url()).set(drivername="postgresql").render_as_string(
        hide_password=False
    )


def redacted(url: str | None = None) -> str:
    return make_url(url or r2_pg_url()).render_as_string(hide_password=True)


async def require_postgres(url: str | None = None) -> None:
    """Skip when no dedicated Postgres is configured or it is unreachable.

    These suites drop and recreate every table, so they must never default to a
    shared database: an explicit ``QUICKLY_R2_TEST_URL`` (or ``R2_DATABASE_URL``)
    is required.
    """
    configured = " ".join(
        filter(None, (os.getenv("QUICKLY_R2_TEST_URL"), os.getenv("R2_DATABASE_URL")))
    ).strip()
    if not configured:
        pytest.skip("set QUICKLY_R2_TEST_URL to a disposable Postgres to run the queue harness")

    target = url or r2_pg_url()
    if not target.startswith("postgresql"):
        pytest.skip("round-2 queue harness requires PostgreSQL")
    try:
        conn = await asyncpg.connect(dsn_for_asyncpg(target), timeout=3)
    except Exception as exc:  # pragma: no cover - environment dependent
        pytest.skip(f"PostgreSQL unavailable at {redacted(target)}: {exc}")
    else:
        await conn.close()


def make_engine(url: str | None = None, *, pool_size: int = 5):
    return create_async_engine(
        url or r2_pg_url(),
        pool_size=pool_size,
        max_overflow=max(pool_size, 10),
        pool_pre_ping=True,
    )


def session_factory(engine):
    return async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)


def patch_app_database(monkeypatch, engine):
    """Point ``app.database`` at the harness engine.

    Durable-job enqueue, telemetry rollups and audit repair all open their own
    sessions through this module.
    """
    from app import database as app_db

    factory = session_factory(engine)
    monkeypatch.setattr(app_db, "engine", engine)
    monkeypatch.setattr(app_db, "AsyncSessionLocal", factory)
    return factory


async def reset_schema(engine) -> None:
    from app.database import Base
    from app import models  # noqa: F401 - registers tables on Base.metadata

    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.drop_all)
        await conn.run_sync(Base.metadata.create_all)


async def resolve_rebuild():
    """Return ``(module_name, function_name, callable)`` for the global rebuild."""
    for module_name, func_name in REBUILD_CANDIDATES:
        try:
            module = importlib.import_module(module_name)
        except ImportError:
            continue
        fn = getattr(module, func_name, None)
        if callable(fn):
            return module_name, func_name, fn
    raise AssertionError(
        "No global queue rebuild entry point found; expected one of "
        + ", ".join(f"{m}.{f}" for m, f in REBUILD_CANDIDATES)
    )


def rebuild_entry() -> str:
    for module_name, func_name in REBUILD_CANDIDATES:
        try:
            module = importlib.import_module(module_name)
        except ImportError:
            continue
        if callable(getattr(module, func_name, None)):
            return f"{module_name}:{func_name}"
    raise AssertionError("No global queue rebuild entry point found")


def resolve_audit():
    from app import queue_audit

    for name in AUDIT_CANDIDATES:
        fn = getattr(queue_audit, name, None)
        if callable(fn):
            return fn
    raise AssertionError(
        "queue_audit has no audit entry point; expected "
        + " / ".join(AUDIT_CANDIDATES)
    )


def audit_codes(result) -> set[str]:
    """Normalise either the agreed dict shape or an object return."""
    if result is None:
        return set()
    if isinstance(result, dict):
        codes = set(result.get("codes") or [])
        codes |= set((result.get("violations") or {}).keys())
        return codes
    codes = set(getattr(result, "codes", None) or [])
    violations = getattr(result, "violations", None) or {}
    if isinstance(violations, dict):
        codes |= set(violations)
    return codes


def slot_count_from_result(result) -> int:
    if isinstance(result, dict):
        for key in ("slots", "total_slots", "slot_count"):
            if key in result and result[key] is not None:
                return int(result[key])
    return 0


async def count_slots(session) -> int:
    from app.models import QueueSlot

    return int((await session.scalar(select(func.count(QueueSlot.id)))) or 0)


async def seed_enrollments(
    session: AsyncSession,
    campaign_id: int,
    count: int,
    *,
    prefix: str = "r2",
    batch: int = 5000,
) -> None:
    """Bulk-create leads and their enrollments; no queue slots are created."""
    from app.models import CampaignLead, Lead

    for start in range(0, count, batch):
        stop = min(start + batch, count)
        emails = [f"{prefix}-{i}@example.test" for i in range(start, stop)]
        rows = await session.execute(
            Lead.__table__.insert().returning(Lead.id),
            [{"email": email, "name": f"{prefix} {i}"} for i, email in enumerate(emails, start)],
        )
        lead_ids = [row[0] for row in rows.all()]
        crows = await session.execute(
            CampaignLead.__table__.insert().returning(CampaignLead.id),
            [
                {
                    "campaign_id": campaign_id,
                    "lead_id": lead_id,
                    "enrolled_at": datetime.utcnow(),
                    "enrollment_status": "active",
                }
                for lead_id in lead_ids
            ],
        )
        crows.all()
        await session.commit()


async def seed_slots_for_every_enrollment(
    session: AsyncSession, inbox_id: int, *, scheduled: datetime | None = None
) -> None:
    """Fill the queue from the enrolled set (idempotent on the unique key)."""
    when = scheduled or (datetime.utcnow() + timedelta(days=1)).replace(
        hour=9, minute=0, second=0, microsecond=0
    )
    await session.execute(
        text(
            """
            INSERT INTO queue_slot
                (campaign_lead_id, inbox_id, sequence_index, scheduled_date, position_in_day)
            SELECT id, :inbox_id, 0, :when,
                   row_number() OVER (ORDER BY id)
            FROM campaign_lead
            ON CONFLICT (campaign_lead_id, sequence_index) DO NOTHING
            """
        ),
        {"inbox_id": inbox_id, "when": when},
    )
    await session.commit()


async def sample_slot_count(conn: asyncpg.Connection) -> int:
    return int(await conn.fetchval("SELECT count(*) FROM queue_slot"))


def async_timeout_seconds(default: int) -> int:
    raw = os.getenv("QUICKLY_R2_REBUILD_TIMEOUT")
    try:
        return int(raw) if raw else default
    except ValueError:
        return default


async def make_scale_fixture(
    session: AsyncSession,
    enrollments: int,
    *,
    inbox_cap: int = 200_000,
    prefix: str = "r2scale",
):
    """One campaign, one inbox, one step, *enrollments* bulk enrollments."""
    from app.models import Campaign, CampaignInbox, Inbox, Sequence

    inbox = Inbox(
        email=f"{prefix}@example.test",
        display_name="R2 scale inbox",
        max_emails_per_day=inbox_cap,
        wait_minutes_between=1,
        max_jitter_seconds=0,
        provider="smtp",
    )
    session.add(inbox)
    await session.flush()

    campaign = Campaign(
        name="R2 scale campaign",
        sending_days=[0, 1, 2, 3, 4, 5, 6],
        sending_hours_start="00:00",
        sending_hours_end="23:59",
        wait_minutes_between=0,
        paused=False,
        match_lead_provider=False,
        custom_sequence_mode="wait_for_all",
    )
    session.add(campaign)
    await session.flush()

    session.add(CampaignInbox(campaign_id=campaign.id, inbox_id=inbox.id, position=0))
    session.add(
        Sequence(
            campaign_id=campaign.id,
            position=0,
            subject="R2 scale",
            body="R2 scale",
            wait_days_after_previous=0,
            sequence_type="standard",
        )
    )
    await session.commit()

    await seed_enrollments(session, campaign.id, enrollments, prefix=prefix)
    return campaign, inbox
