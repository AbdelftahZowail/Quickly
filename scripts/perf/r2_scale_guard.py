#!/usr/bin/env python3
"""Manual 120k proof for the global queue rebuild.

Seeds a disposable Postgres database with 120k enrollments, runs the global
rebuild while sampling ``select count(*) from queue_slot`` every 0.5 s on a
separate connection, and prints one JSON result.

    .venv/bin/python scripts/perf/r2_scale_guard.py --reset
    .venv/bin/python scripts/perf/r2_scale_guard.py --enrollments 120000 \
        --url postgresql+asyncpg://postgres:postgres@127.0.0.1:5461/quickly_r2_tests

``ok`` is true only when no post-start sample was zero and the final queue is
non-empty.  ``--reset`` drops and recreates the schema; without it the script
reuses the existing one and adds another campaign.
"""
from __future__ import annotations

import argparse
import asyncio
import importlib
import json
import os
import sys
import time
from datetime import datetime, timedelta
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO_ROOT))

DEFAULT_URL = "postgresql+asyncpg://postgres:postgres@127.0.0.1:5461/quickly_r2_tests"
SAMPLE_SECONDS = 0.5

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


def _resolve_rebuild():
    for module_name, func_name in REBUILD_CANDIDATES:
        try:
            module = importlib.import_module(module_name)
        except ImportError:
            continue
        fn = getattr(module, func_name, None)
        if callable(fn):
            return module_name, func_name, fn
    raise RuntimeError(
        "no global rebuild entry point; tried "
        + ", ".join(f"{m}.{f}" for m, f in REBUILD_CANDIDATES)
    )


async def _seed(session, enrollments: int, prefix: str):
    from app.models import Campaign, CampaignInbox, Inbox, Sequence

    inbox = Inbox(
        email=f"{prefix}@example.test",
        display_name="R2 120k inbox",
        max_emails_per_day=max(enrollments, 200_000),
        wait_minutes_between=1,
        max_jitter_seconds=0,
        provider="smtp",
    )
    session.add(inbox)
    await session.flush()
    campaign = Campaign(
        name=f"{prefix} campaign",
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
            subject="scale",
            body="scale",
            wait_days_after_previous=0,
            sequence_type="standard",
        )
    )
    await session.commit()

    from app.models import CampaignLead, Lead

    batch = 5000
    for start in range(0, enrollments, batch):
        stop = min(start + batch, enrollments)
        rows = await session.execute(
            Lead.__table__.insert().returning(Lead.id),
            [
                {"email": f"{prefix}-{i}@example.test", "name": f"{prefix} {i}"}
                for i in range(start, stop)
            ],
        )
        lead_ids = [row[0] for row in rows.all()]
        awaits = await session.execute(
            CampaignLead.__table__.insert().returning(CampaignLead.id),
            [
                {
                    "campaign_id": campaign.id,
                    "lead_id": lead_id,
                    "enrolled_at": datetime.utcnow(),
                    "enrollment_status": "active",
                }
                for lead_id in lead_ids
            ],
        )
        awaits.all()
        await session.commit()
    return campaign.id, inbox.id


async def _seed_slots(session, inbox_id: int) -> int:
    from sqlalchemy import text

    when = (datetime.utcnow() + timedelta(days=1)).replace(
        hour=9, minute=0, second=0, microsecond=0
    )
    await session.execute(
        text(
            """
            INSERT INTO queue_slot
                (campaign_lead_id, inbox_id, sequence_index, scheduled_date, position_in_day)
            SELECT id, :inbox_id, 0, :when, row_number() OVER (ORDER BY id)
            FROM campaign_lead
            ON CONFLICT (campaign_lead_id, sequence_index) DO NOTHING
            """
        ),
        {"inbox_id": inbox_id, "when": when},
    )
    await session.commit()
    return int(await session.scalar(text("SELECT count(*) FROM queue_slot")) or 0)


