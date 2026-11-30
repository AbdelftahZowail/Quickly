"""Mode-aware queue writes for call sites that are not a full rebuild.

``legacy`` runs the v2.7.0 placement code (``app.queue_logic_classic``);
``v2`` runs the rolling-horizon engine. Every placement and repair call site
goes through here so the fallback covers new leads and reply rewrites, not only
the durable jobs. Terminal slot deletes (sent, bounced, ineligible) are not
placement and bypass it.
"""
from __future__ import annotations

from sqlalchemy.ext.asyncio import AsyncSession

from app.queue_mode import MODE_LEGACY, get_mode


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
