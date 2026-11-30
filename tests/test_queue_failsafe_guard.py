"""Invariant audit, repair/fallback behaviour and telemetry privacy.

Contract pinned by this file (agreed with the audit workstream):

``queue_audit.run_audit(session)`` returns a dict with ``codes`` and
``violations`` keyed by the exact reason codes below.  Modes come from
``QUICKLY_QUEUE_AUDIT_MODE``: ``shadow`` records only, ``repair`` records and
runs the classic rebuild inline as a scored trial, keeping it only when the
queue gets healthier.  Repeated trial wins (or a failed rebuild) latch
``queue_mode`` to legacy and never flap back on their own.  Telemetry carries the ``queue`` section described in
``app/telemetry.py`` and no lead, campaign, subject or custom-data content.
"""
from __future__ import annotations

import importlib
import json
from datetime import datetime, timedelta

import pytest
import pytest_asyncio
from sqlalchemy import func, select, text

from tests.r2_support import (
    audit_codes,
    make_engine,
    patch_app_database,
    r2_pg_url,
    require_postgres,
    reset_schema,
    resolve_audit,
    session_factory,
)
from tests.conftest import (
    make_campaign,
    make_campaign_inbox,
    make_campaign_lead,
    make_inbox,
    make_lead,
    make_sequence,
)

# Exact reason codes from the audit workstream.
MISSING_NEXT_STEP = "missing_next_step"
HALF_INBOX_UNDERUSE = "half_inbox_underuse"
DUPLICATE_SLOT = "duplicate_slot"
OVER_CAPACITY = "over_capacity"
SLOT_INBOX_PAUSED = "slot_inbox_paused"

QUEUE_PAYLOAD_KEYS = {
    "mode",
    "audit",
    "unresolved_incidents",
    "incidents",
    "mode_switched",
}
AUDIT_PAYLOAD_KEYS = {
    "runs",
    "violations",
    "repairs",
    "last_audit_at",
    "last_result",
    "by_code",
}
INCIDENT_PAYLOAD_KEYS = {"created_at", "severity", "reason_codes", "resolved", "mode"}
INCIDENT_STRUCTURE_KEYS = INCIDENT_PAYLOAD_KEYS | {"before", "after"}
SNAPSHOT_KEYS = {"generated_at", "counts", "campaigns", "inboxes", "slots", "queue", "sample"}


@pytest.fixture(autouse=True)
def _audit_env(monkeypatch):
    monkeypatch.setenv("QUICKLY_QUEUE_AUDIT_MODE", "repair")
    monkeypatch.setenv("QUICKLY_QUEUE_AUDIT_HALF_INBOX_DAYS", "1")
    monkeypatch.setenv("QUICKLY_QUEUE_AUDIT_REPAIR_GRACE_MINUTES", "15")
    monkeypatch.setenv("QUICKLY_QUEUE_AUDIT_FALLBACK_WINS", "2")
    yield


def _reload_audit(monkeypatch, **env):
    for key, value in env.items():
        monkeypatch.setenv(key, str(value))
    from app import queue_audit

    return importlib.reload(queue_audit)


@pytest_asyncio.fixture
async def db_engine(monkeypatch):
    url = r2_pg_url()
    await require_postgres(url)
    engine = make_engine(url, pool_size=5)
    await reset_schema(engine)
    patch_app_database(monkeypatch, engine)
    try:
        yield engine
    finally:
        await engine.dispose()