async def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--url", default=os.getenv("R2_DATABASE_URL", DEFAULT_URL))
    parser.add_argument("--enrollments", type=int, default=120_000)
    parser.add_argument("--prefix", default="r2guard")
    parser.add_argument("--reset", action="store_true", help="drop and recreate the schema")
    parser.add_argument("--json-out", default="", help="also write the result JSON here")
    parser.add_argument("--timeout", type=int, default=1800)
    args = parser.parse_args()

    url = args.url
    if url.startswith("postgres://"):
        url = url.replace("postgres://", "postgresql+asyncpg://", 1)
    elif url.startswith("postgresql://"):
        url = url.replace("postgresql://", "postgresql+asyncpg://", 1)
    os.environ["TEST_DATABASE_URL"] = url
    os.environ.setdefault("QUICKLY_DEBUG_SCHEDULE", "0")

    import asyncpg
    from sqlalchemy.engine import make_url
    from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

    from app.database import Base
    from app import models  # noqa: F401 - registers tables on Base.metadata

    dsn = make_url(url).set(drivername="postgresql").render_as_string(hide_password=False)
    redacted = make_url(url).render_as_string(hide_password=True)

    result = {
        "url": redacted,
        "enrollments": args.enrollments,
        "sample_seconds": SAMPLE_SECONDS,
        "ok": False,
        "error": None,
    }

    engine = create_async_engine(url, pool_size=5, max_overflow=10)
    session_factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    try:
        if args.reset:
            async with engine.begin() as conn:
                await conn.run_sync(Base.metadata.drop_all)
                await conn.run_sync(Base.metadata.create_all)
        else:
            async with engine.begin() as conn:
                await conn.run_sync(Base.metadata.create_all)

        started = time.perf_counter()
        async with session_factory() as session:
            campaign_id, inbox_id = await _seed(session, args.enrollments, args.prefix)
            result["seeded_slots"] = await _seed_slots(session, inbox_id)
        result["seed_seconds"] = round(time.perf_counter() - started, 2)
        result["campaign_id"] = campaign_id

        module_name, func_name, rebuild = _resolve_rebuild()
        result["entry"] = f"{module_name}.{func_name}"

        sampler = await asyncpg.connect(dsn)
        samples: list[int] = []
        stop = asyncio.Event()

        async def sample() -> None:
            while not stop.is_set():
                samples.append(int(await sampler.fetchval("SELECT count(*) FROM queue_slot")))
                try:
                    await asyncio.wait_for(stop.wait(), timeout=SAMPLE_SECONDS)
                except asyncio.TimeoutError:
                    pass

        sampler_task = asyncio.create_task(sample())
        rebuild_started = time.perf_counter()
        try:
            async with session_factory() as session:
                await asyncio.wait_for(rebuild(session), timeout=args.timeout)
                await session.commit()
        finally:
            stop.set()
            await sampler_task
            samples.append(int(await sampler.fetchval("SELECT count(*) FROM queue_slot")))
            await sampler.close()
            result["rebuild_seconds"] = round(time.perf_counter() - rebuild_started, 2)

        after_first = samples[1:] or samples
        result.update(
            {
                "samples": len(samples),
                "min_after_first": min(after_first),
                "zeros_after_first": sum(1 for value in after_first if value == 0),
                "final_count": samples[-1] if samples else 0,
                "first_sample": samples[0] if samples else 0,
            }
        )
        result["ok"] = result["zeros_after_first"] == 0 and result["final_count"] > 0
    except Exception as exc:  # noqa: BLE001 - the JSON is the report
        result["error"] = f"{type(exc).__name__}: {exc}"
    finally:
        await engine.dispose()

    text = json.dumps(result, indent=2, sort_keys=True)
    print(text)
    if args.json_out:
        Path(args.json_out).write_text(text + "\n", encoding="utf-8")
    return 0 if result["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
