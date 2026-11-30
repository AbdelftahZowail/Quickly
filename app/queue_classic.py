"""Classic (v2.7.0) global queue rebuild: chunked IN-lists, atomic clear.

Placement lives in :mod:`app.queue_logic_classic`, the shipped v2.7.0 module.
Orchestration is the v2.7.0 ``app/routers/schedule.py`` rebuild path.
"""
import logging
import os
from datetime import datetime, timezone
from pathlib import Path

from sqlalchemy import select, func, delete
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased, selectinload

from app.app_settings import (    get_scheduling_strategy,
    put_setting,
    GLOBAL_RECALC_FINISHED_AT_KEY,
)
from app.campaign_lead_status import campaign_lead_schedule_eligibility_clause
from app.models import (
    Campaign, CampaignLead, QueueSlot, Sequence, Lead, EmailLog,
)
from app.queue_logic_classic import (
    _in_chunks,
    recalculate_queue_after_sequence_change_for_leads,
    recalculate_queue_round_robin,
)

log = logging.getLogger("quickly.queue_classic")

_TRUTHY_ENV_VALUES = {"1", "true", "yes", "on"}


def _schedule_debug_dump_enabled() -> bool:
    """Return True when the PII schedule dump (``logs/partial.txt``) is enabled.

    The dump lists lead email addresses.  It is therefore off by default and
    must be enabled explicitly with ``QUICKLY_DEBUG_SCHEDULE=1``.  A
    ``QUICKLY_TEST_LOGS_DIR`` override also enables it: the autouse conftest
    fixture sets that variable for every test (it is never set in production),
    and the queue-logic tests assert on the dump contents.
    """
    if os.environ.get("QUICKLY_DEBUG_SCHEDULE", "").strip().lower() in _TRUTHY_ENV_VALUES:
        return True
    return bool(os.environ.get("QUICKLY_TEST_LOGS_DIR"))




async def _record_global_recalc_finished(db: AsyncSession) -> None:
    """Persist a fresh timestamp so clients can detect async recalc completion."""
    await put_setting(
        db,
        GLOBAL_RECALC_FINISHED_AT_KEY,
        datetime.now(timezone.utc).isoformat(),
    )
    await db.flush()




async def _assign_variants_to_slots(
    db: AsyncSession, campaign_id: int | None = None
) -> None:
    """Pre-assign A/B variants to queue slots that have sequences with
    enabled variants.  Runs after every recalculation.

    For each slot whose sequence has enabled A/B variants, randomly pick one
    variant and store its id on the slot.  Slots for sequences without
    variants or with only disabled variants are left with ``variant_id = NULL``
    (meaning default content will be used at send time).  ``campaign_id``
    limits the pass to one campaign so a scoped recalculation cannot re-draw
    variants for slots it did not rebuild.
    """
    import random

    # Fetch all queue slots joined with campaign_lead → campaign → sequence
    # to get the sequence for each slot.
    SeqAlias = aliased(Sequence)
    stmt = (
        select(QueueSlot, SeqAlias)
        .join(CampaignLead, QueueSlot.campaign_lead_id == CampaignLead.id)
        .join(Campaign, CampaignLead.campaign_id == Campaign.id)
        .join(
            SeqAlias,
            (SeqAlias.campaign_id == Campaign.id)
            & (SeqAlias.position == QueueSlot.sequence_index),
        )
        .options(selectinload(SeqAlias.variants))
    )
    if campaign_id is not None:
        stmt = stmt.where(CampaignLead.campaign_id == campaign_id)
    rows = await db.execute(stmt)

    updates = 0
    for slot, seq in rows.all():
        enabled_variants = [
            v for v in getattr(seq, 'variants', []) if v.enabled
        ]
        if not enabled_variants:
            # No variants to assign — leave variant_id as NULL
            if slot.variant_id is not None:
                slot.variant_id = None
                updates += 1
            continue
        # options: None = default content, or any enabled variant
        chosen = random.choice([None] + enabled_variants)
        if chosen is None:
            # Default content chosen — set variant_id to None
            if slot.variant_id is not None:
                slot.variant_id = None
                updates += 1
            continue
        if slot.variant_id != chosen.id:
            slot.variant_id = chosen.id
            updates += 1

    if updates:
        await db.flush()
        log.info("_assign_variants_to_slots: updated %d slot(s)", updates)
    else:
        log.info("_assign_variants_to_slots: no changes needed")





async def clear_queue(db: AsyncSession) -> dict:
    """Delete all pending (future) queue slots across all campaigns.

    The delete stays in the rebuild transaction: nothing is committed here, so
    a failed rebuild can roll back to the previous queue.
    """
    log.info("clear_queue: deleting all queue slots")
    result = await db.execute(delete(QueueSlot))
    deleted = result.rowcount
    log.info("clear_queue: deleted %d queue slots", deleted)
    return {"ok": True, "deleted": deleted}




