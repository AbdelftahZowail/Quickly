"""Scoped, keyset-chunked campaign recalculation.

Covers chunking, paused campaigns, partials-first ordering, variant assignment,
parity with the global routine, and idempotent restart/retry behaviour.
"""
from datetime import datetime, date

import pytest
from sqlalchemy import select, func, delete

from app.models import QueueSlot, CampaignLead, SequenceVariant, CampaignInbox
from app.queue_logic import recalculate_campaign
from app.routers.schedule import recalculate_all_campaigns
from tests.conftest import (
    make_inbox,
    make_campaign,
    make_campaign_inbox,
    make_sequence,
    make_lead,
    make_campaign_lead,
    make_email_log,
)


@pytest.fixture(autouse=True)
def freeze_time(monkeypatch):
    """Freeze app.time so hardcoded 2026-03 start dates stay in the future."""
    import app.time as _app_time

    _frozen = datetime(2026, 3, 1, 0, 0, 0)
    monkeypatch.setattr(_app_time, "now", lambda: _frozen)
    monkeypatch.setattr(_app_time, "utcnow", lambda: _frozen)


async def _slot_rows(session, campaign_id):
    return (
        await session.execute(
            select(QueueSlot)
            .join(CampaignLead, QueueSlot.campaign_lead_id == CampaignLead.id)
            .where(CampaignLead.campaign_id == campaign_id)
            .order_by(QueueSlot.id)
        )
    ).scalars().all()


async def _min_slot_date(session) -> date:
    """Earliest scheduled date across all campaigns (None-safe)."""
    val = await session.scalar(select(func.min(QueueSlot.scheduled_date)))
    return val.date() if val is not None else None


async def _shared_inbox_two_campaigns(session):
    """Two campaigns sharing one inbox with a 1-slot/day ceiling.

    A has priority 0 and one lead; B has priority 1 and two leads.  Under a
    global rebuild A lands on the first business day and B is pushed to the next
    two.  This is the fixture every multi-campaign parity test uses to prove that
    a scoped rebuild frees A's first-day slot but only a global rebuild lets B
    backfill it (no wasted capacity).
    """
    inbox = await make_inbox(session, max_emails_per_day=1, wait_minutes_between=5)
    inbox.max_jitter_seconds = 0
    camp_a = await make_campaign(session, name="A", sending_days=[0, 1, 2, 3, 4])
    camp_a.priority = 0
    camp_b = await make_campaign(session, name="B", sending_days=[0, 1, 2, 3, 4])
    camp_b.priority = 1
    await make_campaign_inbox(session, camp_a.id, inbox.id)
    await make_campaign_inbox(session, camp_b.id, inbox.id)
    await make_sequence(session, camp_a.id, position=0)
    await make_sequence(session, camp_b.id, position=0)

    lead_a = await make_lead(session, email="a@test.com")
    cl_a = await make_campaign_lead(session, camp_a.id, lead_a.id)
    lead_b1 = await make_lead(session, email="b1@test.com")
    cl_b1 = await make_campaign_lead(session, camp_b.id, lead_b1.id)
    lead_b2 = await make_lead(session, email="b2@test.com")
    cl_b2 = await make_campaign_lead(session, camp_b.id, lead_b2.id)
    await session.flush()
    return inbox, camp_a, camp_b, cl_a, cl_b1, cl_b2


@pytest.mark.asyncio
async def test_chunked_recalc_schedules_all_leads(session):
    inbox = await make_inbox(session, max_emails_per_day=100)
    campaign = await make_campaign(session)
    await make_campaign_inbox(session, campaign.id, inbox.id)
    await make_sequence(session, campaign.id, position=0)

    for i in range(5):
        lead = await make_lead(session, email=f"l{i}@test.com")
        await make_campaign_lead(session, campaign.id, lead.id)

    result = await recalculate_campaign(session, campaign.id, batch_size=2)

    assert result["leads_processed"] == 5
    slots = await _slot_rows(session, campaign.id)
    assert len(slots) == 5


