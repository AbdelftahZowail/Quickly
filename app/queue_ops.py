"""Mode-aware queue writes for call sites that are not a full rebuild.

``legacy`` runs the v2.7.0 placement code (``app.queue_logic_classic``);
``v2`` runs the rolling-horizon engine. Every placement and repair call site
goes through here so the fallback covers new leads and reply rewrites, not only
the durable jobs. Terminal slot deletes (sent, bounced, ineligible) are not
placement and bypass it.
"""
from __future__ import annotations

import logging

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.app_settings import QUEUE_REBUILT_283_KEY, get_setting, put_setting
from app.models import QueueSlot
from app.queue_mode import MODE_LEGACY, get_mode

log = logging.getLogger(__name__)


async def reserve_new_leads(
    db: AsyncSession, campaign_lead_ids: list[int], campaign_id: int
) -> None:
    if await get_mode(db) == MODE_LEGACY:
        from app.queue_logic_classic import reserve_slots_for_new_leads_bulk

        await reserve_slots_for_new_leads_bulk(db, campaign_lead_ids, campaign_id)
        return

    from app.queue_logic import reserve_slots_for_new_leads_bulk

    await reserve_slots_for_new_leads_bulk(db, campaign_lead_ids, campaign_id)


async def recalc_leads(db: AsyncSession, campaign_lead_ids: list[int]) -> None:
    if not campaign_lead_ids:
        return
    if await get_mode(db) == MODE_LEGACY:
        from app.queue_logic_classic import (
            recalculate_queue_after_sequence_change_for_leads,
        )

        await recalculate_queue_after_sequence_change_for_leads(db, campaign_lead_ids)
        return

    from app.queue_logic import (
        queue_horizon_end,
        recalculate_queue_after_sequence_change_for_leads,
    )

    await recalculate_queue_after_sequence_change_for_leads(
        db, campaign_lead_ids, horizon_end=await queue_horizon_end(db)
    )


async def rebuild_v2_queue_once(db: AsyncSession) -> bool:
    """Queue one global rebuild for installs that ran the v2.8.0-2.8.2 queue.

    Those versions could exceed an inbox's daily limit past the horizon, and
    top up unwritten personalized steps or the wrong inbox provider inside it.
    """
    if await get_setting(db, QUEUE_REBUILT_283_KEY):
        return False
    if await get_mode(db) == MODE_LEGACY:
        return False

    from app.durable_jobs import enqueue_job

    found = await db.scalar(select(QueueSlot.id).limit(1)) is not None
    if found:
        await enqueue_job(db, "recalculate_global", dedupe_key="recalculate_global")
        # The enqueue holds a cross-worker lock; another worker may have won it.
        if await get_setting(db, QUEUE_REBUILT_283_KEY):
            await db.rollback()
            return False
        log.info("queue: one-time rebuild after upgrade queued")
    await put_setting(db, QUEUE_REBUILT_283_KEY, "1")
    await db.commit()
    return found