async def _scene(session):
    """Healthy 2-inbox / 4-lead / 1-step schedule, one slot per lead."""
    a = await make_inbox(
        session, email="alice.r2@example.test", max_emails_per_day=2, wait_minutes_between=0
    )
    b = await make_inbox(
        session, email="bob.r2@example.test", max_emails_per_day=2, wait_minutes_between=0
    )
    for inbox in (a, b):
        inbox.max_jitter_seconds = 0
    campaign = await make_campaign(
        session,
        name="R2 Secret Campaign",
        sending_days=[0, 1, 2, 3, 4, 5, 6],
        sending_hours_start="00:00",
        sending_hours_end="23:59",
    )
    await make_campaign_inbox(session, campaign.id, a.id, position=0)
    await make_campaign_inbox(session, campaign.id, b.id, position=1)
    sequence = await make_sequence(
        session, campaign.id, position=0, subject="R2 Secret Subject"
    )

    from app.models import QueueSlot
    from datetime import datetime, timedelta

    leads, enrollments, slots = [], [], []
    base = (datetime.utcnow() + timedelta(days=1)).replace(
        hour=10, minute=0, second=0, microsecond=0
    )
    assignment = [(a, "Alice Private", "SecretCo"), (a, "Bob Private", "SecretCo"),
                  (b, "Carol Private", "SecretCo"), (b, "Dave Private", "SecretCo")]
    for index, (inbox, name, company) in enumerate(assignment):
        lead = await make_lead(session, email=f"lead{index}.r2@example.test", name=name)
        lead.custom_data = {"company": company}
        cl = await make_campaign_lead(session, campaign.id, lead.id)
        when = base + timedelta(minutes=5 * index)
        slot = QueueSlot(
            campaign_lead_id=cl.id,
            inbox_id=inbox.id,
            sequence_index=0,
            scheduled_date=when,
            position_in_day=index + 1,
        )
        session.add(slot)
        leads.append(lead)
        enrollments.append(cl)
        slots.append(slot)
    await session.commit()
    return {
        "inboxes": (a, b),
        "campaign": campaign,
        "sequence": sequence,
        "leads": leads,
        "enrollments": enrollments,
        "slots": slots,
    }


async def _run_audit(audit_module, engine):
    audit = resolve_audit()
    async with session_factory(engine)() as session:
        result = await audit(session)
        await session.commit()
        return result


async def _run_audit_job(audit_module, engine):
    handler = getattr(audit_module, "handle_audit_job", None)
    assert callable(handler), "queue_audit.handle_audit_job is missing"
    async with session_factory(engine)() as session:
        await handler(session, {})
        await session.commit()


@pytest.mark.asyncio
async def test_missing_next_step_code(db_engine, monkeypatch):
    audit_module = _reload_audit(monkeypatch, QUICKLY_QUEUE_AUDIT_MODE="shadow")
    async with session_factory(db_engine)() as session:
        scene = await _scene(session)
        await session.delete(scene["slots"][2])
        await session.commit()

    result = await _run_audit(audit_module, db_engine)
    assert MISSING_NEXT_STEP in audit_codes(result), result
    assert int(result.get("total", 0)) >= 1


@pytest.mark.asyncio
async def test_half_inbox_underuse_code(db_engine, monkeypatch):
    audit_module = _reload_audit(
        monkeypatch, QUICKLY_QUEUE_AUDIT_MODE="shadow", QUICKLY_QUEUE_AUDIT_HALF_INBOX_DAYS="2"
    )
    async with session_factory(db_engine)() as session:
        scene = await _scene(session)
        await session.delete(scene["slots"][2])
        await session.delete(scene["slots"][3])
        await session.commit()

    result = await _run_audit(audit_module, db_engine)
    assert HALF_INBOX_UNDERUSE in audit_codes(result), result


@pytest.mark.asyncio
async def test_duplicate_slot_code(db_engine, monkeypatch):
    audit_module = _reload_audit(monkeypatch, QUICKLY_QUEUE_AUDIT_MODE="shadow")
    from app.models import QueueSlot

    async with session_factory(db_engine)() as session:
        scene = await _scene(session)
        await session.execute(text("ALTER TABLE queue_slot DROP CONSTRAINT uq_campaign_lead_sequence"))
        session.add(
            QueueSlot(
                campaign_lead_id=scene["enrollments"][0].id,
                inbox_id=scene["inboxes"][0].id,
                sequence_index=0,
                scheduled_date=scene["slots"][0].scheduled_date,
                position_in_day=9,
            )
        )
        await session.commit()

    result = await _run_audit(audit_module, db_engine)
    assert DUPLICATE_SLOT in audit_codes(result), result


