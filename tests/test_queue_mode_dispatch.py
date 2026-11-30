"""Mode dispatch for queue writes outside the durable rebuild jobs."""
from __future__ import annotations

import pytest

from app import queue_ops
from app.queue_mode import MODE_LEGACY, MODE_V2, set_mode


@pytest.mark.asyncio
async def test_reserve_new_leads_uses_classic_in_legacy_mode(session, monkeypatch):
    calls = {"classic": 0, "v2": 0}

    async def classic(db, ids, campaign_id):
        calls["classic"] += 1

    async def v2(db, ids, campaign_id):
        calls["v2"] += 1

    monkeypatch.setattr(
        "app.queue_logic_classic.reserve_slots_for_new_leads_bulk", classic
    )
    monkeypatch.setattr("app.queue_logic.reserve_slots_for_new_leads_bulk", v2)
    await set_mode(session, MODE_LEGACY)

    await queue_ops.reserve_new_leads(session, [1, 2], 7)

    assert calls == {"classic": 1, "v2": 0}


@pytest.mark.asyncio
async def test_reserve_new_leads_uses_v2_engine_in_v2_mode(session, monkeypatch):
    calls = {"classic": 0, "v2": 0}

    async def classic(db, ids, campaign_id):
        calls["classic"] += 1

    async def v2(db, ids, campaign_id):
        calls["v2"] += 1

    monkeypatch.setattr(
        "app.queue_logic_classic.reserve_slots_for_new_leads_bulk", classic
    )
    monkeypatch.setattr("app.queue_logic.reserve_slots_for_new_leads_bulk", v2)
    await set_mode(session, MODE_V2)

    await queue_ops.reserve_new_leads(session, [1], 7)

    assert calls == {"classic": 0, "v2": 1}


@pytest.mark.asyncio
async def test_recalc_leads_follows_mode_and_bounds_v2(session, monkeypatch):
    seen = {}

    async def classic(db, ids):
        seen["classic"] = list(ids)

    async def v2(db, ids, horizon_end=None):
        seen["v2"] = (list(ids), horizon_end)

    async def horizon(db):
        return "2030-01-01"

    monkeypatch.setattr(
        "app.queue_logic_classic.recalculate_queue_after_sequence_change_for_leads",
        classic,
    )
    monkeypatch.setattr(
        "app.queue_logic.recalculate_queue_after_sequence_change_for_leads", v2
    )
    monkeypatch.setattr("app.queue_logic.queue_horizon_end", horizon)

    await set_mode(session, MODE_LEGACY)
    await queue_ops.recalc_leads(session, [3])
    assert seen == {"classic": [3]}

    seen.clear()
    await set_mode(session, MODE_V2)
    await queue_ops.recalc_leads(session, [4])
    assert seen == {"v2": ([4], "2030-01-01")}


@pytest.mark.asyncio
async def test_extend_queue_horizon_is_a_noop_in_legacy(session, monkeypatch):
    from app import queue_logic
    from app.models import QueueSlot
    from sqlalchemy import func, select

    await set_mode(session, MODE_LEGACY)
    before = await session.scalar(select(func.count(QueueSlot.id)))
    result = await queue_logic.extend_queue_horizon(session)
    after = await session.scalar(select(func.count(QueueSlot.id)))

    assert result.get("skipped") == "legacy"
    assert after == before


@pytest.mark.asyncio
async def test_recalculate_campaign_delegates_in_legacy(session, monkeypatch):
    called = {}

    async def classic(db, campaign_id):
        called["classic"] = campaign_id
        return {"ok": True}

    monkeypatch.setattr("app.queue_classic.recalculate_campaign_classic", classic)
    await set_mode(session, MODE_LEGACY)

    from app import queue_logic

    await queue_logic.recalculate_campaign(session, 42)

    assert called == {"classic": 42}