@pytest.mark.asyncio
async def test_paused_campaign_clears_slots(session):
    inbox = await make_inbox(session)
    campaign = await make_campaign(session)
    await make_campaign_inbox(session, campaign.id, inbox.id)
    await make_sequence(session, campaign.id, position=0)
    lead = await make_lead(session)
    cl = await make_campaign_lead(session, campaign.id, lead.id)

    # seed one slot, then pause
    from app.queue_logic import reserve_slots_for_new_leads_bulk

    await reserve_slots_for_new_leads_bulk(session, [cl.id], campaign.id, start_date=date(2026, 3, 2))
    assert len(await _slot_rows(session, campaign.id)) == 1

    campaign.paused = True
    await session.flush()

    result = await recalculate_campaign(session, campaign.id)
    assert result["deleted"] >= 1
    assert await _slot_rows(session, campaign.id) == []


@pytest.mark.asyncio
async def test_partials_first_ordering(session):
    """A partially-sent lead's follow-up must reserve before a new lead's first email."""
    inbox = await make_inbox(session, max_emails_per_day=1, wait_minutes_between=5)
    inbox.max_jitter_seconds = 0
    campaign = await make_campaign(session, sending_days=[0, 1, 2, 3, 4])
    await make_campaign_inbox(session, campaign.id, inbox.id)
    await make_sequence(session, campaign.id, position=0)
    await make_sequence(session, campaign.id, position=1, wait_days_after_previous=0)

    partial_lead = await make_lead(session, email="partial@test.com")
    cl_partial = await make_campaign_lead(session, campaign.id, partial_lead.id)
    await make_email_log(
        session, partial_lead.id, campaign.id, sequence_index=0,
        sent_at=datetime(2026, 3, 2, 9, 0),
    )

    new_lead = await make_lead(session, email="new@test.com")
    cl_new = await make_campaign_lead(session, campaign.id, new_lead.id)

    await recalculate_campaign(session, campaign.id)

    partial_slot = await session.scalar(
        select(QueueSlot).where(QueueSlot.campaign_lead_id == cl_partial.id)
    )
    new_slot = await session.scalar(
        select(QueueSlot).where(QueueSlot.campaign_lead_id == cl_new.id)
    )
    assert partial_slot is not None and new_slot is not None
    assert partial_slot.sequence_index == 1
    assert new_slot.sequence_index == 0
    # partial follow-up must land strictly before the new lead's first email
    assert partial_slot.scheduled_date < new_slot.scheduled_date


@pytest.mark.asyncio
async def test_variant_assignment(monkeypatch, session):
    inbox = await make_inbox(session)
    campaign = await make_campaign(session)
    await make_campaign_inbox(session, campaign.id, inbox.id)
    seq = await make_sequence(session, campaign.id, position=0)
    variant = SequenceVariant(sequence_id=seq.id, label="B", body="variant body", enabled=True)
    session.add(variant)
    await session.flush()
    lead = await make_lead(session)
    await make_campaign_lead(session, campaign.id, lead.id)

    # always pick the last option (the enabled variant) so the assertion is deterministic
    import random

    monkeypatch.setattr(random, "choice", lambda seq: seq[-1])

    await recalculate_campaign(session, campaign.id)

    slots = await _slot_rows(session, campaign.id)
    assert len(slots) == 1
    assert slots[0].variant_id == variant.id