@pytest.mark.asyncio
async def test_over_capacity_code(db_engine, monkeypatch):
    audit_module = _reload_audit(monkeypatch, QUICKLY_QUEUE_AUDIT_MODE="shadow")
    async with session_factory(db_engine)() as session:
        scene = await _scene(session)
        # Move one of inbox B's slots onto A: 3 used against a limit of 2.
        scene["slots"][2].inbox_id = scene["inboxes"][0].id
        await session.commit()

    result = await _run_audit(audit_module, db_engine)
    assert OVER_CAPACITY in audit_codes(result), result


@pytest.mark.asyncio
async def test_slot_on_paused_inbox_code(db_engine, monkeypatch):
    audit_module = _reload_audit(monkeypatch, QUICKLY_QUEUE_AUDIT_MODE="shadow")
    async with session_factory(db_engine)() as session:
        scene = await _scene(session)
        scene["inboxes"][1].paused = True
        await session.commit()

    result = await _run_audit(audit_module, db_engine)
    assert SLOT_INBOX_PAUSED in audit_codes(result), result


async def _repair_jobs(session):
    from app.models import BackgroundJob

    return (
        await session.execute(
            select(BackgroundJob).where(BackgroundJob.kind == "recalculate_global")
        )
    ).scalars().all()


@pytest.mark.asyncio
async def test_shadow_records_without_repair(db_engine, monkeypatch):
    audit_module = _reload_audit(monkeypatch, QUICKLY_QUEUE_AUDIT_MODE="shadow")
    from app.models import QueueIncident
    from app.queue_mode import MODE_V2, get_mode

    async with session_factory(db_engine)() as session:
        scene = await _scene(session)
        await session.delete(scene["slots"][2])
        await session.commit()

    await _run_audit_job(audit_module, db_engine)

    async with session_factory(db_engine)() as session:
        incidents = int(
            await session.scalar(select(func.count(QueueIncident.id)))
            or 0
        )
        assert incidents >= 1, "shadow mode must record the incident"
        assert await _repair_jobs(session) == []
        assert await get_mode(session) == MODE_V2


@pytest.mark.asyncio
async def test_repair_runs_one_inline_trial_and_no_queued_rebuild(db_engine, monkeypatch):
    """Repair is a scored trial in one transaction, not a queued rebuild."""
    audit_module = _reload_audit(
        monkeypatch,
        QUICKLY_QUEUE_AUDIT_MODE="repair",
        QUICKLY_QUEUE_AUDIT_REPAIR_GRACE_MINUTES="0",
        QUICKLY_QUEUE_AUDIT_EMERGENCY_COOLDOWN_MINUTES="0",
    )
    async with session_factory(db_engine)() as session:
        scene = await _scene(session)
        missing = scene["slots"][2]
        campaign_lead_id = missing.campaign_lead_id
        sequence_index = missing.sequence_index
        await session.delete(missing)
        await session.commit()

    await _run_audit_job(audit_module, db_engine)
    await _run_audit_job(audit_module, db_engine)

    async with session_factory(db_engine)() as session:
        assert await _repair_jobs(session) == [], "the trial must not queue a rebuild"
        restored = await session.scalar(
            text(
                "SELECT count(*) FROM queue_slot "
                "WHERE campaign_lead_id = :cl AND sequence_index = :seq"
            ),
            {"cl": campaign_lead_id, "seq": sequence_index},
        )
        assert restored == 1, "the winning trial must restore the missing slot"


