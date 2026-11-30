"""Focused queue-contract tests (docs/QUEUE_RULES.md).

These pin the non-negotiable scheduling rules directly and, where the rule is
the smoke validator's job, use ``EmailScheduleValidator`` as the authority:
sending-day / sending-window placement, step order and business-day waits,
"never send early", and "no wasted capacity".
"""
from datetime import time

import pytest
from sqlalchemy import select

from app import time as time_provider
from app.models import QueueSlot, CampaignLead
from app.queue_logic import recalculate_campaign
from smoke_test.validate_scheduled_emails import (
    EmailScheduleValidator,
    count_business_days_between,
)
from tests.conftest import (
    make_inbox,
    make_campaign,
    make_campaign_inbox,
    make_sequence,
    make_lead,
    make_campaign_lead,
)


async def _slots(session, campaign_id):
    return (
        await session.execute(
            select(QueueSlot)
            .join(CampaignLead, QueueSlot.campaign_lead_id == CampaignLead.id)
            .where(CampaignLead.campaign_id == campaign_id)
            .order_by(QueueSlot.scheduled_date, QueueSlot.sequence_index)
        )
    ).scalars().all()


@pytest.mark.asyncio
async def test_weekday_window_and_no_early(session):
    """Rule 1 (correct day), rule 2 (correct window), and never send early."""
    inbox = await make_inbox(session, max_emails_per_day=200, wait_minutes_between=5)
    inbox.max_jitter_seconds = 0
    campaign = await make_campaign(
        session,
        sending_days=[0, 1, 2, 3, 4],
        sending_hours_start="09:00",
        sending_hours_end="17:00",
    )
    await make_campaign_inbox(session, campaign.id, inbox.id)
    await make_sequence(session, campaign.id, position=0)
    await make_sequence(session, campaign.id, position=1, wait_days_after_previous=2)

    for i in range(3):
        lead = await make_lead(session, email=f"c{i}@test.com")
        await make_campaign_lead(session, campaign.id, lead.id)

    await recalculate_campaign(session, campaign.id)
    slots = await _slots(session, campaign.id)

    sending_days = set(campaign.sending_days)
    start_t = time(9, 0)
    end_t = time(17, 0)
    now = time_provider.now()
    for s in slots:
        assert s.scheduled_date.weekday() in sending_days  # rule 1
        assert start_t <= s.scheduled_date.time() <= end_t  # rule 2
        assert s.scheduled_date >= now  # never early


@pytest.mark.asyncio
async def test_step_order_and_business_day_wait(session):
    """Rule 3: steps go out in order and each follow-up respects its business-day wait."""
    inbox = await make_inbox(session, max_emails_per_day=200, wait_minutes_between=5)
    inbox.max_jitter_seconds = 0
    campaign = await make_campaign(session, sending_days=[0, 1, 2, 3, 4])
    await make_campaign_inbox(session, campaign.id, inbox.id)
    await make_sequence(session, campaign.id, position=0)
    await make_sequence(session, campaign.id, position=1, wait_days_after_previous=2)
    await make_sequence(session, campaign.id, position=2, wait_days_after_previous=1)
    lead = await make_lead(session, email="order@test.com")
    await make_campaign_lead(session, campaign.id, lead.id)

    await recalculate_campaign(session, campaign.id)
    slots = await _slots(session, campaign.id)

    assert [s.sequence_index for s in slots] == [0, 1, 2]
    sending_days = campaign.sending_days
    assert (
        count_business_days_between(
            slots[0].scheduled_date.date(), slots[1].scheduled_date.date(), sending_days
        )
        >= 2
    )
    assert (
        count_business_days_between(
            slots[1].scheduled_date.date(), slots[2].scheduled_date.date(), sending_days
        )
        >= 1
    )


@pytest.mark.asyncio
async def test_validator_no_errors_for_packed_schedule(session):
    """Rules 3-6 and 9 via the authority: a multi-lead, multi-step schedule
    packs to capacity with no wasted slots, rate violations, or inbox drift."""
    inbox = await make_inbox(session, max_emails_per_day=2, wait_minutes_between=5)
    inbox.max_jitter_seconds = 0
    campaign = await make_campaign(session, sending_days=[0, 1, 2, 3, 4])
    await make_campaign_inbox(session, campaign.id, inbox.id)
    await make_sequence(session, campaign.id, position=0)
    await make_sequence(session, campaign.id, position=1, wait_days_after_previous=1)

    for i in range(4):
        lead = await make_lead(session, email=f"p{i}@test.com")
        await make_campaign_lead(session, campaign.id, lead.id)

    await recalculate_campaign(session, campaign.id)
    slots = await _slots(session, campaign.id)
    assert len(slots) == 8  # 4 leads x 2 steps, all scheduled

    validator = EmailScheduleValidator(session)
    result = await validator.validate_all()
    errors = [i.details for i in result.issues if i.severity == "ERROR"]
    assert not result.has_errors(), errors