@pytest.mark.asyncio
async def test_scoped_matches_global_for_single_campaign(monkeypatch, session):
    """Parity: scoped recalc equals a full global recalc when only one campaign exists."""
    inbox = await make_inbox(session, max_emails_per_day=50)
    inbox.max_jitter_seconds = 0
    campaign = await make_campaign(session, sending_days=[0, 1, 2, 3, 4])
    await make_campaign_inbox(session, campaign.id, inbox.id)
    await make_sequence(session, campaign.id, position=0)
    await make_sequence(session, campaign.id, position=1, wait_days_after_previous=3)

    for i in range(4):
        lead = await make_lead(session, email=f"p{i}@test.com")
        await make_campaign_lead(session, campaign.id, lead.id)
    # one partially-sent lead to exercise the partials-first pass
    sent_lead = await make_lead(session, email="sent@test.com")
    await make_campaign_lead(session, campaign.id, sent_lead.id)
    await make_email_log(
        session, sent_lead.id, campaign.id, sequence_index=0,
        sent_at=datetime(2026, 3, 2, 9, 0),
    )

    import random

    monkeypatch.setattr(random, "choice", lambda seq: seq[0])  # deterministic variants

    def _snapshot(slots):
        return sorted(
            (s.campaign_lead_id, s.sequence_index, s.inbox_id, s.scheduled_date, s.position_in_day)
            for s in slots
        )

    await recalculate_campaign(session, campaign.id)
    scoped = _snapshot(await _slot_rows(session, campaign.id))

    await recalculate_all_campaigns(session)
    global_ = _snapshot(await _slot_rows(session, campaign.id))

    assert scoped == global_


@pytest.mark.asyncio
async def test_recalc_is_idempotent(session):
    inbox = await make_inbox(session, max_emails_per_day=50)
    inbox.max_jitter_seconds = 0
    campaign = await make_campaign(session)
    await make_campaign_inbox(session, campaign.id, inbox.id)
    await make_sequence(session, campaign.id, position=0)
    for i in range(3):
        lead = await make_lead(session, email=f"i{i}@test.com")
        await make_campaign_lead(session, campaign.id, lead.id)

    await recalculate_campaign(session, campaign.id)
    first = sorted(s.scheduled_date for s in await _slot_rows(session, campaign.id))
    assert len(first) == 3

    await recalculate_campaign(session, campaign.id)
    second = sorted(s.scheduled_date for s in await _slot_rows(session, campaign.id))
    assert first == second
    assert len(second) == 3


@pytest.mark.asyncio
async def test_deleted_campaign_is_a_noop(session):
    """A stale scoped job for a deleted campaign must not corrupt data."""
    result = await recalculate_campaign(session, 999999)
    assert result["ok"] is True
    assert result["deleted"] == 0
    assert result["slots"] == 0


@pytest.mark.asyncio
async def test_removed_lead_leaves_no_stale_slots(session):
    inbox = await make_inbox(session)
    campaign = await make_campaign(session)
    await make_campaign_inbox(session, campaign.id, inbox.id)
    await make_sequence(session, campaign.id, position=0)
    lead = await make_lead(session)
    cl = await make_campaign_lead(session, campaign.id, lead.id)

    from app.queue_logic import reserve_slots_for_new_leads_bulk

    await reserve_slots_for_new_leads_bulk(session, [cl.id], campaign.id, start_date=date(2026, 3, 2))
    assert len(await _slot_rows(session, campaign.id)) == 1

    # remove the lead's enrollment (simulating lead deletion)
    await session.delete(cl)
    await session.flush()

    await recalculate_campaign(session, campaign.id)
    assert await _slot_rows(session, campaign.id) == []


# ── Multi-campaign parity: scoped recalc cannot re-pack freed shared capacity ──
#
# A scoped recalc only rewrites the affected campaign's own slots.  When the
# mutation frees shared inbox capacity (pause, inbox removal, lead removal, or a
# sending-day change that vacates a day), the other campaign's already-placed
# slots are left late and the freed capacity sits idle.  Only a global rebuild
# backfills it.  These tests pin that divergence so the routing decision (global
# for cross-campaign capacity/order changes) is justified, not accidental.


@pytest.mark.asyncio
async def test_pause_diverges_scoped_vs_global(session):
    inbox, camp_a, camp_b, cl_a, cl_b1, cl_b2 = await _shared_inbox_two_campaigns(session)
    await recalculate_all_campaigns(session)
    assert await _min_slot_date(session) == date(2026, 3, 2)  # A occupies day 1

    camp_a.paused = True
    await session.flush()

    await recalculate_campaign(session, camp_a.id)  # scoped: clears A, B stays late
    assert await _min_slot_date(session) == date(2026, 3, 3)

    await recalculate_all_campaigns(session)  # global: B backfills day 1
    assert await _min_slot_date(session) == date(2026, 3, 2)