@pytest.mark.asyncio
async def test_fallback_latches_legacy_and_does_not_flap(db_engine, monkeypatch):
    audit_module = _reload_audit(
        monkeypatch,
        QUICKLY_QUEUE_AUDIT_MODE="repair",
        QUICKLY_QUEUE_AUDIT_REPAIR_GRACE_MINUTES="0",
        QUICKLY_QUEUE_AUDIT_EMERGENCY_COOLDOWN_MINUTES="0",
        QUICKLY_QUEUE_AUDIT_FALLBACK_WINS="1",
    )
    from app.queue_mode import MODE_LEGACY, get_mode

    async with session_factory(db_engine)() as session:
        scene = await _scene(session)
        inbox_b = scene["inboxes"][1].id

    # A slot on a paused inbox: the full-horizon trial removes it and wins.
    async with session_factory(db_engine)() as session:
        await session.execute(
            text("UPDATE inbox SET paused = true WHERE id = :i"), {"i": inbox_b}
        )
        await session.commit()

    await _run_audit_job(audit_module, db_engine)
    async with session_factory(db_engine)() as session:
        assert await get_mode(session) == MODE_LEGACY

    for _ in range(3):
        await _run_audit_job(audit_module, db_engine)
        async with session_factory(db_engine)() as session:
            assert await get_mode(session) == MODE_LEGACY


def _walk(value, path="queue"):
    if isinstance(value, dict):
        for key, child in value.items():
            yield from _walk(child, f"{path}.{key}")
    elif isinstance(value, list):
        for index, child in enumerate(value):
            yield from _walk(child, f"{path}[{index}]")
    else:
        yield path, value


@pytest.mark.asyncio
async def test_telemetry_queue_section_allowlist_and_privacy(db_engine, monkeypatch):
    audit_module = _reload_audit(monkeypatch, QUICKLY_QUEUE_AUDIT_MODE="shadow")
    from app import telemetry

    async with session_factory(db_engine)() as session:
        scene = await _scene(session)
        scene["slots"][2].inbox_id = scene["inboxes"][0].id
        scene["inboxes"][1].paused = True
        await session.commit()

    await _run_audit_job(audit_module, db_engine)

    async with session_factory(db_engine)() as session:
        payload = await telemetry.build_payload(session)

    assert "queue" in telemetry.PAYLOAD_KEYS
    assert set(payload) == set(telemetry.PAYLOAD_KEYS), set(payload) ^ set(telemetry.PAYLOAD_KEYS)
    assert "queue" in payload

    queue = payload["queue"]
    assert set(queue) == QUEUE_PAYLOAD_KEYS, queue.keys()
    assert set(queue["audit"]) == AUDIT_PAYLOAD_KEYS, queue["audit"].keys()
    assert queue["mode"] in ("v2", "legacy")
    assert isinstance(queue["unresolved_incidents"], int)
    assert len(queue["incidents"]) <= 5
    structural = 0
    for incident in queue["incidents"]:
        assert set(incident) <= INCIDENT_STRUCTURE_KEYS, incident.keys()
        assert isinstance(incident["reason_codes"], list)
        for code in incident["reason_codes"]:
            assert isinstance(code, str) and " " not in code
        if "before" in incident:
            structural += 1
            assert "after" in incident
            for snapshot in (incident["before"], incident["after"]):
                if snapshot is None:
                    continue
                assert set(snapshot) == SNAPSHOT_KEYS, snapshot.keys()
                assert len(snapshot["campaigns"]) <= 8
                assert len(snapshot["inboxes"]) <= 8
                assert len(snapshot["sample"]) <= 5
    assert structural >= 1, "the audit incident must carry its bounded structure sample"

    assert "queue_mode" in payload["heartbeat"]
    assert "queue_incidents" in payload["heartbeat"]

    serialized = json.dumps(queue, sort_keys=True, default=str)
    for secret in (
        "lead0.r2@example.test",
        "Alice Private",
        "R2 Secret Campaign",
        "R2 Secret Subject",
        "SecretCo",
    ):
        assert secret not in serialized, f"telemetry leaked {secret!r}"
    assert "@" not in serialized

    for path, value in _walk(queue):
        key = path.rsplit(".", 1)[-1]
        if key.endswith("_id") and value is not None:
            assert isinstance(value, str) and len(value) >= 16, (
                f"{path} must be a hashed identifier, got {value!r}"
            )
