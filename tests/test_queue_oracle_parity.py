"""Differential tests: the queue engine vs tests/queue_oracle.py.

Random, seeded fixtures exercise capacity, ramp-up, waits, timezones, paused
campaigns and inboxes, and partially-sent enrollments.  The contract-visible
set (campaign_lead_id, sequence_index, inbox_id, date) is compared against the
oracle; invariants are also asserted without trusting either scheduler.
"""
import random
from collections import Counter, defaultdict
from datetime import datetime, time, timedelta
from zoneinfo import ZoneInfo

import pytest
from sqlalchemy import func, select

from app import time as time_provider
from app.models import (
    CampaignLead,
    EmailLog,
    Inbox,
    QueueSlot,
    Sequence,
)
from app.queue_logic import queue_horizon_days, recalculate_campaign
from tests.conftest import (
    make_campaign,
    make_campaign_inbox,
    make_campaign_lead,
    make_email_log,
    make_inbox,
    make_lead,
    make_sequence,
)
from tests.queue_oracle import (
    business_days_after,
    campaign_now,
    campaign_today,
    effective_daily_limit,
    expected_slots,
)

SEEDS = range(12)

# Frozen clock: seeded fixtures must produce the same schedule on any calendar
# day, including campaigns that schedule in another timezone.
FROZEN_UTC = datetime(2026, 3, 2, 0, 0)

# Seeds where the engine's new-enrollment lookahead moves a lead's whole chain
# to a later day even though the first step's ideal day still had room.
# QUEUE_RULES rule 6 says not to; the oracle places the first step and pushes
# only the step that hits the limit.  Reported, not papered over in the oracle.
@pytest.fixture(autouse=True)
def _frozen_clock(monkeypatch):
    import app.time as app_time

    monkeypatch.setattr(app_time, "now", lambda: FROZEN_UTC)
    monkeypatch.setattr(app_time, "utcnow", lambda: FROZEN_UTC)
    monkeypatch.setattr(
        "app.queue_logic._campaign_now",
        lambda campaign: campaign_now(campaign, FROZEN_UTC),
    )


def _local_dt(dt: datetime, tz_name: str | None) -> datetime:
    if tz_name and ZoneInfo is not None:
        return dt.replace(tzinfo=ZoneInfo("UTC")).astimezone(ZoneInfo(tz_name)).replace(tzinfo=None)
    return dt


async def _build_fixture(session, seed: int):
    rng = random.Random(seed)
    today = time_provider.today()

    inboxes = []
    for index in range(rng.randint(1, 3)):
        inbox = await make_inbox(
            session,
            email=f"oracle-{seed}-{index}@test.local",
            max_emails_per_day=rng.randint(1, 5),
            wait_minutes_between=rng.choice([0, 30]),
            provider="gmail",
        )
        inbox.max_jitter_seconds = 0
        if rng.random() < 0.35:
            inbox.ramp_up_enabled = True
            inbox.ramp_up_start = 1
            inbox.ramp_up_step_size = 1
            inbox.ramp_up_started_at = datetime.combine(
                today, time(12, 0)
            ) - timedelta(days=rng.randint(0, 3))
        inboxes.append(inbox)
    if len(inboxes) > 1 and rng.random() < 0.3:
        rng.choice(inboxes).paused = True
    active_pool = [inbox for inbox in inboxes if not inbox.paused]

    campaigns = []
    total_campaigns = rng.randint(1, 3)
    tz_campaign = rng.randrange(total_campaigns)
    for index in range(total_campaigns):
        campaign = await make_campaign(
            session,
            name=f"oracle-{seed}-{index}",
            sending_days=list(
                rng.choice([[0, 1, 2, 3, 4], [0, 1, 2, 3, 4, 5, 6], [1, 3, 5], [0, 2, 4]])
            ),
            paused=rng.random() < 0.15,
        )
        if index == tz_campaign and rng.random() < 0.6:
            campaign.timezone = "Africa/Cairo"
        steps = rng.randint(2, 4)
        for position in range(steps):
            await make_sequence(
                session,
                campaign.id,
                position=position,
                wait_days_after_previous=(0 if position == 0 else rng.randint(0, 2)),
            )
        assigned = sorted(
            rng.sample(active_pool, rng.randint(1, len(active_pool))),
            key=lambda row: row.id,
        )
        for position, inbox in enumerate(assigned):
            await make_campaign_inbox(session, campaign.id, inbox.id, position=position)
        campaigns.append((campaign, assigned, steps))

    for lead_index in range(rng.randint(5, 30)):
        lead = await make_lead(session, email=f"lead-{seed}-{lead_index}@test.local")
        campaign, assigned, steps = rng.choice(campaigns)
        cl = await make_campaign_lead(session, campaign.id, lead.id)
        roll = rng.random()
        if roll < 0.10:
            cl.enrollment_status = "bounced"
        elif roll < 0.16:
            cl.enrollment_status = "unsubscribed"
        elif roll < 0.22:
            cl.sending_paused = True
        elif roll < 0.28:
            cl.interest_status = "not_interested"
        elif roll < 0.32:
            lead.email_verification_status = "invalid"
        if steps > 1 and rng.random() < 0.35:
            inbox = rng.choice(assigned)
            base = today - timedelta(days=rng.randint(2, 10))
            for step in range(rng.randint(1, steps - 1)):
                await make_email_log(
                    session,
                    lead_id=lead.id,
                    campaign_id=campaign.id,
                    sequence_index=step,
                    inbox_id=inbox.id,
                    sent_at=datetime.combine(base + timedelta(days=step), time(9, 0)),
                )
    await session.flush()
    return campaigns