@pytest.mark.asyncio
async def test_inbox_removal_diverges_scoped_vs_global(session):
    inbox, camp_a, camp_b, cl_a, cl_b1, cl_b2 = await _shared_inbox_two_campaigns(session)
    await recalculate_all_campaigns(session)
    assert await _min_slot_date(session) == date(2026, 3, 2)

    await session.execute(delete(CampaignInbox).where(CampaignInbox.campaign_id == camp_a.id))
    await session.flush()

    await recalculate_campaign(session, camp_a.id)  # scoped: A empty, B stays late
    assert await _min_slot_date(session) == date(2026, 3, 3)

    await recalculate_all_campaigns(session)  # global: B backfills day 1
    assert await _min_slot_date(session) == date(2026, 3, 2)


@pytest.mark.asyncio
async def test_lead_removal_diverges_scoped_vs_global(session):
    inbox, camp_a, camp_b, cl_a, cl_b1, cl_b2 = await _shared_inbox_two_campaigns(session)
    await recalculate_all_campaigns(session)
    assert await _min_slot_date(session) == date(2026, 3, 2)

    await session.execute(delete(QueueSlot).where(QueueSlot.campaign_lead_id == cl_a.id))
    await session.delete(cl_a)
    await session.flush()

    await recalculate_campaign(session, camp_a.id)  # scoped: A empty, B stays late
    assert await _min_slot_date(session) == date(2026, 3, 3)

    await recalculate_all_campaigns(session)  # global: B backfills day 1
    assert await _min_slot_date(session) == date(2026, 3, 2)


@pytest.mark.asyncio
async def test_sending_days_change_diverges_scoped_vs_global(session):
    inbox, camp_a, camp_b, cl_a, cl_b1, cl_b2 = await _shared_inbox_two_campaigns(session)
    await recalculate_all_campaigns(session)
    assert await _min_slot_date(session) == date(2026, 3, 2)

    camp_a.sending_days = [1]  # A now only sends Tuesday, vacating Monday
    await session.flush()

    await recalculate_campaign(session, camp_a.id)  # scoped: A moves off Mon, B stays late
    assert await _min_slot_date(session) == date(2026, 3, 3)

    await recalculate_all_campaigns(session)  # global: B backfills Monday
    assert await _min_slot_date(session) == date(2026, 3, 2)


# ── Bounded variant assignment ────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_variant_assignment_is_chunked(monkeypatch, session):
    """assign_variants_to_slots visits slots in bounded keyset batches.

    Seven slots assigned with a chunk size of two prove the loop crosses page
    boundaries without dropping rows.
    """
    inbox = await make_inbox(session, max_emails_per_day=100)
    campaign = await make_campaign(session)
    await make_campaign_inbox(session, campaign.id, inbox.id)
    seq = await make_sequence(session, campaign.id, position=0)
    variant = SequenceVariant(sequence_id=seq.id, label="B", body="variant body", enabled=True)
    session.add(variant)
    await session.flush()

    leads = []
    for i in range(7):
        lead = await make_lead(session, email=f"c{i}@test.com")
        leads.append(await make_campaign_lead(session, campaign.id, lead.id))

    from app.queue_logic import reserve_slots_for_new_leads_bulk, assign_variants_to_slots

    await reserve_slots_for_new_leads_bulk(
        session, [cl.id for cl in leads], campaign.id, start_date=date(2026, 3, 2)
    )
    assert len(await _slot_rows(session, campaign.id)) == 7

    import random

    monkeypatch.setattr(random, "choice", lambda seq: seq[-1])  # always pick the variant

    updates = await assign_variants_to_slots(session, campaign_id=campaign.id, chunk_size=2)

    slots = await _slot_rows(session, campaign.id)
    assert len(slots) == 7
    assert updates == 7
    assert all(s.variant_id == variant.id for s in slots)