async def order_campaign_leads_prioritizing_partials(
    session: AsyncSession,
    campaign_leads: list[CampaignLead],
) -> list[int]:
    """Reorder `campaign_leads` so that partially-sent leads appear first across
    campaigns while keeping leads from the same campaign grouped together.

    Ordering produced: c1_partial, c2_partial, ..., c1_new, c2_new, ...

    Side effect (opt-in, ``QUICKLY_DEBUG_SCHEDULE=1``): writes a PII debug dump
    under `logs/partial.txt` listing lead emails and campaign ids in the
    produced order.  Disabled by default.
    Returns the ordered list of `CampaignLead.id`.
    """
    if not campaign_leads:
        return []

    # Preserve first-seen campaign ordering
    campaign_order: list[int] = []
    for cl in campaign_leads:
        if cl.campaign_id not in campaign_order:
            campaign_order.append(cl.campaign_id)

    # Group leads by campaign while keeping original order
    campaign_to_leads: dict[int, list[CampaignLead]] = {cid: [] for cid in campaign_order}
    for cl in campaign_leads:
        campaign_to_leads[cl.campaign_id].append(cl)

    # Build mapping lead_id -> lead_email for the provided campaign_leads
    lead_ids = [cl.lead_id for cl in campaign_leads]
    lead_id_to_email: dict[int, str] = {}
    for chunk in _in_chunks(lead_ids):
        lead_rows = await session.execute(select(Lead.id, Lead.email).where(Lead.id.in_(chunk)))
        lead_id_to_email.update({r.id: r.email for r in lead_rows.all()})

    # Determine which (campaign_id, lead_email) pairs have prior sent emails.
    # Match by campaign_id **and** lead email (not lead id) as requested.
    campaign_ids = list(campaign_to_leads.keys())
    email_log_rows = []
    partial_pairs = set()
    if campaign_ids and lead_id_to_email:
        for chunk in _in_chunks(lead_id_to_email.values()):
            q = await session.execute(
                select(
                    EmailLog.id,
                    EmailLog.lead_id,
                    Lead.email.label("lead_email"),
                    EmailLog.campaign_id,
                    EmailLog.sequence_index,
                    EmailLog.sent_at,
                )
                .join(Lead, EmailLog.lead_id == Lead.id)
                .where(
                    EmailLog.campaign_id.in_(campaign_ids),
                    Lead.email.in_(chunk),
                )
                .order_by(EmailLog.sent_at.desc())
            )
            email_log_rows.extend(q.all())
        email_log_rows.sort(key=lambda r: r.sent_at or datetime.min, reverse=True)
        partial_pairs = {(r.campaign_id, r.lead_email) for r in email_log_rows if r.lead_email}

    # Partition campaign_leads into partials (same campaign + matching lead email)
    campaign_to_partials: dict[int, list[CampaignLead]] = {cid: [] for cid in campaign_order}
    campaign_to_new: dict[int, list[CampaignLead]] = {cid: [] for cid in campaign_order}

    for cl in campaign_leads:
        email = lead_id_to_email.get(cl.lead_id, "")
        if (cl.campaign_id, email) in partial_pairs:
            campaign_to_partials[cl.campaign_id].append(cl)
        else:
            campaign_to_new[cl.campaign_id].append(cl)

    # Build ordered list: all campaigns' partials first (preserving campaign order),
    # then all campaigns' new leads
    ordered: list[CampaignLead] = []
    for cid in campaign_order:
        ordered.extend(campaign_to_partials.get(cid, []))
    for cid in campaign_order:
        ordered.extend(campaign_to_new.get(cid, []))

    # Write email logs + before/after ordering to `logs/partial.txt`.
    # This dump contains lead email addresses (PII), so it is opt-in:
    # ``QUICKLY_DEBUG_SCHEDULE=1`` enables it.  Off by default — nothing is
    # written unless explicitly requested.
    #
    # The test suite relies on the dump; ``tests/conftest.py`` points
    # ``QUICKLY_TEST_LOGS_DIR`` at a temp dir for every test, which also
    # enables it (that variable is never set in production).
    if not _schedule_debug_dump_enabled():
        return [cl.id for cl in ordered]

    # New file format (overwrite on each run):
    #   # EMAIL_LOGS
    #   # lead_id\tlead_email\tcampaign_id\tsequence_index\tsent_at
    #   <lead_id>\t<lead_email>\t<campaign_id>\t<sequence_index>\t<sent_at_iso>
    #   \n
    #   # BEFORE
    #   <lead_email>\t<campaign_id>
    #   # AFTER
    #   <lead_email>\t<campaign_id>
    _logs_override = os.environ.get("QUICKLY_TEST_LOGS_DIR")
    if _logs_override:
        logs_dir = Path(_logs_override)
    else:
        project_root = Path(__file__).resolve().parents[2]
        logs_dir = project_root / "logs"
    logs_dir.mkdir(parents=True, exist_ok=True)
    out_path = logs_dir / "partial.txt"
    with out_path.open("w", encoding="utf-8") as fh:
        fh.write("# EMAIL_LOGS\n")
        fh.write("# lead_id\tlead_email\tcampaign_id\tsequence_index\tsent_at\n")
        for r in email_log_rows:
            sent_str = r.sent_at.isoformat() if r.sent_at else ""
            fh.write(f"{r.lead_id}\t{r.lead_email}\t{r.campaign_id}\t{r.sequence_index}\t{sent_str}\n")
        fh.write("\n# BEFORE\n")
        for cl in campaign_leads:
            fh.write(f"{lead_id_to_email.get(cl.lead_id, '')}\t{cl.campaign_id}\n")
        fh.write("# AFTER\n")
        for cl in ordered:
            fh.write(f"{lead_id_to_email.get(cl.lead_id, '')}\t{cl.campaign_id}\n")

    return [cl.id for cl in ordered]



