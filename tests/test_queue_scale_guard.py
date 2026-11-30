"""Scale guards for the global queue rebuild (PostgreSQL only).

Contract pinned by this file:

* A global rebuild over an enrollment set larger than the 32,767 bind-parameter
  ceiling must run to completion without ``InterfaceError`` and leave slots.
* The queue is never observably empty while a rebuild runs: the engine may
  build into staging, but the reader must always see the previous generation.
* A placement failure aborts the rebuild without destroying the previous
  slots (no clear-then-place window that can strand an empty queue).

Set ``QUICKLY_RUN_120K=1`` for the full 120k dataset.  Without it the file
seeds 35,000 enrollments, which is already over the bind-parameter ceiling.
"""
from __future__ import annotations

import asyncio
import os
import sys
from pathlib import Path

import asyncpg
import pytest
import pytest_asyncio
from sqlalchemy import text

from tests.r2_support import (
    async_timeout_seconds,
    count_slots,
    dsn_for_asyncpg,
    make_engine,
    make_scale_fixture,
    patch_app_database,
    r2_pg_url,
    rebuild_entry,
    require_postgres,
    reset_schema,
    resolve_rebuild,
    sample_slot_count,
    seed_slots_for_every_enrollment,
    session_factory,
)

REPO_ROOT = Path(__file__).resolve().parents[1]

SEED_COUNT = 120_000 if os.getenv("QUICKLY_RUN_120K", "").strip() == "1" else 35_000
SAMPLE_SECONDS = 0.5

SUBPROCESS_REBUILD = r"""
import asyncio
import importlib
import os

module_name, func_name = os.environ["R2_REBUILD_ENTRY"].split(":", 1)
module = importlib.import_module(module_name)
rebuild = getattr(module, func_name)

async def main():
    from app.database import AsyncSessionLocal
    async with AsyncSessionLocal() as session:
        await rebuild(session)
        await session.commit()
    print("REBUILD_OK")

asyncio.run(main())
"""


@pytest_asyncio.fixture(scope="module", loop_scope="module")
async def seeded():
    url = r2_pg_url()
    await require_postgres(url)
    engine = make_engine(url, pool_size=4)
    async with engine.begin() as conn:
        await conn.execute(text("DROP EVENT TRIGGER IF EXISTS r2_fail_ddl"))
        await conn.execute(text("DROP FUNCTION IF EXISTS r2_attach_fail_trigger() CASCADE"))
    await reset_schema(engine)
    async with session_factory(engine)() as session:
        campaign, inbox = await make_scale_fixture(session, SEED_COUNT)
        campaign_id, inbox_id = campaign.id, inbox.id
    await engine.dispose()
    return {"url": url, "campaign_id": campaign_id, "inbox_id": inbox_id}


@pytest_asyncio.fixture
async def db_engine(seeded, monkeypatch):
    engine = make_engine(seeded["url"], pool_size=8)
    patch_app_database(monkeypatch, engine)
    try:
        yield engine
    finally:
        try:
            async with engine.begin() as conn:
                await conn.execute(text("DROP EVENT TRIGGER IF EXISTS r2_fail_ddl"))
                await conn.execute(
                    text("DROP FUNCTION IF EXISTS r2_attach_fail_trigger() CASCADE")
                )
                await conn.execute(
                    text("DROP FUNCTION IF EXISTS r2_inject_placement_failure() CASCADE")
                )
                await conn.execute(text("DROP SEQUENCE IF EXISTS r2_fail_hits"))
        finally:
            await engine.dispose()


async def _ensure_queue_populated(engine, inbox_id: int) -> int:
    """Leave a generation of slots in place for the next rebuild to replace."""
    async with session_factory(engine)() as session:
        if await count_slots(session) == 0:
            await seed_slots_for_every_enrollment(session, inbox_id)
        return await count_slots(session)