async def _run_and_compare(session, seed: int, mode: str = "v2"):
    campaigns = await _build_fixture(session, seed)
    assert (await session.scalar(select(func.count(QueueSlot.id)))) == 0

    if mode == "legacy":
        from app.queue_mode import set_mode

        await set_mode(session, "legacy")
        await session.commit()

    order = [campaign.id for campaign, _inboxes, _steps in campaigns]
    expected = await expected_slots(session, order, mode=mode, now_utc=FROZEN_UTC)
    for campaign_id in order:
        await recalculate_campaign(session, campaign_id)

    campaign_by_id = {campaign.id: campaign for campaign, _i, _s in campaigns}
    rows = (
        await session.execute(
            select(QueueSlot, CampaignLead.campaign_id, CampaignLead.lead_id).join(
                CampaignLead, CampaignLead.id == QueueSlot.campaign_lead_id
            )
        )
    ).all()

    actual = set()
    seen = set()
    inboxes_per_enrollment = defaultdict(set)
    slots_per_inbox_day = Counter()
    slots_per_enrollment = defaultdict(list)
    for slot, campaign_id, lead_id in rows:
        campaign = campaign_by_id[campaign_id]
        local = _local_dt(slot.scheduled_date, campaign.timezone)
        key = (slot.campaign_lead_id, slot.sequence_index, slot.inbox_id, local.date())
        actual.add(key)
        assert key not in seen, f"seed={seed} duplicate slot {key}"
        seen.add(key)
        inboxes_per_enrollment[slot.campaign_lead_id].add(slot.inbox_id)
        slots_per_inbox_day[(slot.inbox_id, local.date())] += 1
        slots_per_enrollment[(campaign_id, lead_id)].append((slot.sequence_index, local))

    all_inboxes = {row.id: row for row in (await session.execute(select(Inbox))).scalars()}
    assigned_inbox_ids = {
        inbox.id for _c, assigned, _s in campaigns for inbox in assigned
    }

    for slot, campaign_id, _lead_id in rows:
        campaign = campaign_by_id[campaign_id]
        local = _local_dt(slot.scheduled_date, campaign.timezone)
        today = campaign_today(campaign, FROZEN_UTC)
        assert local.date().weekday() in campaign.sending_days, f"seed={seed} non-sending day {local}"
        assert local.date() >= today, f"seed={seed} slot in the past {local}"
        if mode != "legacy":
            assert local.date() <= today + timedelta(days=queue_horizon_days()), f"seed={seed} past horizon {local}"
        assert slot.inbox_id in assigned_inbox_ids, f"seed={seed} inbox not in campaign"
        assert time(9, 0) <= local.time() <= time(17, 0), f"seed={seed} outside window {local}"

    for (inbox_id, day), count in slots_per_inbox_day.items():
        limit = effective_daily_limit(all_inboxes[inbox_id], day)
        assert count <= limit, f"seed={seed} inbox {inbox_id} {day}: {count} > {limit}"

    for (inbox_id, day) in slots_per_inbox_day:
        times = sorted(
            _local_dt(slot.scheduled_date, campaign_by_id[cid].timezone).time()
            for slot, cid, _lead in rows
            if slot.inbox_id == inbox_id
            and _local_dt(slot.scheduled_date, campaign_by_id[cid].timezone).date() == day
        )
        gap = all_inboxes[inbox_id].wait_minutes_between
        for earlier, later in zip(times, times[1:]):
            delta = (later.hour * 60 + later.minute) - (earlier.hour * 60 + earlier.minute)
            assert delta >= gap, f"seed={seed} inbox {inbox_id} {day}: gap {delta} < {gap}"

    for campaign_lead_id, inbox_ids in inboxes_per_enrollment.items():
        assert len(inbox_ids) == 1, f"seed={seed} enrollment {campaign_lead_id} uses {inbox_ids}"

    last_sent = {}
    for campaign_id, lead_id, sent_at in (
        await session.execute(
            select(EmailLog.campaign_id, EmailLog.lead_id, EmailLog.sent_at)
        )
    ).all():
        current = last_sent.get((campaign_id, lead_id))
        if current is None or sent_at > current:
            last_sent[(campaign_id, lead_id)] = sent_at

    waits = {
        (seq.campaign_id, seq.position): seq.wait_days_after_previous
        for seq in (await session.execute(select(Sequence))).scalars()
    }
    for (campaign_id, lead_id), placements in slots_per_enrollment.items():
        campaign = campaign_by_id[campaign_id]
        placements.sort()
        anchor = last_sent.get((campaign_id, lead_id))
        anchor_date = anchor.date() if anchor is not None else None
        for index, local in placements:
            if anchor_date is not None:
                required = business_days_after(
                    anchor_date, campaign.sending_days, waits[(campaign_id, index)]
                )
                assert local.date() >= required, (
                    f"seed={seed} step {index} on {local.date()} before required {required}"
                )
            anchor_date = local.date()

    if actual != expected.slots:
        missing = sorted(expected.slots - actual)
        extra = sorted(actual - expected.slots)
        pytest.fail(
            f"seed={seed} oracle mismatch\n missing={missing[:15]}\n extra={extra[:15]}"
        )


@pytest.mark.asyncio
@pytest.mark.parametrize("seed", SEEDS)
async def test_oracle_parity(session, seed):
    await _run_and_compare(session, seed)


@pytest.mark.asyncio
@pytest.mark.parametrize("seed", [0, 1, 2])
async def test_oracle_parity_legacy_mode(session, seed):
    """Legacy has no rolling-horizon bound; the oracle models that too."""
    await _run_and_compare(session, seed, mode="legacy")