async def recalculate_all_campaigns(db: AsyncSession) -> dict:
    """Recalculate queue slots for all campaigns while preserving inbox assignments.

    Callers: :func:`rebuild_classic` (global rebuild and audit trial).

    Dispatches to the correct scheduling strategy:
    - **priority** (default): campaigns are processed in ascending ``priority`` order;
      leads within each campaign are ordered with partially-sent leads first.
    - **round_robin**: inbox capacity is divided evenly across all active campaigns;
      leads are interleaved in batch-size chunks to keep the slot-count cache alive
      across campaign boundaries.
    """
    strategy = await get_scheduling_strategy(db)
    log.info("recalculate_all_campaigns: starting global recalculation (strategy=%s)", strategy)

    await clear_queue(db)

    # Count existing slots *after* the clear (should be 0, logged for diagnostics)
    slot_count_before = await db.execute(select(func.count(QueueSlot.id)))
    initial_slots = slot_count_before.scalar() or 0
    log.info("recalculate_all_campaigns: %d slots remain after clear", initial_slots)

    # Fetch all campaigns — order by priority (ascending) for consistent behaviour
    result = await db.execute(select(Campaign).order_by(Campaign.priority, Campaign.id))
    campaigns = result.scalars().all()

    if not campaigns:
        log.warning("recalculate_all_campaigns: no campaigns found")
        await _record_global_recalc_finished(db)
        return {"ok": True, "campaigns_processed": 0, "total_slots": 0, "initial_slots": initial_slots,
                "strategy": strategy}

    campaign_ids = [c.id for c in campaigns]
    # only include leads that are still active; inactive leads will be
    # cleared when we wiped the queue at the top of this routine.
    # Also exclude leads belonging to paused campaigns — the priority strategy
    # handles this inside _recalculate_queue_for_campaign_leads, but the
    # round-robin path (recalculate_queue_round_robin) has no per-campaign
    # paused check and would otherwise re-create slots for paused campaigns.
    active_campaign_ids = [c.id for c in campaigns if not getattr(c, "paused", False)]
    _sched_eligible = campaign_lead_schedule_eligibility_clause()
    cl_result = await db.execute(
        select(CampaignLead)
        .join(Lead, CampaignLead.lead_id == Lead.id)
        .join(Campaign, Campaign.id == CampaignLead.campaign_id)
        .where(
            CampaignLead.campaign_id.in_(active_campaign_ids),
            _sched_eligible,
        )
        .order_by(CampaignLead.campaign_id, CampaignLead.id)
    )
    _cls_unsorted = cl_result.scalars().all()
    # Sort by Campaign.priority order (campaign_ids is already priority-sorted).
    # The DB query orders by raw campaign_id (integer), which ignores user-defined priority.
    _priority_index = {cid: idx for idx, cid in enumerate(campaign_ids)}
    campaign_leads = sorted(
        _cls_unsorted,
        key=lambda cl: (_priority_index.get(cl.campaign_id, len(campaign_ids)), cl.id),
    )

    if not campaign_leads:
        log.warning("recalculate_all_campaigns: no CampaignLead rows found for campaigns %s", campaign_ids)
        campaigns_processed = len(campaigns)
        slot_count = await db.execute(select(func.count(QueueSlot.id)))
        total_slots = slot_count.scalar() or 0
        await _record_global_recalc_finished(db)
        return {"ok": True, "campaigns_processed": campaigns_processed, "initial_slots": initial_slots,
                "total_slots": total_slots, "strategy": strategy}

    if strategy == "round_robin":
        # ── Round-robin: reorder leads as interleaved batches, share one cache ──
        # First put partially-sent leads for each campaign ahead of new ones so
        # follow-ups are still prioritised within each batch.
        ordered_cl_ids = await order_campaign_leads_prioritizing_partials(db, campaign_leads)
        if ordered_cl_ids:
            log.info(
                "recalculate_all_campaigns[round_robin]: %d campaign_leads across %d campaigns",
                len(ordered_cl_ids), len(campaigns),
            )
            await recalculate_queue_round_robin(db, ordered_cl_ids)
        else:
            log.warning("recalculate_all_campaigns[round_robin]: no leads to process")
    else:
        # ── Priority (default): process campaigns in priority order ──
        ordered_cl_ids = await order_campaign_leads_prioritizing_partials(db, campaign_leads)
        if ordered_cl_ids:
            log.info(
                "recalculate_all_campaigns[priority]: %d campaign_leads across %d campaigns (partials first)",
                len(ordered_cl_ids), len(campaigns),
            )
            await recalculate_queue_after_sequence_change_for_leads(db, ordered_cl_ids)
        else:
            log.warning("recalculate_all_campaigns[priority]: no leads to process")

    campaigns_processed = len(campaigns)

    # Pre-assign A/B variants to all newly created slots
    await _assign_variants_to_slots(db)

    slot_count = await db.execute(select(func.count(QueueSlot.id)))
    total_slots = slot_count.scalar() or 0

    log.info(
        "recalculate_all_campaigns: completed — strategy=%s, processed %d campaigns, %d -> %d slots",
        strategy, campaigns_processed, initial_slots, total_slots,
    )
    await _record_global_recalc_finished(db)
    return {
        "ok": True,
        "strategy": strategy,
        "campaigns_processed": campaigns_processed,
        "initial_slots": initial_slots,
        "total_slots": total_slots,
    }