@pytest.mark.asyncio
async def test_rebuild_over_bind_parameter_limit(db_engine, seeded):
    """35k (or 120k) enrollments: completes, leaves slots, no InterfaceError."""
    module_name, func_name, rebuild = await resolve_rebuild()
    timeout = async_timeout_seconds(1200 if SEED_COUNT >= 120_000 else 600)

    async with session_factory(db_engine)() as session:
        try:
            await asyncio.wait_for(rebuild(session), timeout=timeout)
        except Exception as exc:  # noqa: BLE001 - surface the real failure
            if "InterfaceError" in type(exc).__name__:
                pytest.fail(
                    f"{module_name}.{func_name} exceeded the bind-parameter limit "
                    f"at {SEED_COUNT} enrollments: {exc}"
                )
            raise

    async with session_factory(db_engine)() as session:
        slots = await count_slots(session)
    assert slots > 0, (
        f"{module_name}.{func_name} completed over {SEED_COUNT} enrollments "
        "but produced no queue slots"
    )


@pytest.mark.asyncio
async def test_queue_never_empty_during_rebuild(db_engine, seeded):
    """A reader polling the live queue must never see a cleared generation."""
    before = await _ensure_queue_populated(db_engine, seeded["inbox_id"])
    assert before > 0

    entry = rebuild_entry()
    env = os.environ.copy()
    env.update(
        {
            "TEST_DATABASE_URL": seeded["url"],
            "R2_REBUILD_ENTRY": entry,
            "PYTHONPATH": str(REPO_ROOT),
            "QUICKLY_DEBUG_SCHEDULE": "0",
        }
    )

    conn = await asyncpg.connect(dsn_for_asyncpg(seeded["url"]))
    try:
        proc = await asyncio.create_subprocess_exec(
            sys.executable,
            "-c",
            SUBPROCESS_REBUILD,
            cwd=str(REPO_ROOT),
            env=env,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        waiter = asyncio.create_task(proc.communicate())
        samples: list[int] = []
        deadline = asyncio.get_running_loop().time() + async_timeout_seconds(900)

        while True:
            try:
                samples.append(
                    await asyncio.wait_for(sample_slot_count(conn), timeout=10)
                )
            except asyncio.TimeoutError:
                # A swap that holds an ACCESS EXCLUSIVE lock blocks the reader;
                # it cannot observe an empty queue, so skip this sample.
                pass
            remaining = deadline - asyncio.get_running_loop().time()
            if remaining <= 0:
                proc.kill()
                await proc.wait()
                pytest.fail(
                    f"rebuild {entry} exceeded the sampler deadline; "
                    f"{len(samples)} samples, min={min(samples)}"
                )
            done, _ = await asyncio.wait({waiter}, timeout=min(SAMPLE_SECONDS, remaining))
            if done:
                break

        _stdout, stderr = await waiter
        samples.append(await sample_slot_count(conn))
    finally:
        await conn.close()

    zero_seen = 0 in samples[1:]
    final = samples[-1] if samples else 0
    assert proc.returncode == 0 and not zero_seen and final > 0, (
        f"rebuild {entry}: rc={proc.returncode}, samples={len(samples)}, "
        f"first={samples[0] if samples else None}, final={final}, "
        f"zero_samples_after_first={sum(1 for v in samples[1:] if v == 0)}\n"
        f"samples head: {samples[:20]}\n"
        f"stderr tail: {stderr.decode(errors='replace')[-1500:]}"
    )


@pytest.mark.asyncio
async def test_failed_placement_keeps_previous_slots(db_engine, seeded):
    """An injected placement error must not clear the previous queue."""
    from tests.r2_support import make_scale_fixture

    # Small, self-contained generation so the trigger is reached on every
    # engine (the bind-parameter ceiling is covered by the first test).
    async with session_factory(db_engine)() as session:
        await session.execute(
            text(
                "TRUNCATE queue_slot, campaign_lead, email_log, lead, campaign_inbox, "
                "campaign, inbox, sequence RESTART IDENTITY CASCADE"
            )
        )
        await session.commit()
        campaign, inbox = await make_scale_fixture(session, 10, prefix="r2fail")
        await seed_slots_for_every_enrollment(session, inbox.id)

    before = await _ensure_queue_populated(db_engine, inbox.id)
    assert before == 10

    async with session_factory(db_engine)() as session:
        # Attach the failure trigger to any slot-shaped table the engine may
        # create later (staging) as well as the ones present now.
        await session.execute(
            text(
                """
                CREATE OR REPLACE FUNCTION r2_attach_fail_trigger()
                RETURNS event_trigger LANGUAGE plpgsql AS $$
                DECLARE r record;
                BEGIN
                    FOR r IN
                        SELECT objid::regclass AS rel
                        FROM pg_event_trigger_ddl_commands()
                        WHERE command_tag = 'CREATE TABLE'
                          AND schema_name = 'public'
                    LOOP
                        IF r.rel::text LIKE '%slot%' THEN
                            EXECUTE format(
                                'CREATE TRIGGER r2_fail BEFORE INSERT ON %s '
                                'FOR EACH ROW EXECUTE FUNCTION r2_inject_placement_failure()',
                                r.rel
                            );
                        END IF;
                    END LOOP;
                END
                $$
                """
            )
        )
        await session.execute(text("DROP EVENT TRIGGER IF EXISTS r2_fail_ddl"))
        await session.execute(
            text(
                "CREATE EVENT TRIGGER r2_fail_ddl ON ddl_command_end "
                "WHEN TAG IN ('CREATE TABLE') EXECUTE FUNCTION r2_attach_fail_trigger()"
            )
        )
        await session.execute(text("DROP SEQUENCE IF EXISTS r2_fail_hits"))
        await session.execute(text("CREATE SEQUENCE r2_fail_hits"))
        await session.execute(text("SELECT setval('r2_fail_hits', 1, false)"))
        await session.execute(
            text(
                """
                CREATE OR REPLACE FUNCTION r2_inject_placement_failure()
                RETURNS trigger LANGUAGE plpgsql AS $$
                BEGIN
                    PERFORM nextval('r2_fail_hits');
                    RAISE EXCEPTION 'r2 injected placement failure';
                END
                $$
                """
            )
        )
        # Any slot-shaped table the engine may use for placement.
        tables = (
            await session.execute(
                text(
                    "SELECT tablename FROM pg_tables "
                    "WHERE schemaname = 'public' AND tablename LIKE '%slot%'"
                )
            )
        ).scalars().all()
        for table in tables:
            await session.execute(text(f'DROP TRIGGER IF EXISTS r2_fail ON "{table}"'))
            await session.execute(
                text(
                    f'CREATE TRIGGER r2_fail BEFORE INSERT ON "{table}" '
                    "FOR EACH ROW EXECUTE FUNCTION r2_inject_placement_failure()"
                )
            )
        await session.commit()

    module_name, func_name, rebuild = await resolve_rebuild()
    raised: Exception | None = None
    try:
        async with session_factory(db_engine)() as session:
            await asyncio.wait_for(
                rebuild(session),
                timeout=async_timeout_seconds(900),
            )
    except Exception as exc:  # noqa: BLE001 - failure is the point of the test
        raised = exc

    async with session_factory(db_engine)() as session:
        hits_row = (
            await session.execute(text("SELECT last_value, is_called FROM r2_fail_hits"))
        ).one()
        hits = int(hits_row[0]) if hits_row[1] else 0
        after = await count_slots(session)

    assert hits > 0, (
        f"placement failure never reached the queue insert; {module_name}.{func_name} "
        "does not place through queue_slot (or a slot-shaped staging table)"
    )
    assert after == before, (
        f"{module_name}.{func_name} lost queue slots on failure: "
        f"{before} -> {after} (raised={type(raised).__name__ if raised else None})"
    )