async def rebuild_classic(db: AsyncSession, *, commit: bool = True) -> dict:
    """Global rebuild using the v2.7.0 placement engine.

    The clear and the rebuild share one transaction.  ``commit=False`` leaves
    the result in the caller's open transaction (scored trial); a failure
    always rolls back so the previous queue survives.
    """
    try:
        result = await recalculate_all_campaigns(db)
        if commit:
            await db.commit()
        return result
    except Exception:
        await db.rollback()
        raise


async def _delete_campaign_queue_slots(db: AsyncSession, campaign_id: int) -> int:
    ids = list(
        (
            await db.execute(
                select(CampaignLead.id).where(CampaignLead.campaign_id == campaign_id)
            )
        ).scalars().all()
    )
    deleted = 0
    for chunk in _in_chunks(ids):
        result = await db.execute(
            delete(QueueSlot).where(QueueSlot.campaign_lead_id.in_(chunk))
        )
        deleted += result.rowcount
    await db.flush()
    return deleted


async def recalculate_campaign_classic(
    db: AsyncSession, campaign_id: int, *, commit: bool = True
) -> dict:
    """Rebuild one campaign's slots with the v2.7.0 placement engine.

    Clears the campaign's slots inside the transaction, then re-reserves its
    schedulable enrollments.  A paused or missing campaign just ends cleared.
    """
    try:
        campaign = (
            await db.execute(select(Campaign).where(Campaign.id == campaign_id))
        ).scalar_one_or_none()
        deleted = await _delete_campaign_queue_slots(db, campaign_id)

        leads_processed = 0
        if campaign is not None and not getattr(campaign, "paused", False):
            rows = await db.execute(
                select(CampaignLead)
                .join(Lead, CampaignLead.lead_id == Lead.id)
                .join(Campaign, Campaign.id == CampaignLead.campaign_id)
                .where(
                    CampaignLead.campaign_id == campaign_id,
                    campaign_lead_schedule_eligibility_clause(),
                )
                .order_by(CampaignLead.campaign_id, CampaignLead.id)
            )
            campaign_leads = list(rows.scalars().all())
            leads_processed = len(campaign_leads)
            ordered_cl_ids = await order_campaign_leads_prioritizing_partials(
                db, campaign_leads
            )
            if ordered_cl_ids:
                await recalculate_queue_after_sequence_change_for_leads(db, ordered_cl_ids)
            await _assign_variants_to_slots(db, campaign_id)

        slots = (
            await db.execute(
                select(func.count(QueueSlot.id))
                .join(CampaignLead, QueueSlot.campaign_lead_id == CampaignLead.id)
                .where(CampaignLead.campaign_id == campaign_id)
            )
        ).scalar() or 0
        result = {
            "ok": True,
            "campaign_id": campaign_id,
            "slots": slots,
            "deleted": deleted,
            "leads_processed": leads_processed,
        }
        if commit:
            await db.commit()
        return result
    except Exception:
        await db.rollback()
        raise


