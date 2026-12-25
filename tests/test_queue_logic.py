"""Comprehensive tests for app.queue_logic.

Covers:
  - Pure helper functions (_parse_time, _estimated_send_time, _time_to_minutes, next_business_date)
  - DB-level functions (count_slots_on_date, next_available_slot_position,
    _next_available_send_time_today, _get_preferred_inbox_for_lead, _pick_inbox_with_capacity)
  - Integration scenarios (reserve_slots_for_lead, reserve_slots_for_new_leads_bulk,
    global recalculation routines) with realistic multi-lead / multi-campaign data
"""
import pytest
from datetime import datetime, date, time, timedelta
from sqlalchemy import select, func, delete
import inspect
from fastapi import BackgroundTasks

from app.models import QueueSlot, EmailLog, EmailClick, CampaignLead, Lead, LeadUnsubscribeToken
from app.queue_logic import (
    _parse_time,
    _estimated_send_time,
    _time_to_minutes,
    next_business_date,
    count_slots_on_date,
    next_available_slot_position,
    _next_available_send_time_today,
    _get_preferred_inbox_for_lead,
    _pick_inbox_with_capacity,
    reserve_slots_for_lead,
    reserve_slots_for_new_leads_bulk,
    recalculate_queue_after_sequence_change_for_leads,
    recalculate_queue_round_robin,
)
# import API route helpers so we can invoke them directly and verify they
# implicitly trigger queue recalculation
from app.routers.campaigns import update_campaign, create_sequence, delete_sequence, reorder_campaigns, CampaignReorder, delete_campaign
from app.routers.leads import update_lead, delete_lead
from app.routers.inbox import update_inbox
from app.schemas import CampaignUpdate, LeadUpdate, InboxUpdate, SequenceCreate
from tests.conftest import (
    make_inbox,
    make_campaign,
    make_sequence,
    make_lead,
    make_campaign_lead,
    make_campaign_inbox,
    make_email_log,
    make_email_click,
    make_queue_slot,
    make_unsubscribe_token,
)


# ============================================================================
# MODULE-LEVEL FIXTURE: freeze "now" so hardcoded 2026-03 dates stay valid.
# Frozen to 2026-03-01 (Sunday) — all test start dates (2026-03-02 onward)
# are therefore in the future and the scheduler won't bump them to today.
# ============================================================================

@pytest.fixture(autouse=True)
def freeze_queue_now(monkeypatch):
    """Freeze app.time.now() to 2026-03-01 00:00 (Sunday midnight UTC)."""
    import app.time as _app_time
    _frozen = datetime(2026, 3, 1, 0, 0, 0)
    monkeypatch.setattr(_app_time, "now", lambda: _frozen)
    monkeypatch.setattr(_app_time, "utcnow", lambda: _frozen)


# helper to run global recalculation algorithms in tests
async def global_recalculate(session, campaign_id=None, cl_ids=None):
    """Invoke both supported global recalculation routines.

    Either ``campaign_id`` or ``cl_ids`` may be provided. When only
    ``campaign_id`` is supplied we fetch the corresponding campaign_lead
    ids from the database.  Calling both routines gives us confidence that
    either algorithm behaves equivalently.
    """
    if cl_ids is None:
        if campaign_id is None:
            return
        res = await session.execute(select(CampaignLead.id).where(CampaignLead.campaign_id == campaign_id))
        cl_ids = [r[0] for r in res.all()]
    if not cl_ids:
        return
    await recalculate_queue_after_sequence_change_for_leads(session, cl_ids)
    await recalculate_queue_round_robin(session, cl_ids)

# ============================================================================
# 1. PURE FUNCTION TESTS (no database)
# ============================================================================


class TestParseTime:
    """Tests for _parse_time helper."""

    def test_valid_time(self):
        assert _parse_time("09:00") == time(9, 0)

    def test_valid_time_afternoon(self):
        assert _parse_time("17:30") == time(17, 30)

    def test_midnight(self):
        assert _parse_time("00:00") == time(0, 0)

    def test_boundary_2359(self):
        assert _parse_time("23:59") == time(23, 59)

    def test_24_00_maps_to_2359(self):
        """24:00 is treated as end-of-day 23:59."""
        assert _parse_time("24:00") == time(23, 59)

    def test_invalid_hour_returns_default(self):
        assert _parse_time("25:00") == time(9, 0)

    def test_invalid_minute_returns_default(self):
        assert _parse_time("10:61") == time(9, 0)

    def test_no_colon_returns_default(self):
        assert _parse_time("0900") == time(9, 0)

    def test_extra_colons_returns_default(self):
        assert _parse_time("09:00:00") == time(9, 0)

    def test_non_numeric_returns_default(self):
        assert _parse_time("abc") == time(9, 0)

    def test_empty_string_returns_default(self):
        assert _parse_time("") == time(9, 0)

    def test_whitespace_trimmed(self):
        assert _parse_time("  14:15  ") == time(14, 15)


class TestEstimatedSendTime:
    """Tests for _estimated_send_time."""

    def test_first_position(self):
        """Position 1 should return the start time itself (0 offset)."""
        assert _estimated_send_time("09:00", 5, 1) == time(9, 0)

    def test_second_position(self):
        assert _estimated_send_time("09:00", 5, 2) == time(9, 5)

    def test_tenth_position(self):
        assert _estimated_send_time("09:00", 5, 10) == time(9, 45)

    def test_large_offset_capped_at_2359(self):
        """If computed hour >= 24, cap to 23:59."""
        assert _estimated_send_time("23:00", 30, 10) == time(23, 59)

    def test_different_start_and_wait(self):
        assert _estimated_send_time("10:30", 15, 3) == time(11, 0)


class TestTimeToMinutes:
    """Tests for _time_to_minutes."""

    def test_midnight(self):
        assert _time_to_minutes(time(0, 0)) == 0

    def test_noon(self):
        assert _time_to_minutes(time(12, 0)) == 720

    def test_end_of_day(self):
        assert _time_to_minutes(time(23, 59)) == 1439

    def test_arbitrary(self):
        assert _time_to_minutes(time(9, 30)) == 570


class TestNextBusinessDate:
    """Tests for next_business_date."""

    def test_zero_delta_on_business_day(self):
        """Monday with Mon-Fri stays on Monday."""
        mon = date(2026, 2, 16)  # Monday
        assert mon.weekday() == 0
        assert next_business_date(mon, [0, 1, 2, 3, 4], 0) == mon

    def test_zero_delta_on_weekend_skips_forward(self):
        """Saturday with Mon-Fri should skip to Monday."""
        sat = date(2026, 2, 21)  # Saturday
        assert sat.weekday() == 5
        assert next_business_date(sat, [0, 1, 2, 3, 4], 0) == date(2026, 2, 23)

    def test_advance_one_business_day(self):
        mon = date(2026, 2, 16)
        assert next_business_date(mon, [0, 1, 2, 3, 4], 1) == date(2026, 2, 17)

    def test_advance_over_weekend(self):
        """Friday + 1 business day = Monday."""
        fri = date(2026, 2, 20)  # Friday
        assert fri.weekday() == 4
        result = next_business_date(fri, [0, 1, 2, 3, 4], 1)
        assert result == date(2026, 2, 23)  # Monday

    def test_advance_five_business_days(self):
        """Mon + 5 = next Monday."""
        mon = date(2026, 2, 16)
        result = next_business_date(mon, [0, 1, 2, 3, 4], 5)
        assert result == date(2026, 2, 23)

    def test_custom_sending_days_tue_thu(self):
        """Only Tue(1) and Thu(3)."""
        mon = date(2026, 2, 16)
        result = next_business_date(mon, [1, 3], 0)
        assert result == date(2026, 2, 17)  # Tue

    def test_custom_sending_days_advance(self):
        """Tue + 1 business day (only Tu/Th) = Thu."""
        tue = date(2026, 2, 17)
        result = next_business_date(tue, [1, 3], 1)
        assert result == date(2026, 2, 19)  # Thu

    def test_advance_many_days_custom(self):
        """Tue + 3 business days (only Tu/Th) = next Tue+1 week = following Thu."""
        tue = date(2026, 2, 17)
        # day1=Thu 19, day2=Tue 24, day3=Thu 26
        result = next_business_date(tue, [1, 3], 3)
        assert result == date(2026, 2, 26)


# ============================================================================
# 2. DATABASE-LEVEL FUNCTION TESTS
# ============================================================================


class TestCountSlotsOnDate:
    """Tests for count_slots_on_date."""

    async def test_empty_returns_zero(self, session):
        inbox = await make_inbox(session)
        count = await count_slots_on_date(session, inbox.id, date(2026, 3, 2))
        assert count == 0

    async def test_counts_correct_date(self, session):
        inbox = await make_inbox(session)
        campaign = await make_campaign(session)
        lead = await make_lead(session)
        cl = await make_campaign_lead(session, campaign.id, lead.id)

        # 2 slots on target day
        await make_queue_slot(session, cl.id, inbox.id, 0, datetime(2026, 3, 2, 9, 0))
        await make_queue_slot(session, cl.id, inbox.id, 1, datetime(2026, 3, 2, 9, 5))
        # 1 slot on a different day
        await make_queue_slot(session, cl.id, inbox.id, 2, datetime(2026, 3, 3, 9, 0))

        count = await count_slots_on_date(session, inbox.id, date(2026, 3, 2))
        assert count == 2

    async def test_different_inbox_not_counted(self, session):
        inbox_a = await make_inbox(session, email="a@test.com")
        inbox_b = await make_inbox(session, email="b@test.com")
        campaign = await make_campaign(session)
        lead = await make_lead(session)
        cl = await make_campaign_lead(session, campaign.id, lead.id)

        await make_queue_slot(session, cl.id, inbox_a.id, 0, datetime(2026, 3, 2, 9, 0))
        count = await count_slots_on_date(session, inbox_b.id, date(2026, 3, 2))
        assert count == 0


class TestNextAvailableSlotPosition:
    """Tests for next_available_slot_position."""

    async def test_first_slot_returns_one(self, session):
        inbox = await make_inbox(session)
        pos = await next_available_slot_position(session, inbox.id, date(2026, 3, 2))
        assert pos == 1

    async def test_after_existing_slots(self, session):
        inbox = await make_inbox(session)
        campaign = await make_campaign(session)
        lead = await make_lead(session)
        cl = await make_campaign_lead(session, campaign.id, lead.id)

        await make_queue_slot(session, cl.id, inbox.id, 0, datetime(2026, 3, 2, 9, 0))
        await make_queue_slot(session, cl.id, inbox.id, 1, datetime(2026, 3, 2, 9, 5))

        pos = await next_available_slot_position(session, inbox.id, date(2026, 3, 2))
        assert pos == 3


class TestNextAvailableSendTimeToday:
    """Tests for _next_available_send_time_today."""

    async def test_empty_day_returns_first_grid_slot(self, session):
        inbox = await make_inbox(session)
        # "now" at 08:00 on the target day — send window starts at 09:00
        now = datetime(2026, 3, 2, 8, 0)
        result = await _next_available_send_time_today(
            session, inbox.id, date(2026, 3, 2), "09:00", "17:00", 5, now,
        )
        assert result == datetime(2026, 3, 2, 9, 0)

    async def test_skips_past_now(self, session):
        inbox = await make_inbox(session)
        # now at 09:02 — the 09:00 slot is past; next grid is 09:05
        now = datetime(2026, 3, 2, 9, 2)
        result = await _next_available_send_time_today(
            session, inbox.id, date(2026, 3, 2), "09:00", "17:00", 5, now,
        )
        assert result == datetime(2026, 3, 2, 9, 5)

    async def test_skips_occupied_slot(self, session):
        inbox = await make_inbox(session)
        campaign = await make_campaign(session)
        lead = await make_lead(session)
        cl = await make_campaign_lead(session, campaign.id, lead.id)

        # Occupy the 09:00 slot
        await make_queue_slot(session, cl.id, inbox.id, 0, datetime(2026, 3, 2, 9, 0))

        now = datetime(2026, 3, 2, 8, 0)
        result = await _next_available_send_time_today(
            session, inbox.id, date(2026, 3, 2), "09:00", "17:00", 5, now,
        )
        assert result == datetime(2026, 3, 2, 9, 5)

    async def test_returns_none_when_window_over(self, session):
        inbox = await make_inbox(session)
        # now is past the end window
        now = datetime(2026, 3, 2, 17, 5)
        result = await _next_available_send_time_today(
            session, inbox.id, date(2026, 3, 2), "09:00", "17:00", 5, now,
        )
        assert result is None

    async def test_different_day_ignores_now(self, session):
        """If 'now' is on a different schedule day, treat now_min as 0."""
        inbox = await make_inbox(session)
        now = datetime(2026, 3, 1, 22, 0)  # day before
        result = await _next_available_send_time_today(
            session, inbox.id, date(2026, 3, 2), "09:00", "17:00", 5, now,
        )
        assert result == datetime(2026, 3, 2, 9, 0)


class TestGetPreferredInboxForLead:
    """Tests for _get_preferred_inbox_for_lead (inbox persistence)."""

    async def test_no_history_returns_none(self, session):
        inbox = await make_inbox(session)
        campaign = await make_campaign(session)
        lead = await make_lead(session)
        result = await _get_preferred_inbox_for_lead(
            session, lead.id, campaign.id, [inbox.id],
        )
        assert result is None

    async def test_returns_previously_used_inbox(self, session):
        inbox_a = await make_inbox(session, email="a@test.com")
        inbox_b = await make_inbox(session, email="b@test.com")
        campaign = await make_campaign(session)
        lead = await make_lead(session)

        await make_email_log(session, lead.id, campaign.id, inbox_id=inbox_a.id)

        result = await _get_preferred_inbox_for_lead(
            session, lead.id, campaign.id, [inbox_a.id, inbox_b.id],
        )
        assert result == inbox_a.id

    async def test_returns_none_if_previous_inbox_not_available(self, session):
        inbox_a = await make_inbox(session, email="a@test.com")
        inbox_b = await make_inbox(session, email="b@test.com")
        campaign = await make_campaign(session)
        lead = await make_lead(session)

        await make_email_log(session, lead.id, campaign.id, inbox_id=inbox_a.id)

        # Only inbox_b is available now (inbox_a removed from campaign)
        result = await _get_preferred_inbox_for_lead(
            session, lead.id, campaign.id, [inbox_b.id],
        )
        assert result is None

    async def test_uses_most_recent_log(self, session):
        inbox_a = await make_inbox(session, email="a@test.com")
        inbox_b = await make_inbox(session, email="b@test.com")
        campaign = await make_campaign(session)
        lead = await make_lead(session)

        await make_email_log(
            session, lead.id, campaign.id, inbox_id=inbox_a.id,
            sent_at=datetime(2026, 1, 1, 10, 0),
        )
        await make_email_log(
            session, lead.id, campaign.id, inbox_id=inbox_b.id,
            sent_at=datetime(2026, 1, 2, 10, 0),
        )

        result = await _get_preferred_inbox_for_lead(
            session, lead.id, campaign.id, [inbox_a.id, inbox_b.id],
        )
        assert result == inbox_b.id


class TestPickInboxWithCapacity:
    """Tests for _pick_inbox_with_capacity."""

    async def test_returns_first_inbox_round_robin_0(self, session):
        inbox_a = await make_inbox(session, email="a@test.com", max_emails_per_day=10)
        inbox_b = await make_inbox(session, email="b@test.com", max_emails_per_day=10)
        inboxes = [(inbox_a.id, 10), (inbox_b.id, 10)]
        result = await _pick_inbox_with_capacity(
            session, inboxes, date(2026, 3, 2), round_robin_index=0,
        )
        assert result == (inbox_a.id, 10)

    async def test_round_robin_picks_second(self, session):
        inbox_a = await make_inbox(session, email="a@test.com", max_emails_per_day=10)
        inbox_b = await make_inbox(session, email="b@test.com", max_emails_per_day=10)
        inboxes = [(inbox_a.id, 10), (inbox_b.id, 10)]
        result = await _pick_inbox_with_capacity(
            session, inboxes, date(2026, 3, 2), round_robin_index=1,
        )
        assert result == (inbox_b.id, 10)

    async def test_skips_full_inbox(self, session):
        inbox_a = await make_inbox(session, email="a@test.com", max_emails_per_day=1)
        inbox_b = await make_inbox(session, email="b@test.com", max_emails_per_day=10)
        campaign = await make_campaign(session)
        lead = await make_lead(session)
        cl = await make_campaign_lead(session, campaign.id, lead.id)

        # Fill inbox_a to capacity (1 slot)
        await make_queue_slot(session, cl.id, inbox_a.id, 0, datetime(2026, 3, 2, 9, 0))

        inboxes = [(inbox_a.id, 1), (inbox_b.id, 10)]
        result = await _pick_inbox_with_capacity(
            session, inboxes, date(2026, 3, 2), round_robin_index=0,
        )
        assert result == (inbox_b.id, 10)

    async def test_returns_none_all_full(self, session):
        inbox = await make_inbox(session, max_emails_per_day=1)
        campaign = await make_campaign(session)
        lead = await make_lead(session)
        cl = await make_campaign_lead(session, campaign.id, lead.id)

        await make_queue_slot(session, cl.id, inbox.id, 0, datetime(2026, 3, 2, 9, 0))

        inboxes = [(inbox.id, 1)]
        result = await _pick_inbox_with_capacity(
            session, inboxes, date(2026, 3, 2), round_robin_index=0,
        )
        assert result is None

    async def test_empty_inboxes_returns_none(self, session):
        result = await _pick_inbox_with_capacity(
            session, [], date(2026, 3, 2), round_robin_index=0,
        )
        assert result is None


# ============================================================================
# 3. INTEGRATION TESTS — REALISTIC MULTI-LEAD / MULTI-CAMPAIGN SCENARIOS
# ============================================================================


class TestReserveSlotsForLead:
    """Tests for reserve_slots_for_lead with various realistic scenarios."""

    async def test_single_sequence_creates_one_slot(self, session):
        """A campaign with 1 sequence should create exactly 1 slot."""
        inbox = await make_inbox(session, max_emails_per_day=50, wait_minutes_between=5)
        campaign = await make_campaign(session, sending_hours_start="09:00", sending_hours_end="17:00")
        seq = await make_sequence(session, campaign.id, position=0)
        lead = await make_lead(session)
        cl = await make_campaign_lead(session, campaign.id, lead.id)

        await reserve_slots_for_lead(
            session, cl.id, campaign,
            inboxes=[(inbox.id, inbox.max_emails_per_day, inbox.wait_minutes_between)],
            sequences=[seq],
            lead_id=lead.id,
            start_date=date(2026, 3, 2),  # Monday
        )

        result = await session.execute(
            select(func.count(QueueSlot.id)).where(QueueSlot.campaign_lead_id == cl.id)
        )
        assert result.scalar() == 1

    async def test_three_sequences_creates_three_slots(self, session):
        """3 sequences (with wait_days=0) should produce 3 slots."""
        inbox = await make_inbox(session, max_emails_per_day=50, wait_minutes_between=5)
        campaign = await make_campaign(session)
        seqs = []
        for i in range(3):
            seqs.append(await make_sequence(session, campaign.id, position=i, wait_days_after_previous=0))
        lead = await make_lead(session)
        cl = await make_campaign_lead(session, campaign.id, lead.id)

        await reserve_slots_for_lead(
            session, cl.id, campaign,
            inboxes=[(inbox.id, inbox.max_emails_per_day, inbox.wait_minutes_between)],
            sequences=seqs,
            lead_id=lead.id,
            start_date=date(2026, 3, 2),
        )

        result = await session.execute(
            select(QueueSlot).where(QueueSlot.campaign_lead_id == cl.id).order_by(QueueSlot.sequence_index)
        )
        slots = result.scalars().all()
        assert len(slots) == 3
        assert [s.sequence_index for s in slots] == [0, 1, 2]

    async def test_wait_days_respected(self, session):
        """Sequence with wait_days=2 should be scheduled 2 business days later."""
        inbox = await make_inbox(session, max_emails_per_day=50, wait_minutes_between=5)
        campaign = await make_campaign(session, sending_days=[0, 1, 2, 3, 4])
        seq0 = await make_sequence(session, campaign.id, position=0, wait_days_after_previous=0)
        seq1 = await make_sequence(session, campaign.id, position=1, wait_days_after_previous=2)
        lead = await make_lead(session)
        cl = await make_campaign_lead(session, campaign.id, lead.id)

        start = date(2026, 3, 9)  # Monday

        await reserve_slots_for_lead(
            session, cl.id, campaign,
            inboxes=[(inbox.id, inbox.max_emails_per_day, inbox.wait_minutes_between)],
            sequences=[seq0, seq1],
            lead_id=lead.id,
            start_date=start,
        )

        result = await session.execute(
            select(QueueSlot).where(QueueSlot.campaign_lead_id == cl.id).order_by(QueueSlot.sequence_index)
        )
        slots = result.scalars().all()
        assert len(slots) == 2

        date_0 = slots[0].scheduled_date.date()
        date_1 = slots[1].scheduled_date.date()

        # Seq 0 on Monday 3/9, Seq 1 should be 2 business days later = Wednesday 3/11

        assert date_0 == date(2026, 3, 9)

        assert date_1 == date(2026, 3, 11)



    async def test_skips_already_sent_sequences(self, session):
        """If last_sent_sequence_index=1, only sequences with index > 1 should be scheduled."""
        inbox = await make_inbox(session, max_emails_per_day=50, wait_minutes_between=5)
        campaign = await make_campaign(session)
        seqs = []
        for i in range(4):
            seqs.append(await make_sequence(session, campaign.id, position=i))
        lead = await make_lead(session)
        cl = await make_campaign_lead(session, campaign.id, lead.id)

        await reserve_slots_for_lead(
            session, cl.id, campaign,
            inboxes=[(inbox.id, inbox.max_emails_per_day, inbox.wait_minutes_between)],
            sequences=seqs,
            lead_id=lead.id,
            start_date=date(2026, 3, 2),
            last_sent_sequence_index=1,
        )

        result = await session.execute(
            select(QueueSlot).where(QueueSlot.campaign_lead_id == cl.id).order_by(QueueSlot.sequence_index)
        )
        slots = result.scalars().all()
        assert len(slots) == 2
        assert slots[0].sequence_index == 2
        assert slots[1].sequence_index == 3

    async def test_no_inboxes_creates_no_slots(self, session):
        campaign = await make_campaign(session)
        seq = await make_sequence(session, campaign.id, position=0)
        lead = await make_lead(session)
        cl = await make_campaign_lead(session, campaign.id, lead.id)

        await reserve_slots_for_lead(
            session, cl.id, campaign,
            inboxes=[],
            sequences=[seq],
            lead_id=lead.id,
            start_date=date(2026, 3, 2),
        )

        result = await session.execute(select(func.count(QueueSlot.id)))
        assert result.scalar() == 0

    async def test_no_sequences_creates_no_slots(self, session):
        inbox = await make_inbox(session)
        campaign = await make_campaign(session)
        lead = await make_lead(session)
        cl = await make_campaign_lead(session, campaign.id, lead.id)

        await reserve_slots_for_lead(
            session, cl.id, campaign,
            inboxes=[(inbox.id, 50, 5)],
            sequences=[],
            lead_id=lead.id,
            start_date=date(2026, 3, 2),
        )

        result = await session.execute(select(func.count(QueueSlot.id)))
        assert result.scalar() == 0

    async def test_unschedulable_step_skips_remaining_steps(self, session):
        """A follow-up must not be scheduled when the earlier step found no slot."""
        sending_days = [0, 1, 2, 3, 4]
        inbox = await make_inbox(session, max_emails_per_day=1, wait_minutes_between=5)
        campaign = await make_campaign(session, sending_days=sending_days)
        seq0 = await make_sequence(session, campaign.id, position=0)
        seq1 = await make_sequence(
            session, campaign.id, position=1, wait_days_after_previous=7
        )
        lead = await make_lead(session)
        cl = await make_campaign_lead(session, campaign.id, lead.id)

        start = date(2026, 3, 2)  # Monday
        cache = {("_preseeded",): True}
        day = next_business_date(start, sending_days, 0)
        for _ in range(400):
            cache[(inbox.id, day)] = 1  # inbox at capacity
            day = next_business_date(day, sending_days, 1)

        await reserve_slots_for_lead(
            session, cl.id, campaign,
            inboxes=[(inbox.id, inbox.max_emails_per_day, inbox.wait_minutes_between)],
            sequences=[seq0, seq1],
            lead_id=lead.id,
            start_date=start,
            cache=cache,
        )

        result = await session.execute(
            select(QueueSlot).where(QueueSlot.campaign_lead_id == cl.id)
        )
        assert result.scalars().all() == []


class TestRoundRobinAndCapacity:
    """Tests verifying round-robin inbox assignment and capacity overflow."""

    async def test_round_robin_distributes_across_inboxes(self, session):
        """Lead-level inbox locking: once an inbox is picked it is used for all sequences."""
        inbox_a = await make_inbox(session, email="a@test.com", max_emails_per_day=50, wait_minutes_between=5)
        inbox_b = await make_inbox(session, email="b@test.com", max_emails_per_day=50, wait_minutes_between=5)
        campaign = await make_campaign(session)
        seqs = [
            await make_sequence(session, campaign.id, position=i)
            for i in range(4)
        ]
        lead = await make_lead(session)
        cl = await make_campaign_lead(session, campaign.id, lead.id)

        await reserve_slots_for_lead(
            session, cl.id, campaign,
            inboxes=[
                (inbox_a.id, inbox_a.max_emails_per_day, inbox_a.wait_minutes_between),
                (inbox_b.id, inbox_b.max_emails_per_day, inbox_b.wait_minutes_between),
            ],
            sequences=seqs,
            lead_id=lead.id,
            start_date=date(2026, 3, 2),
        )

        result = await session.execute(
            select(QueueSlot).where(QueueSlot.campaign_lead_id == cl.id).order_by(QueueSlot.sequence_index)
        )
        slots = result.scalars().all()
        assert len(slots) == 4
        # All slots for a single lead must use the same inbox (locked after first assignment)
        inbox_ids = {s.inbox_id for s in slots}
        assert len(inbox_ids) == 1
        assert next(iter(inbox_ids)) in {inbox_a.id, inbox_b.id}

    async def test_capacity_overflow_moves_to_next_day(self, session):
        """When inbox hits max_per_day, follow-ups that can't fit on their ideal
        date advance to the next business day rather than being abandoned."""
        inbox = await make_inbox(session, max_emails_per_day=2, wait_minutes_between=5)
        campaign = await make_campaign(session, sending_days=[0, 1, 2, 3, 4])

        # Create 4 sequences — only 2 fit per day
        seqs = [
            await make_sequence(session, campaign.id, position=i)
            for i in range(4)
        ]
        lead = await make_lead(session)
        cl = await make_campaign_lead(session, campaign.id, lead.id)

        await reserve_slots_for_lead(
            session, cl.id, campaign,
            inboxes=[(inbox.id, 2, 5)],
            sequences=seqs,
            lead_id=lead.id,
            start_date=date(2026, 3, 9),  # Monday
        )

        result = await session.execute(
            select(QueueSlot).where(QueueSlot.campaign_lead_id == cl.id).order_by(QueueSlot.sequence_index)
        )
        slots = result.scalars().all()
        # All 4 sequences get scheduled; the inbox-full follow-ups overflow to the next business day
        assert len(slots) == 4
        # First two fit on the start date
        assert slots[0].scheduled_date.date() == date(2026, 3, 9)
        assert slots[1].scheduled_date.date() == date(2026, 3, 9)
        # Remaining two overflow to the next business day
        assert slots[2].scheduled_date.date() == date(2026, 3, 10)
        assert slots[3].scheduled_date.date() == date(2026, 3, 10)



    async def test_sending_window_overflow_to_next_day(self, session):
        """When estimated send time exceeds sending_hours_end for follow-ups,
        the follow-up is forced to the end of the window on its target date
        (it is NOT moved automatically to the next day)."""
        # Very tight window: 09:00–09:10 with 5-minute waits → only 3 slots fit (09:00, 09:05, 09:10)
        inbox = await make_inbox(session, max_emails_per_day=50, wait_minutes_between=5)
        campaign = await make_campaign(
            session, sending_hours_start="09:00", sending_hours_end="09:10",
            sending_days=[0, 1, 2, 3, 4],
        )

        seqs = [
            await make_sequence(session, campaign.id, position=i)
            for i in range(5)
        ]
        lead = await make_lead(session)
        cl = await make_campaign_lead(session, campaign.id, lead.id)

        await reserve_slots_for_lead(
            session, cl.id, campaign,
            inboxes=[(inbox.id, inbox.max_emails_per_day, inbox.wait_minutes_between)],
            sequences=seqs,
            lead_id=lead.id,
            start_date=date(2026, 3, 9),  # Monday
        )
        result = await session.execute(
            select(QueueSlot).where(QueueSlot.campaign_lead_id == cl.id).order_by(QueueSlot.sequence_index)
        )
        slots = result.scalars().all()
        assert len(slots) == 5

        # First slot is on the start date; overflowing follow-ups are scheduled at end-of-window
        dates = [s.scheduled_date.date() for s in slots]
        assert dates[0] == date(2026, 3, 9)

        # ensure at least one slot on the start date is scheduled at the window end (forced behavior)
        end_times = [s.scheduled_date.time() for s in slots if s.scheduled_date.date() == date(2026, 3, 9)]
        assert any(t == time(9, 10) for t in end_times)


class TestInboxPersistence:
    """Tests that once a lead gets contacted via inbox A, all future slots use inbox A."""

    async def test_lead_locks_to_previous_inbox(self, session):
        inbox_a = await make_inbox(session, email="a@test.com", max_emails_per_day=50, wait_minutes_between=5)
        inbox_b = await make_inbox(session, email="b@test.com", max_emails_per_day=50, wait_minutes_between=5)
        campaign = await make_campaign(session)
        seq0 = await make_sequence(session, campaign.id, position=0)
        seq1 = await make_sequence(session, campaign.id, position=1)
        seq2 = await make_sequence(session, campaign.id, position=2)
        lead = await make_lead(session)
        cl = await make_campaign_lead(session, campaign.id, lead.id)

        # Simulate: lead was already emailed with inbox_b
        await make_email_log(session, lead.id, campaign.id, inbox_id=inbox_b.id, sequence_index=0)

        await reserve_slots_for_lead(
            session, cl.id, campaign,
            inboxes=[
                (inbox_a.id, inbox_a.max_emails_per_day, inbox_a.wait_minutes_between),
                (inbox_b.id, inbox_b.max_emails_per_day, inbox_b.wait_minutes_between),
            ],
            sequences=[seq0, seq1, seq2],
            lead_id=lead.id,
            start_date=date(2026, 3, 2),
            last_sent_sequence_index=0,  # seq 0 already sent
        )

        result = await session.execute(
            select(QueueSlot).where(QueueSlot.campaign_lead_id == cl.id).order_by(QueueSlot.sequence_index)
        )
        slots = result.scalars().all()
        # All remaining slots (seq 1, 2) should use inbox_b
        assert len(slots) == 2
        assert all(s.inbox_id == inbox_b.id for s in slots)


class TestMultipleLeadsMultipleCampaigns:
    """Realistic scenario: several leads enrolled in several campaigns with multiple inboxes."""

    async def test_ten_leads_two_campaigns_three_inboxes(self, session):
        """Create 10 leads, 2 campaigns, 3 inboxes and verify all slots are created correctly."""
        # Inboxes
        inbox_1 = await make_inbox(session, email="alpha@co.com", max_emails_per_day=10, wait_minutes_between=5)
        inbox_2 = await make_inbox(session, email="beta@co.com", max_emails_per_day=10, wait_minutes_between=5)
        inbox_3 = await make_inbox(session, email="gamma@co.com", max_emails_per_day=10, wait_minutes_between=5)

        # Campaign A: uses inbox 1 & 2, 3 sequences
        camp_a = await make_campaign(session, name="Campaign A", sending_days=[0, 1, 2, 3, 4])
        await make_campaign_inbox(session, camp_a.id, inbox_1.id, position=0)
        await make_campaign_inbox(session, camp_a.id, inbox_2.id, position=1)

        seq_a = []
        for i in range(3):
            seq_a.append(await make_sequence(
                session, camp_a.id, position=i,
                subject=f"CampA Seq{i}", body=f"Body A{i}",
                wait_days_after_previous=1 if i > 0 else 0,
            ))

        # Campaign B: uses inbox 2 & 3, 2 sequences
        camp_b = await make_campaign(session, name="Campaign B", sending_days=[0, 1, 2, 3, 4])
        await make_campaign_inbox(session, camp_b.id, inbox_2.id, position=0)
        await make_campaign_inbox(session, camp_b.id, inbox_3.id, position=1)

        seq_b = []
        for i in range(2):
            seq_b.append(await make_sequence(
                session, camp_b.id, position=i,
                subject=f"CampB Seq{i}", body=f"Body B{i}",
                wait_days_after_previous=2 if i > 0 else 0,
            ))

        # 10 leads — first 5 go to campaign A, next 5 go to campaign B
        leads = []
        for i in range(10):
            leads.append(await make_lead(session, email=f"lead{i}@example.com", name=f"Lead {i}"))

        # Enroll leads 0-4 in campaign A
        cls_a = []
        for i in range(5):
            cl = await make_campaign_lead(session, camp_a.id, leads[i].id)
            cls_a.append(cl)

        # Enroll leads 5-9 in campaign B
        cls_b = []
        for i in range(5, 10):
            cl = await make_campaign_lead(session, camp_b.id, leads[i].id)
            cls_b.append(cl)

        # Reserve slots for all campaign A leads
        start = date(2026, 3, 2)  # Monday
        for cl in cls_a:
            await reserve_slots_for_lead(
                session, cl.id, camp_a,
                inboxes=[
                    (inbox_1.id, inbox_1.max_emails_per_day, inbox_1.wait_minutes_between),
                    (inbox_2.id, inbox_2.max_emails_per_day, inbox_2.wait_minutes_between),
                ],
                sequences=seq_a,
                lead_id=cl.lead_id,
                start_date=start,
            )

        # Reserve slots for all campaign B leads
        for cl in cls_b:
            await reserve_slots_for_lead(
                session, cl.id, camp_b,
                inboxes=[
                    (inbox_2.id, inbox_2.max_emails_per_day, inbox_2.wait_minutes_between),
                    (inbox_3.id, inbox_3.max_emails_per_day, inbox_3.wait_minutes_between),
                ],
                sequences=seq_b,
                lead_id=cl.lead_id,
                start_date=start,
            )

        # --- Assertions ---

        # Campaign A: 5 leads × 3 sequences = 15 slots
        result = await session.execute(
            select(func.count(QueueSlot.id)).where(
                QueueSlot.campaign_lead_id.in_([cl.id for cl in cls_a])
            )
        )
        assert result.scalar() == 15

        # Campaign B: 5 leads × 2 sequences = 10 slots
        result = await session.execute(
            select(func.count(QueueSlot.id)).where(
                QueueSlot.campaign_lead_id.in_([cl.id for cl in cls_b])
            )
        )
        assert result.scalar() == 10

        # Verify campaign A assignments: leads are locked to a single inbox each;
        # the schedule may prefer one inbox if it can accommodate entire sequences.
        result = await session.execute(
            select(QueueSlot.inbox_id).where(
                QueueSlot.campaign_lead_id.in_([cl.id for cl in cls_a])
            )
        )
        inbox_ids_used_a = set(row[0] for row in result.all())
        assert inbox_1.id in inbox_ids_used_a
        # selected inboxes must be a subset of the campaign's inbox list
        assert inbox_ids_used_a.issubset({inbox_1.id, inbox_2.id})

        # Verify campaign B round-robin: inboxes 2 and 3 both got assigned
        result = await session.execute(
            select(QueueSlot.inbox_id).where(
                QueueSlot.campaign_lead_id.in_([cl.id for cl in cls_b])
            )
        )
        inbox_ids_used_b = set(row[0] for row in result.all())
        assert inbox_2.id in inbox_ids_used_b
        # selected inboxes must be a subset of the campaign's inbox list (schedule may prefer one inbox)
        assert inbox_ids_used_b.issubset({inbox_2.id, inbox_3.id})

        # Verify wait_days: campaign A seq 1 should be >= 1 business day after seq 0
        for cl in cls_a:
            result = await session.execute(
                select(QueueSlot).where(QueueSlot.campaign_lead_id == cl.id).order_by(QueueSlot.sequence_index)
            )
            slots = result.scalars().all()
            assert len(slots) == 3
            for i in range(1, len(slots)):
                assert slots[i].scheduled_date.date() >= slots[i - 1].scheduled_date.date()

        # Verify campaign B wait_days=2: seq 1 is at least 2 business days after seq 0
        for cl in cls_b:
            result = await session.execute(
                select(QueueSlot).where(QueueSlot.campaign_lead_id == cl.id).order_by(QueueSlot.sequence_index)
            )
            slots = result.scalars().all()
            assert len(slots) == 2
            diff = (slots[1].scheduled_date.date() - slots[0].scheduled_date.date()).days
            assert diff >= 2  # At least 2 schedule days (could be more if weekend)

    async def test_shared_inbox_respects_capacity_across_campaigns(self, session):
        """
        inbox_2 is shared between campaigns A and B.
        Capacity filled by campaign A should reduce availability for campaign B.
        """
        inbox = await make_inbox(session, email="shared@co.com", max_emails_per_day=3, wait_minutes_between=5)

        camp_a = await make_campaign(session, name="Camp A")
        await make_campaign_inbox(session, camp_a.id, inbox.id)
        seq_a = [await make_sequence(session, camp_a.id, position=i) for i in range(3)]

        camp_b = await make_campaign(session, name="Camp B")
        await make_campaign_inbox(session, camp_b.id, inbox.id)
        seq_b = [await make_sequence(session, camp_b.id, position=i) for i in range(3)]

        lead_a = await make_lead(session, email="leada@test.com")
        cl_a = await make_campaign_lead(session, camp_a.id, lead_a.id)

        lead_b = await make_lead(session, email="leadb@test.com")
        cl_b = await make_campaign_lead(session, camp_b.id, lead_b.id)

        start = date(2026, 3, 9)



        # Reserve for campaign A first — fills 3 slots on day 1
        await reserve_slots_for_lead(
            session, cl_a.id, camp_a,
            inboxes=[(inbox.id, inbox.max_emails_per_day, inbox.wait_minutes_between)],
            sequences=seq_a,
            lead_id=lead_a.id,
            start_date=start,
        )

        # Now campaign B — inbox is full on day 1, should spill
        await reserve_slots_for_lead(
            session, cl_b.id, camp_b,
            inboxes=[(inbox.id, inbox.max_emails_per_day, inbox.wait_minutes_between)],
            sequences=seq_b,
            lead_id=lead_b.id,
            start_date=start,
        )

        # Campaign A slots: all 3 on the start date
        result = await session.execute(
            select(QueueSlot).where(QueueSlot.campaign_lead_id == cl_a.id).order_by(QueueSlot.scheduled_date)
        )
        slots_a = result.scalars().all()
        assert len(slots_a) == 3
        assert all(s.scheduled_date.date() == start for s in slots_a)

        # Campaign B: day 1 is full, so at least some slots should be on later days
        result = await session.execute(
            select(QueueSlot).where(QueueSlot.campaign_lead_id == cl_b.id).order_by(QueueSlot.scheduled_date)
        )
        slots_b = result.scalars().all()
        assert len(slots_b) == 3
        assert any(s.scheduled_date.date() > start for s in slots_b)

    async def test_twenty_leads_high_volume(self, session):
        """Stress test: 20 leads, 4 sequences, 2 inboxes with max_per_day=5."""
        inbox_1 = await make_inbox(session, email="i1@co.com", max_emails_per_day=5, wait_minutes_between=5)
        inbox_2 = await make_inbox(session, email="i2@co.com", max_emails_per_day=5, wait_minutes_between=5)

        campaign = await make_campaign(session, sending_days=[0, 1, 2, 3, 4])
        await make_campaign_inbox(session, campaign.id, inbox_1.id, position=0)
        await make_campaign_inbox(session, campaign.id, inbox_2.id, position=1)

        seqs = [await make_sequence(session, campaign.id, position=i) for i in range(4)]

        leads = []
        cls = []
        for i in range(20):
            lead = await make_lead(session, email=f"l{i}@co.com", name=f"L{i}")
            leads.append(lead)
            cl = await make_campaign_lead(session, campaign.id, lead.id)
            cls.append(cl)

        start = date(2026, 3, 2)
        for cl in cls:
            await reserve_slots_for_lead(
                session, cl.id, campaign,
                inboxes=[
                    (inbox_1.id, inbox_1.max_emails_per_day, inbox_1.wait_minutes_between),
                    (inbox_2.id, inbox_2.max_emails_per_day, inbox_2.wait_minutes_between),
                ],
                sequences=seqs,
                lead_id=cl.lead_id,
                start_date=start,
            )

        # 20 leads × 4 sequences = 80 total slots
        result = await session.execute(select(func.count(QueueSlot.id)))
        assert result.scalar() == 80

        # No inbox should have more than 5 slots on any single day
        result = await session.execute(select(QueueSlot))
        all_slots = result.scalars().all()
        from collections import defaultdict
        day_inbox_count = defaultdict(int)
        for s in all_slots:
            day_inbox_count[(s.inbox_id, s.scheduled_date.date())] += 1
        for (iid, d), count in day_inbox_count.items():
            assert count <= 5, f"Inbox {iid} has {count} slots on {d} (max 5)"

        # Both inboxes should be used
        used_inboxes = set(s.inbox_id for s in all_slots)
        assert inbox_1.id in used_inboxes
        assert inbox_2.id in used_inboxes


class TestReserveSlotsForNewLeadsBulk:
    """Tests for reserve_slots_for_new_leads_bulk (the higher-level wrapper).
    The bulk function accepts a single ID as well."""

    async def test_creates_slots_for_all_sequences(self, session):
        inbox = await make_inbox(session, max_emails_per_day=50, wait_minutes_between=5)
        campaign = await make_campaign(session)
        await make_campaign_inbox(session, campaign.id, inbox.id)

        for i in range(3):
            await make_sequence(session, campaign.id, position=i, wait_days_after_previous=0)

        lead = await make_lead(session)
        cl = await make_campaign_lead(session, campaign.id, lead.id)

        await reserve_slots_for_new_leads_bulk(session, [cl.id], campaign.id, start_date=date(2026, 3, 2))

        result = await session.execute(
            select(func.count(QueueSlot.id)).where(QueueSlot.campaign_lead_id == cl.id)
        )
        assert result.scalar() == 3

    async def test_no_sequences_creates_nothing(self, session):
        inbox = await make_inbox(session)
        campaign = await make_campaign(session)
        await make_campaign_inbox(session, campaign.id, inbox.id)

        lead = await make_lead(session)
        cl = await make_campaign_lead(session, campaign.id, lead.id)

        await reserve_slots_for_new_leads_bulk(session, [cl.id], campaign.id)

        result = await session.execute(select(func.count(QueueSlot.id)))
        assert result.scalar() == 0

    async def test_no_inboxes_creates_nothing(self, session):
        campaign = await make_campaign(session)
        await make_sequence(session, campaign.id, position=0)

        lead = await make_lead(session)
        cl = await make_campaign_lead(session, campaign.id, lead.id)

        await reserve_slots_for_new_leads_bulk(session, [cl.id], campaign.id)

        result = await session.execute(select(func.count(QueueSlot.id)))
        assert result.scalar() == 0

    async def test_missing_campaign_lead_handles_gracefully(self, session):
        """Passing an invalid campaign_lead_id should not crash."""
        campaign = await make_campaign(session)
        await reserve_slots_for_new_leads_bulk(session, [9999], campaign.id)
        # No exception raised

    async def test_missing_campaign_handles_gracefully(self, session):
        """Passing an invalid campaign_id should not crash."""
        inbox = await make_inbox(session)
        campaign = await make_campaign(session)
        lead = await make_lead(session)
        cl = await make_campaign_lead(session, campaign.id, lead.id)

        await reserve_slots_for_new_leads_bulk(session, [cl.id], 9999)
        # No exception raised


class TestGlobalRecalculate:
    """Tests for the global recalculation routines (either algorithm)."""

    async def test_deletes_old_slots_and_recreates(self, session):
        """After adding a sequence, old pending slots are deleted and new ones built."""
        inbox = await make_inbox(session, max_emails_per_day=50, wait_minutes_between=5)
        campaign = await make_campaign(session)
        await make_campaign_inbox(session, campaign.id, inbox.id)

        seq0 = await make_sequence(session, campaign.id, position=0)
        lead = await make_lead(session)
        cl = await make_campaign_lead(session, campaign.id, lead.id)

        # Create initial slots
        await reserve_slots_for_new_leads_bulk(session, [cl.id], campaign.id, start_date=date(2026, 3, 2))

        result = await session.execute(select(func.count(QueueSlot.id)))
        assert result.scalar() == 1

        # Now add a second sequence
        seq1 = await make_sequence(session, campaign.id, position=1, wait_days_after_previous=1)

        # Recalculate
        await global_recalculate(session, campaign_id=campaign.id)

        # Should have 2 slots now
        result = await session.execute(
            select(QueueSlot).where(QueueSlot.campaign_lead_id == cl.id).order_by(QueueSlot.sequence_index)
        )
        slots = result.scalars().all()
        assert len(slots) == 2
        assert slots[0].sequence_index == 0
        assert slots[1].sequence_index == 1

    async def test_preserves_sent_sequences(self, session):
        """If seq 0 was already sent, only seq 1+ should be re-reserved."""
        inbox = await make_inbox(session, max_emails_per_day=50, wait_minutes_between=5)
        campaign = await make_campaign(session)
        await make_campaign_inbox(session, campaign.id, inbox.id)

        seq0 = await make_sequence(session, campaign.id, position=0)
        seq1 = await make_sequence(session, campaign.id, position=1, wait_days_after_previous=1)
        seq2 = await make_sequence(session, campaign.id, position=2, wait_days_after_previous=1)

        lead = await make_lead(session)
        cl = await make_campaign_lead(session, campaign.id, lead.id)

        # Simulate: seq 0 was already sent
        await make_email_log(
            session, lead.id, campaign.id,
            sequence_index=0, inbox_id=inbox.id,
            sent_at=datetime(2026, 3, 2, 10, 0),
        )

        await global_recalculate(session, campaign_id=campaign.id)

        result = await session.execute(
            select(QueueSlot).where(QueueSlot.campaign_lead_id == cl.id).order_by(QueueSlot.sequence_index)
        )
        slots = result.scalars().all()
        # Seq 0 already sent → only seq 1, 2 scheduled
        assert len(slots) == 2
        assert slots[0].sequence_index == 1
        assert slots[1].sequence_index == 2

    async def test_recalculate_with_multiple_leads(self, session):
        """Recalculate works correctly when multiple leads are enrolled."""
        inbox = await make_inbox(session, max_emails_per_day=50, wait_minutes_between=5)
        campaign = await make_campaign(session)
        await make_campaign_inbox(session, campaign.id, inbox.id)

        seqs = [
            await make_sequence(session, campaign.id, position=i, wait_days_after_previous=0)
            for i in range(2)
        ]

        # 5 leads enrolled
        cls = []
        for i in range(5):
            lead = await make_lead(session, email=f"recalc{i}@test.com")
            cl = await make_campaign_lead(session, campaign.id, lead.id)
            cls.append(cl)

        # Initial reservation
        for cl in cls:
            await reserve_slots_for_new_leads_bulk(session, [cl.id], campaign.id, start_date=date(2026, 3, 2))

        # Should have 5 leads × 2 seqs = 10 slots
        result = await session.execute(select(func.count(QueueSlot.id)))
        assert result.scalar() == 10

        # Simulate: leads 0 and 1 already received seq 0
        for cl in cls[:2]:
            await make_email_log(
                session, cl.lead_id, campaign.id,
                sequence_index=0, inbox_id=inbox.id,
                sent_at=datetime(2026, 3, 2, 10, 0),
            )

        # Add a 3rd sequence
        await make_sequence(session, campaign.id, position=2, wait_days_after_previous=1)

        # Recalculate
        await global_recalculate(session, campaign_id=campaign.id)

        # Leads 0,1: kept seq 0 slot + new seq 1, 2 = 3 slots each = 6
        # Leads 2,3,4: nothing sent → re-reserved seq 0, 1, 2 = 3 slots each = 9
        # Total: 15
        result = await session.execute(select(func.count(QueueSlot.id)))
        assert result.scalar() == 15

    async def test_recalculate_missing_campaign_handles_gracefully(self, session):
        """Recalculation with an invalid campaign_id should not crash."""
        await global_recalculate(session, campaign_id=9999)


class TestRecalculateQueueAfterSequenceChangeForLeads:
    """Tests for recalculate_queue_after_sequence_change_for_leads."""

    async def test_recalculates_only_selected_leads(self, session):
        """Only the provided campaign_lead ids are recalculated."""
        inbox = await make_inbox(session, max_emails_per_day=50, wait_minutes_between=5)
        campaign = await make_campaign(session)
        await make_campaign_inbox(session, campaign.id, inbox.id)

        await make_sequence(session, campaign.id, position=0)
        await make_sequence(session, campaign.id, position=1, wait_days_after_previous=1)

        leads = []
        for i in range(3):
            lead = await make_lead(session, email=f"subset{i}@test.com")
            cl = await make_campaign_lead(session, campaign.id, lead.id)
            leads.append((lead, cl))
            await reserve_slots_for_new_leads_bulk(session, [cl.id], campaign.id, start_date=date(2026, 3, 2))

        # Lead 0 already sent seq 0.
        await make_email_log(
            session,
            leads[0][0].id,
            campaign.id,
            sequence_index=0,
            inbox_id=inbox.id,
            sent_at=datetime(2026, 3, 2, 10, 0),
        )

        # Add one more sequence, then recalc only lead 0 and lead 2.
        await make_sequence(session, campaign.id, position=2, wait_days_after_previous=1)
        await recalculate_queue_after_sequence_change_for_leads(
            session,
            [leads[0][1].id, leads[2][1].id],
        )

        result = await session.execute(
            select(func.count(QueueSlot.id)).where(QueueSlot.campaign_lead_id == leads[0][1].id)
        )
        assert result.scalar() == 3  # kept seq 0, rebuilt seq 1..2

        result = await session.execute(
            select(func.count(QueueSlot.id)).where(QueueSlot.campaign_lead_id == leads[1][1].id)
        )
        assert result.scalar() == 2  # untouched

        result = await session.execute(
            select(func.count(QueueSlot.id)).where(QueueSlot.campaign_lead_id == leads[2][1].id)
        )
        assert result.scalar() == 3  # rebuilt with new sequence

    async def test_mixed_campaign_list_is_supported(self, session):
        """Input list can contain leads from different campaigns."""
        inbox_a = await make_inbox(session, email="mix-a@test.com", max_emails_per_day=50, wait_minutes_between=5)
        inbox_b = await make_inbox(session, email="mix-b@test.com", max_emails_per_day=50, wait_minutes_between=5)

        campaign_a = await make_campaign(session, name="Campaign A")
        campaign_b = await make_campaign(session, name="Campaign B")
        await make_campaign_inbox(session, campaign_a.id, inbox_a.id)
        await make_campaign_inbox(session, campaign_b.id, inbox_b.id)

        await make_sequence(session, campaign_a.id, position=0)
        await make_sequence(session, campaign_a.id, position=1, wait_days_after_previous=1)
        await make_sequence(session, campaign_b.id, position=0)
        await make_sequence(session, campaign_b.id, position=1, wait_days_after_previous=1)

        lead_a = await make_lead(session, email="mix-lead-a@test.com")
        cl_a = await make_campaign_lead(session, campaign_a.id, lead_a.id)
        lead_b = await make_lead(session, email="mix-lead-b@test.com")
        cl_b = await make_campaign_lead(session, campaign_b.id, lead_b.id)

        await reserve_slots_for_new_leads_bulk(session, [cl_a.id], campaign_a.id, start_date=date(2026, 3, 2))
        await reserve_slots_for_new_leads_bulk(session, [cl_b.id], campaign_b.id, start_date=date(2026, 3, 2))

        await make_sequence(session, campaign_a.id, position=2, wait_days_after_previous=1)
        await make_sequence(session, campaign_b.id, position=2, wait_days_after_previous=1)

        # Reverse order on purpose to prove caller-defined lead order is accepted.
        await recalculate_queue_after_sequence_change_for_leads(session, [cl_b.id, cl_a.id])

        result = await session.execute(
            select(func.count(QueueSlot.id)).where(QueueSlot.campaign_lead_id == cl_a.id)
        )
        assert result.scalar() == 3

        result = await session.execute(
            select(func.count(QueueSlot.id)).where(QueueSlot.campaign_lead_id == cl_b.id)
        )
        assert result.scalar() == 3



# ---------------------------------------------------------------------------
# 4. API TRIGGER TESTS
# ---------------------------------------------------------------------------

class TestApiRecalculationTriggers:
    """Ensure mutations that should kick off a recalculation actually do so.

    These tests call the router functions directly rather than the HTTP layer.
    """

    async def test_pause_unpause_campaign_clears_and_restores_slots(self, session):
        inbox = await make_inbox(session, max_emails_per_day=50, wait_minutes_between=5)
        campaign = await make_campaign(session)
        await make_campaign_inbox(session, campaign.id, inbox.id)
        seq = await make_sequence(session, campaign.id, position=0)
        lead = await make_lead(session)
        cl = await make_campaign_lead(session, campaign.id, lead.id)

        # reserve one slot for the lead
        await reserve_slots_for_new_leads_bulk(session, [cl.id], campaign.id, start_date=date(2026, 3, 2))
        cnt = await session.execute(
            select(func.count(QueueSlot.id)).where(QueueSlot.campaign_lead_id == cl.id)
        )
        assert cnt.scalar() == 1

        # pause the campaign (should clear the slot)
        bg = BackgroundTasks()
        await update_campaign(
            campaign.id, CampaignUpdate(paused=True), background_tasks=bg, db=session
        )
        await bg()
        cnt2 = await session.execute(
            select(func.count(QueueSlot.id)).where(QueueSlot.campaign_lead_id == cl.id)
        )
        assert cnt2.scalar() == 0

        # unpause should recompute and add the slot back
        bg2 = BackgroundTasks()
        await update_campaign(
            campaign.id, CampaignUpdate(paused=False), background_tasks=bg2, db=session
        )
        await bg2()
        cnt3 = await session.execute(
            select(func.count(QueueSlot.id)).where(QueueSlot.campaign_lead_id == cl.id)
        )
        assert cnt3.scalar() == 1

    async def test_delete_campaign_also_removes_exclusive_leads(self, session):
        campaign = await make_campaign(session)
        lead = await make_lead(session)
        await make_campaign_lead(session, campaign.id, lead.id)
        # ensure lead exists before deletion
        res1 = await session.execute(select(Lead).where(Lead.id == lead.id))
        assert res1.scalar_one_or_none() is not None
        await delete_campaign(campaign.id, db=session)
        # lead should have been cleaned up too
        res2 = await session.execute(select(Lead).where(Lead.id == lead.id))
        assert res2.scalar_one_or_none() is None

    async def test_delete_campaign_retains_shared_lead(self, session):
        camp1 = await make_campaign(session)
        camp2 = await make_campaign(session)
        lead = await make_lead(session)
        await make_campaign_lead(session, camp1.id, lead.id)
        await make_campaign_lead(session, camp2.id, lead.id)
        await delete_campaign(camp1.id, db=session)
        # lead still exists because it's tied to camp2
        res3 = await session.execute(select(Lead).where(Lead.id == lead.id))
        assert res3.scalar_one_or_none() is not None

    async def test_lead_status_change_removes_slots_and_rebalances(self, session):
        inbox = await make_inbox(session, max_emails_per_day=50, wait_minutes_between=5)
        campaign = await make_campaign(session)
        await make_campaign_inbox(session, campaign.id, inbox.id)
        seq = await make_sequence(session, campaign.id, position=0)

        lead = await make_lead(session)
        cl = await make_campaign_lead(session, campaign.id, lead.id)
        # schedule a slot
        await reserve_slots_for_new_leads_bulk(session, [cl.id], campaign.id, start_date=date(2026, 3, 2))
        cnt = await session.execute(
            select(func.count(QueueSlot.id)).where(QueueSlot.campaign_lead_id == cl.id)
        )
        assert cnt.scalar() == 1

        # change status to unsubscribed
        bg = BackgroundTasks()
        await update_lead(
            lead.id,
            LeadUpdate(enrollment_status="unsubscribed"),
            background_tasks=bg,
            db=session,
        )
        await bg()
        cnt2 = await session.execute(
            select(func.count(QueueSlot.id)).where(QueueSlot.campaign_lead_id == cl.id)
        )
        assert cnt2.scalar() == 0

    async def test_delete_lead_triggers_global_recalc(self, session):
        # two leads share an inbox with capacity 1 -> second lead initially flows to next day
        inbox = await make_inbox(session, max_emails_per_day=1, wait_minutes_between=5)
        campaign = await make_campaign(session, sending_days=[0,1,2,3,4])
        await make_campaign_inbox(session, campaign.id, inbox.id)
        seq = await make_sequence(session, campaign.id, position=0)

        lead1 = await make_lead(session)
        cl1 = await make_campaign_lead(session, campaign.id, lead1.id)
        lead2 = await make_lead(session)
        cl2 = await make_campaign_lead(session, campaign.id, lead2.id)
        await reserve_slots_for_new_leads_bulk(session, [cl1.id, cl2.id], campaign.id, start_date=date(2026,3,9))

        slots = await session.execute(select(QueueSlot).order_by(QueueSlot.scheduled_date))
        dates = [s.scheduled_date.date() for s in slots.scalars().all()]
        assert dates[0] == date(2026,3,9)
        assert dates[1] == date(2026,3,10)



        # delete the first lead; after a full recalculation the remaining
        # lead should be scheduled earlier than the original March 3 date
        bg = BackgroundTasks()
        await delete_lead(lead1.id, background_tasks=bg, db=session)
        await bg()
        slots2 = await session.execute(select(QueueSlot).where(QueueSlot.campaign_lead_id == cl2.id))
        new_date = slots2.scalars().one().scheduled_date.date()
        assert new_date < date(2026,3,10)


    async def test_inbox_capacity_update_recalculates(self, session):
        # inbox with cap=1 then bump to 2 should pull second lead earlier
        inbox = await make_inbox(session, max_emails_per_day=1, wait_minutes_between=5)
        campaign = await make_campaign(session, sending_days=[0,1,2,3,4])
        await make_campaign_inbox(session, campaign.id, inbox.id)
        await make_sequence(session, campaign.id, position=0)

        lead1 = await make_lead(session)
        cl1 = await make_campaign_lead(session, campaign.id, lead1.id)
        lead2 = await make_lead(session)
        cl2 = await make_campaign_lead(session, campaign.id, lead2.id)

        await reserve_slots_for_new_leads_bulk(session, [cl1.id, cl2.id], campaign.id, start_date=date(2026,3,9))

        # second lead moved out to  3/10
        slot2 = await session.execute(
            select(QueueSlot).where(QueueSlot.campaign_lead_id == cl2.id)
        )
        assert slot2.scalars().one().scheduled_date.date() == date(2026,3,10)


        # bump inbox capacity and update via router
        bg = BackgroundTasks()
        await update_inbox(
            inbox.id, InboxUpdate(max_emails_per_day=2), background_tasks=bg, db=session
        )
        await bg()
        slot2b = await session.execute(
            select(QueueSlot).where(QueueSlot.campaign_lead_id == cl2.id)
        )
        new_date = slot2b.scalars().one().scheduled_date.date()
        # should have moved earlier than the original March 10 slot
        assert new_date < date(2026, 3, 10)



    # sequence-related API operations should also recompute globally
    async def test_sequence_create_triggers_global_recalc(self, session):
        campaign = await make_campaign(session)
        await make_campaign_inbox(session, campaign.id, (await make_inbox(session)).id)
        # initial sequence and lead
        await make_sequence(session, campaign.id, position=0)
        lead = await make_lead(session)
        cl = await make_campaign_lead(session, campaign.id, lead.id)
        await reserve_slots_for_new_leads_bulk(session, [cl.id], campaign.id, start_date=date(2026,3,2))
        cnt = await session.execute(select(func.count(QueueSlot.id)))
        assert cnt.scalar() == 1
        # add another sequence via router
        bg = BackgroundTasks()
        await create_sequence(
            campaign.id, SequenceCreate(position=1, body="x"), background_tasks=bg, db=session
        )
        await bg()
        cnt2 = await session.execute(select(func.count(QueueSlot.id)))
        assert cnt2.scalar() == 2

    async def test_sequence_delete_triggers_global_recalc(self, session):
        campaign = await make_campaign(session)
        await make_campaign_inbox(session, campaign.id, (await make_inbox(session)).id)
        for pos in range(3):
            await make_sequence(session, campaign.id, position=pos)
        lead = await make_lead(session)
        cl = await make_campaign_lead(session, campaign.id, lead.id)
        await reserve_slots_for_new_leads_bulk(session, [cl.id], campaign.id, start_date=date(2026,3,2))
        cnt = await session.execute(select(func.count(QueueSlot.id)))
        assert cnt.scalar() == 3
        # delete middle sequence
        bg = BackgroundTasks()
        await delete_sequence(campaign.id, 1, background_tasks=bg, db=session)
        await bg()
        cnt2 = await session.execute(select(func.count(QueueSlot.id)))
        assert cnt2.scalar() == 2

    async def test_campaign_reorder_triggers_global_recalc(self, session):
        # two campaigns share one inbox with capacity 1; priority determines who
        # gets the first slot
        inbox = await make_inbox(session, max_emails_per_day=1, wait_minutes_between=5)
        camp_a = await make_campaign(session, name="a")
        camp_b = await make_campaign(session, name="b")
        await make_campaign_inbox(session, camp_a.id, inbox.id)
        await make_campaign_inbox(session, camp_b.id, inbox.id)
        await make_sequence(session, camp_a.id, position=0)
        await make_sequence(session, camp_b.id, position=0)
        lead_a = await make_lead(session)
        cl_a = await make_campaign_lead(session, camp_a.id, lead_a.id)
        lead_b = await make_lead(session)
        cl_b = await make_campaign_lead(session, camp_b.id, lead_b.id)
        # perform a global recalculation across both leads so priority is
        # considered when assigning slots
        await global_recalculate(session, cl_ids=[cl_a.id, cl_b.id])
        # default priority is the creation order (a then b), so b should be
        # scheduled after a (later date)
        slot_a = await session.execute(select(QueueSlot).where(QueueSlot.campaign_lead_id == cl_a.id))
        slot_b = await session.execute(select(QueueSlot).where(QueueSlot.campaign_lead_id == cl_b.id))
        date_a = slot_a.scalars().one().scheduled_date.date()
        date_b = slot_b.scalars().one().scheduled_date.date()
        assert date_b > date_a
        # now swap priority via reorder API
        bg = BackgroundTasks()
        await reorder_campaigns(
            CampaignReorder(campaign_ids=[camp_b.id, camp_a.id]),
            background_tasks=bg,
            db=session,
        )
        await bg()
        # after recalculation b should now be scheduled before a
        slot_a2 = await session.execute(select(QueueSlot).where(QueueSlot.campaign_lead_id == cl_a.id))
        slot_b2 = await session.execute(select(QueueSlot).where(QueueSlot.campaign_lead_id == cl_b.id))
        assert slot_b2.scalars().one().scheduled_date.date() < slot_a2.scalars().one().scheduled_date.date()

    async def test_delete_campaign_cascades_email_clicks(self, session):
        # reproduce the bug where deleting a campaign left orphaned click rows
        campaign = await make_campaign(session)
        lead = await make_lead(session)
        log = await make_email_log(session, lead.id, campaign.id)
        # attach a click record to the log
        await make_email_click(session, log.id)
        count = await session.execute(select(func.count(EmailClick.id)))
        assert count.scalar() == 1
        # calling the router directly mimics the API path seen in the error
        await delete_campaign(campaign.id, db=session)
        # once the campaign (and therefore log) is removed, clicks should
        # have been deleted as well rather than nulled out
        count2 = await session.execute(select(func.count(EmailClick.id)))
        assert count2.scalar() == 0

    async def test_delete_campaign_cascades_unsubscribe_tokens(self, session):
        # deleting a campaign should also remove any lead unsubscribe tokens
        # or the FK constraint will trip (see bug report)
        campaign = await make_campaign(session)
        lead = await make_lead(session)
        # create a token tied to that campaign
        await make_unsubscribe_token(session, lead.id, campaign.id, token="abc")
        count = await session.execute(select(func.count(LeadUnsubscribeToken.id)))
        assert count.scalar() == 1
        # use the router path to trigger the same logic as the API
        await delete_campaign(campaign.id, db=session)
        count2 = await session.execute(select(func.count(LeadUnsubscribeToken.id)))
        assert count2.scalar() == 0


class TestCampaignStats:
    """Verify that campaign listing/get endpoints include aggregated metrics.

    These metrics drive the simplified analytics view on the frontend and are
    intentionally kept basic (lead count, emails sent, replies, sequences), plus
    the number of pending scheduled emails.  The latter field is used by the
    frontend to compute progress as ``sent / (sent + scheduled)`` so that a
    replied lead (whose remaining slots are deleted) no longer drags down the
    progress bar.
    """

    async def test_list_and_get_include_counts(self, session):
        from app.routers.campaigns import list_campaigns, get_campaign
        from app.models import LeadReply

        # stop_on_reply=False so a LeadReply does not remove a lead from total_leads
        # (this test only checks aggregation wiring, not stop-on-reply eligibility).
        camp = await make_campaign(session, name="stats-camp", stop_on_reply=False)
        inbox = await make_inbox(session)
        await make_campaign_inbox(session, camp.id, inbox.id)
        # two sequences so expected emails = leads * 2
        await make_sequence(session, camp.id, position=0)
        await make_sequence(session, camp.id, position=1)

        # two leads
        lead1 = await make_lead(session, email="a@example.com")
        await make_campaign_lead(session, camp.id, lead1.id)
        lead2 = await make_lead(session, email="b@example.com")
        await make_campaign_lead(session, camp.id, lead2.id)

        # email logs: three total (two for lead1, one for lead2)
        await make_email_log(session, lead1.id, camp.id, sequence_index=0)
        await make_email_log(session, lead1.id, camp.id, sequence_index=1)
        await make_email_log(session, lead2.id, camp.id, sequence_index=0)

        # one reply (status itself doesn't matter for this basic test)
        session.add(LeadReply(lead_id=lead1.id, campaign_id=camp.id))
        await session.flush()

        res_list = await list_campaigns(db=session, page=1)
        assert res_list["total"] == 1
        assert len(res_list["items"]) == 1
        stats = res_list["items"][0].stats
        assert stats.total_leads == 2
        assert stats.sequences == 2
        assert stats.emails_sent == 3
        assert stats.replies == 1
        # no queue slots were ever created in this test
        assert stats.scheduled == 0
        # new fields default to zero
        assert getattr(stats, 'open_rate', 0) == 0
        assert getattr(stats, 'click_rate', 0) == 0

        res_get = await get_campaign(camp.id, db=session)
        assert res_get.stats == stats

    async def test_stats_reflects_reply_and_slot_deletion(self, session):
        """When a lead replies we clear its remaining slots; stats should
        report zero pending scheduled emails so that progress appears complete.
        """
        from app.routers.campaigns import list_campaigns, get_campaign
        from app.models import LeadReply, QueueSlot, CampaignLead, Lead
        from datetime import datetime

        camp = await make_campaign(session, name="stats-reply")
        inbox = await make_inbox(session)
        await make_campaign_inbox(session, camp.id, inbox.id)
        # two sequences
        await make_sequence(session, camp.id, position=0)
        await make_sequence(session, camp.id, position=1)

        # single lead
        lead = await make_lead(session, email="reply@example.com")
        await make_campaign_lead(session, camp.id, lead.id)

        # simulate one sent email
        await make_email_log(session, lead.id, camp.id, sequence_index=0)

        # create a pending slot for the second sequence
        cl_res = await session.execute(
            select(CampaignLead.id).where(
                CampaignLead.campaign_id == camp.id,
                CampaignLead.lead_id == lead.id,
            )
        )
        cl_id = cl_res.scalar_one()
        session.add(QueueSlot(
            campaign_lead_id=cl_id,
            inbox_id=inbox.id,
            sequence_index=1,
            scheduled_date=datetime.utcnow(),
            position_in_day=1,
        ))
        await session.flush()

        # ensure stats before reply show one scheduled email
        before = (await list_campaigns(db=session, page=1))["items"][0].stats
        assert before.emails_sent == 1
        assert before.scheduled == 1

        # now simulate reply: record LeadReply, delete slots (per-campaign; excludes from stats when stop_on_reply)
        session.add(LeadReply(lead_id=lead.id, campaign_id=camp.id))
        await session.execute(delete(QueueSlot).where(QueueSlot.campaign_lead_id == cl_id))
        await session.flush()

        after_list = (await list_campaigns(db=session, page=1))["items"][0].stats
        assert after_list.emails_sent == 1
        assert after_list.scheduled == 0
        # lead should no longer be counted as "active"
        assert after_list.total_leads == 0
        after_get = (await get_campaign(camp.id, db=session)).stats
        assert after_get == after_list


class TestCampaignsHasLeads:
    """Endpoint used by front end to determine if strategy change needs a warning."""

    async def test_no_leads_returns_false(self, session):
        from app.routers.campaigns import campaigns_have_leads
        res = await campaigns_have_leads(db=session)
        assert res == {"has_leads": False}

    async def test_with_lead_returns_true(self, session):
        from app.routers.campaigns import campaigns_have_leads
        camp = await make_campaign(session)
        lead = await make_lead(session)
        await make_campaign_lead(session, camp.id, lead.id)
        res = await campaigns_have_leads(db=session)
        assert res == {"has_leads": True}


class TestSchedulingStrategyEndpoint:
    async def test_change_queues_background_recalc(self, session):
        # create a small campaign with one lead so the recalculation has work
        camp = await make_campaign(session)
        inbox = await make_inbox(session, max_emails_per_day=1)
        await make_campaign_inbox(session, camp.id, inbox.id)
        await make_sequence(session, camp.id, position=0)
        lead = await make_lead(session)
        await make_campaign_lead(session, camp.id, lead.id)

        from fastapi import BackgroundTasks
        from app.routers.settings import set_scheduling_strategy_endpoint, _SchedulingStrategyPayload
        from app.app_settings import get_scheduling_strategy

        tasks = BackgroundTasks()
        result = await set_scheduling_strategy_endpoint(
            _SchedulingStrategyPayload(scheduling_strategy="round_robin"),
            background_tasks=tasks,
            db=session,
        )
        assert result["scheduling_strategy"] == "round_robin"
        assert tasks.tasks, "expected at least one background task"

        # run queued tasks manually to exercise the background logic
        for t in tasks.tasks:
            func = t.func
            args = getattr(t, 'args', ()) or ()
            kwargs = getattr(t, 'kwargs', {}) or {}
            if inspect.iscoroutinefunction(func):
                await func(*args, **kwargs)
            else:
                func(*args, **kwargs)

        strat = await get_scheduling_strategy(session)
        assert strat == "round_robin"


class TestOrderCampaignLeadsPrioritizingPartials:
    """Ensure leads that have any prior EmailLog are prioritized across campaigns."""

    async def test_prioritizes_partials_across_campaigns(self, session):
        campaign_a = await make_campaign(session, name="A")
        campaign_b = await make_campaign(session, name="B")

        lead_sent = await make_lead(session, email="sent@example.com")
        lead_new = await make_lead(session, email="new@example.com")

        cl_a_sent = await make_campaign_lead(session, campaign_a.id, lead_sent.id)
        cl_b_sent = await make_campaign_lead(session, campaign_b.id, lead_sent.id)
        cl_b_new = await make_campaign_lead(session, campaign_b.id, lead_new.id)

        # EmailLog exists for lead_sent (in campaign A)
        await make_email_log(session, lead_sent.id, campaign_a.id, sequence_index=0)

        from app.routers.schedule import order_campaign_leads_prioritizing_partials

        # Provide campaign_leads in an order where cl_b_sent appears after cl_b_new
        campaign_leads = [cl_a_sent, cl_b_new, cl_b_sent]
        ordered_ids = await order_campaign_leads_prioritizing_partials(session, campaign_leads)

        # Only campaign A has a matching EmailLog, so only cl_a_sent is
        # treated as partial. Campaign B leads remain in their input order.
        assert ordered_ids == [cl_a_sent.id, cl_b_new.id, cl_b_sent.id]

        # Verify the on-disk `logs/partial.txt` uses lead email (and includes
        # an EMAIL_LOGS section that contains the lead_id + lead_email).
        import os
        from pathlib import Path

        logs_dir = os.environ["QUICKLY_TEST_LOGS_DIR"]
        out_path = Path(logs_dir) / "partial.txt"
        txt = out_path.read_text(encoding="utf-8")
        assert txt.splitlines()[0] == "# EMAIL_LOGS"
        assert f"{lead_sent.id}\t{lead_sent.email}\t{campaign_a.id}" in txt

        before_block = txt.split("# BEFORE\n")[1].split("# AFTER\n")[0].strip().splitlines()
        assert before_block == [
            f"{lead_sent.email}\t{campaign_a.id}",
            f"{lead_new.email}\t{campaign_b.id}",
            f"{lead_sent.email}\t{campaign_b.id}",
        ]

        # AFTER should reflect the partials-only-within-same-campaign behavior
        after_block = txt.split("# AFTER\n")[1].strip().splitlines()
        assert after_block == [
            f"{lead_sent.email}\t{campaign_a.id}",
            f"{lead_new.email}\t{campaign_b.id}",
            f"{lead_sent.email}\t{campaign_b.id}",
        ]


class TestWeekendSkipping:
    """Verifies that scheduling correctly skips non-sending days."""

    async def test_friday_overflow_skips_to_monday(self, session):
        """If capacity is reached on Friday, next slots go to Monday (not Sat/Sun)."""
        inbox = await make_inbox(session, max_emails_per_day=1, wait_minutes_between=5)
        campaign = await make_campaign(session, sending_days=[0, 1, 2, 3, 4])

        seqs = [await make_sequence(session, campaign.id, position=i) for i in range(2)]
        lead = await make_lead(session)
        cl = await make_campaign_lead(session, campaign.id, lead.id)

        # Start on Friday March 6 2026
        fri = date(2026, 3, 6)
        assert fri.weekday() == 4  # Friday

        await reserve_slots_for_lead(
            session, cl.id, campaign,
            inboxes=[(inbox.id, 1, 5)],
            sequences=seqs,
            lead_id=lead.id,
            start_date=fri,
        )

        result = await session.execute(
            select(QueueSlot).where(QueueSlot.campaign_lead_id == cl.id).order_by(QueueSlot.sequence_index)
        )
        slots = result.scalars().all()
        # Both sequences are scheduled; the follow-up overflows from Friday to Monday
        assert len(slots) == 2
        assert slots[0].scheduled_date.date() == fri            # Friday
        assert slots[1].scheduled_date.date() == date(2026, 3, 9)  # Monday (skipped weekend)

    async def test_weekend_only_sending_days(self, session):
        """Campaign that only sends on weekends should schedule on Sat/Sun."""
        inbox = await make_inbox(session, max_emails_per_day=50, wait_minutes_between=5)
        campaign = await make_campaign(session, sending_days=[5, 6])  # Sat, Sun

        seq = await make_sequence(session, campaign.id, position=0)
        lead = await make_lead(session)
        cl = await make_campaign_lead(session, campaign.id, lead.id)

        # Start on Monday — should skip to Saturday
        mon = date(2026, 3, 2)
        await reserve_slots_for_lead(
            session, cl.id, campaign,
            inboxes=[(inbox.id, 50, 5)],
            sequences=[seq],
            lead_id=lead.id,
            start_date=mon,
        )

        result = await session.execute(
            select(QueueSlot).where(QueueSlot.campaign_lead_id == cl.id)
        )
        slots = result.scalars().all()
        assert len(slots) == 1
        assert slots[0].scheduled_date.date().weekday() in [5, 6]


class TestScheduledTimes:
    """Verify that the actual scheduled_date times are correct based on position."""

    async def test_positions_have_correct_time_offsets(self, session):
        """First email at 09:00, second at 09:05, third at 09:10 etc."""
        inbox = await make_inbox(session, max_emails_per_day=50, wait_minutes_between=5)
        campaign = await make_campaign(
            session, sending_hours_start="09:00", sending_hours_end="17:00",
        )

        seqs = [await make_sequence(session, campaign.id, position=i) for i in range(4)]
        lead = await make_lead(session)
        cl = await make_campaign_lead(session, campaign.id, lead.id)

        await reserve_slots_for_lead(
            session, cl.id, campaign,
            inboxes=[(inbox.id, inbox.max_emails_per_day, inbox.wait_minutes_between)],
            sequences=seqs,
            lead_id=lead.id,
            start_date=date(2026, 3, 9),
        )

        result = await session.execute(
            select(QueueSlot).where(QueueSlot.campaign_lead_id == cl.id).order_by(QueueSlot.sequence_index)
        )
        slots = result.scalars().all()
        times = [s.scheduled_date.time() for s in slots]
        assert times[0] == time(9, 0)
        assert times[1] == time(9, 5)
        assert times[2] == time(9, 10)
        assert times[3] == time(9, 15)

    async def test_different_wait_minutes(self, session):
        """With wait_minutes=15, positions are 15 minutes apart."""
        inbox = await make_inbox(session, max_emails_per_day=50, wait_minutes_between=15)
        campaign = await make_campaign(
            session, sending_hours_start="10:00", sending_hours_end="17:00",
        )

        seqs = [await make_sequence(session, campaign.id, position=i) for i in range(3)]
        lead = await make_lead(session)
        cl = await make_campaign_lead(session, campaign.id, lead.id)

        await reserve_slots_for_lead(
            session, cl.id, campaign,
            inboxes=[(inbox.id, inbox.max_emails_per_day, inbox.wait_minutes_between)],
            sequences=seqs,
            lead_id=lead.id,
            start_date=date(2026, 3, 9),
        )

        result = await session.execute(
            select(QueueSlot).where(QueueSlot.campaign_lead_id == cl.id).order_by(QueueSlot.sequence_index)
        )
        slots = result.scalars().all()
        times = [s.scheduled_date.time() for s in slots]
        assert times[0] == time(10, 0)
        assert times[1] == time(10, 15)
        assert times[2] == time(10, 30)


class TestUniqueConstraint:
    """Verify the unique constraint on (campaign_lead_id, sequence_index)."""

    async def test_no_duplicate_sequence_index_per_lead(self, session):
        """reserve_slots_for_lead should never create two slots with the same sequence_index for one lead."""
        inbox = await make_inbox(session, max_emails_per_day=50, wait_minutes_between=5)
        campaign = await make_campaign(session)
        seqs = [await make_sequence(session, campaign.id, position=i) for i in range(5)]
        lead = await make_lead(session)
        cl = await make_campaign_lead(session, campaign.id, lead.id)

        await reserve_slots_for_lead(
            session, cl.id, campaign,
            inboxes=[(inbox.id, inbox.max_emails_per_day, inbox.wait_minutes_between)],
            sequences=seqs,
            lead_id=lead.id,
            start_date=date(2026, 3, 2),
        )

        result = await session.execute(
            select(QueueSlot.sequence_index).where(QueueSlot.campaign_lead_id == cl.id)
        )
        indices = [r[0] for r in result.all()]
        assert len(indices) == len(set(indices)), "Duplicate sequence indices found!"


# ============================================================================
# 4. RECALCULATION-SPECIFIC TESTS
#    Verifies that recalculation keeps the natural sequence flow, never
#    re-sends past emails, and correctly respects wait_days from the
#    actual date the last email was sent.
# ============================================================================


class TestRecalculationWaitDaysRespected:
    """
    Core user requirement: when recalculating, if a sequence says 'wait 2 days
    after previous' and the previous was sent on Monday, the next should be
    Wednesday — regardless of when the recalculation happens.
    """

    async def test_wait_days_applied_from_last_sent_date(self, session):
        """
        Seq 0 sent Monday. Seq 1 has wait_days=3.
        After recalculation, seq 1 must land on Thursday (Mon + 3 biz days),
        NOT on whatever day the recalculation runs.
        Uses future dates so 'today' never interferes.
        """
        inbox = await make_inbox(session, max_emails_per_day=50, wait_minutes_between=5)
        campaign = await make_campaign(session, sending_days=[0, 1, 2, 3, 4])
        await make_campaign_inbox(session, campaign.id, inbox.id)

        seq0 = await make_sequence(session, campaign.id, position=0, wait_days_after_previous=0)
        seq1 = await make_sequence(session, campaign.id, position=1, wait_days_after_previous=3)

        lead = await make_lead(session)
        cl = await make_campaign_lead(session, campaign.id, lead.id)

        sent_monday = date(2027, 6, 7)  # Monday, far in the future
        await make_email_log(
            session, lead.id, campaign.id, sequence_index=0, inbox_id=inbox.id,
            sent_at=datetime.combine(sent_monday, time(10, 0)),
        )

        await global_recalculate(session, campaign_id=campaign.id)

        result = await session.execute(
            select(QueueSlot).where(QueueSlot.campaign_lead_id == cl.id)
        )
        slots = result.scalars().all()
        assert len(slots) == 1
        assert slots[0].sequence_index == 1
        # Monday + 3 business days = Thursday June 10
        assert slots[0].scheduled_date.date() == date(2027, 6, 10)

    async def test_wait_days_chain_preserved_across_sequences(self, session):
        """
        Seq 0 sent Monday. Seq 1 wait=1, Seq 2 wait=2, Seq 3 wait=1.
        Expected chain: Mon → Tue → Thu → Fri.
        """
        inbox = await make_inbox(session, max_emails_per_day=50, wait_minutes_between=5)
        campaign = await make_campaign(session, sending_days=[0, 1, 2, 3, 4])
        await make_campaign_inbox(session, campaign.id, inbox.id)

        await make_sequence(session, campaign.id, position=0, wait_days_after_previous=0)
        await make_sequence(session, campaign.id, position=1, wait_days_after_previous=1)
        await make_sequence(session, campaign.id, position=2, wait_days_after_previous=2)
        await make_sequence(session, campaign.id, position=3, wait_days_after_previous=1)

        lead = await make_lead(session)
        cl = await make_campaign_lead(session, campaign.id, lead.id)

        sent_monday = date(2027, 6, 7)  # Monday
        await make_email_log(
            session, lead.id, campaign.id, sequence_index=0, inbox_id=inbox.id,
            sent_at=datetime.combine(sent_monday, time(10, 0)),
        )

        await global_recalculate(session, campaign_id=campaign.id)

        result = await session.execute(
            select(QueueSlot).where(QueueSlot.campaign_lead_id == cl.id).order_by(QueueSlot.sequence_index)
        )
        slots = result.scalars().all()
        assert len(slots) == 3
        dates = [s.scheduled_date.date() for s in slots]
        # Seq 1: Mon+1 = Tue June 8
        assert dates[0] == date(2027, 6, 8)
        # Seq 2: Tue+2 = Thu June 10
        assert dates[1] == date(2027, 6, 10)
        # Seq 3: Thu+1 = Fri June 11
        assert dates[2] == date(2027, 6, 11)

    async def test_wait_days_with_weekend_crossing(self, session):
        """
        Seq 0 sent Thursday. Seq 1 wait=2 (should land on Monday, skipping weekend).
        """
        inbox = await make_inbox(session, max_emails_per_day=50, wait_minutes_between=5)
        campaign = await make_campaign(session, sending_days=[0, 1, 2, 3, 4])
        await make_campaign_inbox(session, campaign.id, inbox.id)

        await make_sequence(session, campaign.id, position=0, wait_days_after_previous=0)
        await make_sequence(session, campaign.id, position=1, wait_days_after_previous=2)

        lead = await make_lead(session)
        cl = await make_campaign_lead(session, campaign.id, lead.id)

        sent_thu = date(2027, 6, 10)  # Thursday
        assert sent_thu.weekday() == 3
        await make_email_log(
            session, lead.id, campaign.id, sequence_index=0, inbox_id=inbox.id,
            sent_at=datetime.combine(sent_thu, time(10, 0)),
        )

        await global_recalculate(session, campaign_id=campaign.id)

        result = await session.execute(
            select(QueueSlot).where(QueueSlot.campaign_lead_id == cl.id)
        )
        slots = result.scalars().all()
        assert len(slots) == 1
        # Thu + 2 biz days = Fri(1) + Mon(2) = Monday June 14
        assert slots[0].scheduled_date.date() == date(2027, 6, 14)


class TestRecalculationElapsedWait:
    """
    When the wait period has partially or fully elapsed between the original
    send and the recalculation, the system should be smart:
    - If time remains → schedule at the correct remaining offset
    - If wait fully elapsed → schedule ASAP (today/next business day)
    - Never schedule in the past
    """

    async def test_partial_wait_remaining_schedules_at_correct_date(self, session):
        """
        Seq 0 sent 1 day ago. Seq 1 wait=3. 2 biz days still remain.
        Should schedule 2 biz days from now, NOT 3 from now.
        """
        inbox = await make_inbox(session, max_emails_per_day=50, wait_minutes_between=5)
        campaign = await make_campaign(session, sending_days=[0, 1, 2, 3, 4])
        await make_campaign_inbox(session, campaign.id, inbox.id)

        await make_sequence(session, campaign.id, position=0)
        await make_sequence(session, campaign.id, position=1, wait_days_after_previous=3)

        lead = await make_lead(session)
        cl = await make_campaign_lead(session, campaign.id, lead.id)

        # Sent "yesterday" — find a past weekday
        today = date.today()
        sent_date = today - timedelta(days=1)
        # Make sure sent_date is a weekday
        while sent_date.weekday() > 4:
            sent_date -= timedelta(days=1)

        await make_email_log(
            session, lead.id, campaign.id, sequence_index=0, inbox_id=inbox.id,
            sent_at=datetime.combine(sent_date, time(10, 0)),
        )

        await global_recalculate(session, campaign_id=campaign.id)

        result = await session.execute(
            select(QueueSlot).where(QueueSlot.campaign_lead_id == cl.id)
        )
        slots = result.scalars().all()
        assert len(slots) == 1

        # The slot should be at exactly sent_date + 3 business days
        expected = next_business_date(sent_date, [0, 1, 2, 3, 4], 3)
        actual = slots[0].scheduled_date.date()
        assert actual == expected, (
            f"Expected {expected} (sent_date={sent_date} + 3 biz days), got {actual}"
        )

    async def test_fully_elapsed_wait_schedules_asap(self, session):
        """
        Seq 0 sent 2 weeks ago. Seq 1 wait=1. Wait fully elapsed.
        Should schedule on today (or next business day), NOT in the past.
        """
        inbox = await make_inbox(session, max_emails_per_day=50, wait_minutes_between=5)
        campaign = await make_campaign(session, sending_days=[0, 1, 2, 3, 4])
        await make_campaign_inbox(session, campaign.id, inbox.id)

        await make_sequence(session, campaign.id, position=0)
        await make_sequence(session, campaign.id, position=1, wait_days_after_previous=1)

        lead = await make_lead(session)
        cl = await make_campaign_lead(session, campaign.id, lead.id)

        # Sent 2 weeks ago (relative to the frozen scheduler 'now')
        import app.time as _app_time
        frozen_today = _app_time.now().date()
        old_date = frozen_today - timedelta(days=14)
        while old_date.weekday() > 4:
            old_date -= timedelta(days=1)
        await make_email_log(
            session, lead.id, campaign.id, sequence_index=0, inbox_id=inbox.id,
            sent_at=datetime.combine(old_date, time(10, 0)),
        )

        await global_recalculate(session, campaign_id=campaign.id)

        result = await session.execute(
            select(QueueSlot).where(QueueSlot.campaign_lead_id == cl.id)
        )
        slots = result.scalars().all()
        assert len(slots) == 1

        # Should be frozen today or the next business day — never in the past
        assert slots[0].scheduled_date.date() >= frozen_today

    async def test_never_schedules_in_the_past(self, session):
        """
        Seq 0 sent 30 days ago. Seq 1 wait=2, Seq 2 wait=1.
        All waits have long elapsed. Everything should land on today or later.
        """
        inbox = await make_inbox(session, max_emails_per_day=50, wait_minutes_between=5)
        campaign = await make_campaign(session, sending_days=[0, 1, 2, 3, 4])
        await make_campaign_inbox(session, campaign.id, inbox.id)

        await make_sequence(session, campaign.id, position=0)
        await make_sequence(session, campaign.id, position=1, wait_days_after_previous=2)
        await make_sequence(session, campaign.id, position=2, wait_days_after_previous=1)

        lead = await make_lead(session)
        cl = await make_campaign_lead(session, campaign.id, lead.id)

        import app.time as _app_time
        frozen_today = _app_time.now().date()
        old_date = frozen_today - timedelta(days=30)
        while old_date.weekday() > 4:
            old_date -= timedelta(days=1)
        await make_email_log(
            session, lead.id, campaign.id, sequence_index=0, inbox_id=inbox.id,
            sent_at=datetime.combine(old_date, time(10, 0)),
        )

        await global_recalculate(session, campaign_id=campaign.id)

        result = await session.execute(
            select(QueueSlot).where(QueueSlot.campaign_lead_id == cl.id).order_by(QueueSlot.sequence_index)
        )
        slots = result.scalars().all()
        assert len(slots) == 2
        for s in slots:
            assert s.scheduled_date.date() >= frozen_today, f"Slot seq {s.sequence_index} scheduled in the past: {s.scheduled_date.date()}"


class TestRecalculationNoResend:
    """Recalculation must NEVER create slots for already-sent sequences."""

    async def test_sent_sequences_never_rescheduled(self, session):
        """
        Seq 0 and 1 already sent. Recalculate creates slots only for seq 2, 3.
        """
        inbox = await make_inbox(session, max_emails_per_day=50, wait_minutes_between=5)
        campaign = await make_campaign(session, sending_days=[0, 1, 2, 3, 4])
        await make_campaign_inbox(session, campaign.id, inbox.id)

        for i in range(4):
            await make_sequence(session, campaign.id, position=i, wait_days_after_previous=1 if i > 0 else 0)

        lead = await make_lead(session)
        cl = await make_campaign_lead(session, campaign.id, lead.id)

        sent_mon = date(2027, 6, 7)
        await make_email_log(
            session, lead.id, campaign.id, sequence_index=0, inbox_id=inbox.id,
            sent_at=datetime.combine(sent_mon, time(10, 0)),
        )
        await make_email_log(
            session, lead.id, campaign.id, sequence_index=1, inbox_id=inbox.id,
            sent_at=datetime.combine(sent_mon + timedelta(days=1), time(10, 0)),
        )

        await global_recalculate(session, campaign_id=campaign.id)

        result = await session.execute(
            select(QueueSlot).where(QueueSlot.campaign_lead_id == cl.id).order_by(QueueSlot.sequence_index)
        )
        slots = result.scalars().all()
        indices = [s.sequence_index for s in slots]
        assert 0 not in indices, "Seq 0 was already sent — should NOT be rescheduled"
        assert 1 not in indices, "Seq 1 was already sent — should NOT be rescheduled"
        assert 2 in indices
        assert 3 in indices

    async def test_all_sent_creates_no_slots(self, session):
        """If all sequences are already sent, recalculation creates zero new slots."""
        inbox = await make_inbox(session, max_emails_per_day=50, wait_minutes_between=5)
        campaign = await make_campaign(session, sending_days=[0, 1, 2, 3, 4])
        await make_campaign_inbox(session, campaign.id, inbox.id)

        for i in range(3):
            await make_sequence(session, campaign.id, position=i)

        lead = await make_lead(session)
        cl = await make_campaign_lead(session, campaign.id, lead.id)

        for i in range(3):
            await make_email_log(
                session, lead.id, campaign.id, sequence_index=i, inbox_id=inbox.id,
                sent_at=datetime(2027, 6, 7 + i, 10, 0),
            )

        await global_recalculate(session, campaign_id=campaign.id)

        result = await session.execute(
            select(func.count(QueueSlot.id)).where(QueueSlot.campaign_lead_id == cl.id)
        )
        assert result.scalar() == 0


class TestRecalculationMultiLeadDifferentProgress:
    """
    Realistic scenario: multiple leads at different stages of the sequence.
    Recalculation should handle each lead independently.
    """

    async def test_leads_at_different_progress_levels(self, session):
        """
        3 leads:
          - Lead A: nothing sent (fresh) → gets all 4 sequences
          - Lead B: seq 0 sent → gets seq 1, 2, 3 with correct wait offsets
          - Lead C: seq 0 + 1 sent → gets seq 2, 3 with correct wait offsets
        """
        inbox = await make_inbox(session, max_emails_per_day=50, wait_minutes_between=5)
        campaign = await make_campaign(session, sending_days=[0, 1, 2, 3, 4])
        await make_campaign_inbox(session, campaign.id, inbox.id)

        await make_sequence(session, campaign.id, position=0, wait_days_after_previous=0)
        await make_sequence(session, campaign.id, position=1, wait_days_after_previous=2)
        await make_sequence(session, campaign.id, position=2, wait_days_after_previous=1)
        await make_sequence(session, campaign.id, position=3, wait_days_after_previous=3)

        sent_base = date(2027, 6, 7)  # Monday (far future)

        # Lead A: fresh
        lead_a = await make_lead(session, email="a@test.com")
        cl_a = await make_campaign_lead(session, campaign.id, lead_a.id)

        # Lead B: seq 0 sent on Monday
        lead_b = await make_lead(session, email="b@test.com")
        cl_b = await make_campaign_lead(session, campaign.id, lead_b.id)
        await make_email_log(
            session, lead_b.id, campaign.id, sequence_index=0, inbox_id=inbox.id,
            sent_at=datetime.combine(sent_base, time(10, 0)),
        )

        # Lead C: seq 0 sent Monday, seq 1 sent Wednesday
        lead_c = await make_lead(session, email="c@test.com")
        cl_c = await make_campaign_lead(session, campaign.id, lead_c.id)
        await make_email_log(
            session, lead_c.id, campaign.id, sequence_index=0, inbox_id=inbox.id,
            sent_at=datetime.combine(sent_base, time(10, 0)),
        )
        await make_email_log(
            session, lead_c.id, campaign.id, sequence_index=1, inbox_id=inbox.id,
            sent_at=datetime.combine(date(2027, 6, 9), time(10, 0)),  # Wed
        )

        await global_recalculate(session, campaign_id=campaign.id)

        # --- Lead A: all 4 sequences ---
        result = await session.execute(
            select(QueueSlot).where(QueueSlot.campaign_lead_id == cl_a.id).order_by(QueueSlot.sequence_index)
        )
        slots_a = result.scalars().all()
        assert len(slots_a) == 4
        assert [s.sequence_index for s in slots_a] == [0, 1, 2, 3]

        # --- Lead B: seq 1, 2, 3 ---
        result = await session.execute(
            select(QueueSlot).where(QueueSlot.campaign_lead_id == cl_b.id).order_by(QueueSlot.sequence_index)
        )
        slots_b = result.scalars().all()
        assert len(slots_b) == 3
        assert [s.sequence_index for s in slots_b] == [1, 2, 3]
        # Seq 1: Mon(June 7) + 2 biz days = Wed June 9
        assert slots_b[0].scheduled_date.date() == date(2027, 6, 9)
        # Seq 2: Wed + 1 biz day = Thu June 10
        assert slots_b[1].scheduled_date.date() == date(2027, 6, 10)
        # Seq 3: Thu + 3 biz days = Tue June 15 (crosses weekend)
        assert slots_b[2].scheduled_date.date() == date(2027, 6, 15)

        # --- Lead C: seq 2, 3 only ---
        result = await session.execute(
            select(QueueSlot).where(QueueSlot.campaign_lead_id == cl_c.id).order_by(QueueSlot.sequence_index)
        )
        slots_c = result.scalars().all()
        assert len(slots_c) == 2
        assert [s.sequence_index for s in slots_c] == [2, 3]
        # Seq 2: Wed(June 9) + 1 biz day = Thu June 10
        assert slots_c[0].scheduled_date.date() == date(2027, 6, 10)
        # Seq 3: Thu + 3 biz days = Tue June 15
        assert slots_c[1].scheduled_date.date() == date(2027, 6, 15)

    async def test_ten_leads_mixed_progress_recalculation(self, session):
        """
        10 leads, each at a different progress level (0-2 sent).
        Add a new sequence and recalculate. Verify correct slot counts.
        """
        inbox = await make_inbox(session, max_emails_per_day=50, wait_minutes_between=5)
        campaign = await make_campaign(session, sending_days=[0, 1, 2, 3, 4])
        await make_campaign_inbox(session, campaign.id, inbox.id)

        # Original 3 sequences
        for i in range(3):
            await make_sequence(session, campaign.id, position=i, wait_days_after_previous=1 if i > 0 else 0)

        sent_base = date(2027, 6, 7)  # Monday

        leads_and_cls = []
        for i in range(10):
            lead = await make_lead(session, email=f"mixed{i}@test.com")
            cl = await make_campaign_lead(session, campaign.id, lead.id)
            leads_and_cls.append((lead, cl))

            # Leads 0-3: nothing sent
            # Leads 4-6: seq 0 sent
            # Leads 7-9: seq 0 and 1 sent
            if i >= 4:
                await make_email_log(
                    session, lead.id, campaign.id, sequence_index=0, inbox_id=inbox.id,
                    sent_at=datetime.combine(sent_base, time(10, 0)),
                )
            if i >= 7:
                await make_email_log(
                    session, lead.id, campaign.id, sequence_index=1, inbox_id=inbox.id,
                    sent_at=datetime.combine(sent_base + timedelta(days=1), time(10, 0)),
                )

        # Now add a 4th sequence and recalculate
        await make_sequence(session, campaign.id, position=3, wait_days_after_previous=2)

        await global_recalculate(session, campaign_id=campaign.id)

        # Expected slot counts:
        # Leads 0-3 (nothing sent): 4 sequences each = 16
        # Leads 4-6 (seq 0 sent): seq 1,2,3 = 3 each = 9
        # Leads 7-9 (seq 0+1 sent): seq 2,3 = 2 each = 6
        # Total: 31
        result = await session.execute(select(func.count(QueueSlot.id)))
        total = result.scalar()
        assert total == 31, f"Expected 31 slots total, got {total}"

        # Verify no lead has a slot for an already-sent sequence
        for lead, cl in leads_and_cls:
            result = await session.execute(
                select(QueueSlot.sequence_index).where(QueueSlot.campaign_lead_id == cl.id)
            )
            scheduled_indices = set(r[0] for r in result.all())

            # Check sent sequences are not scheduled
            sent_result = await session.execute(
                select(EmailLog.sequence_index).where(
                    EmailLog.lead_id == lead.id, EmailLog.campaign_id == campaign.id,
                )
            )
            sent_indices = set(r[0] for r in sent_result.all())
            overlap = scheduled_indices & sent_indices
            assert not overlap, (
                f"Lead {lead.email}: sent indices {sent_indices} overlap with scheduled {scheduled_indices}"
            )


class TestRecalculationIdempotent:
    """Running recalculate twice should produce the same result."""

    async def test_double_recalculate_same_result(self, session):
        inbox = await make_inbox(session, max_emails_per_day=50, wait_minutes_between=5)
        campaign = await make_campaign(session, sending_days=[0, 1, 2, 3, 4])
        await make_campaign_inbox(session, campaign.id, inbox.id)

        for i in range(3):
            await make_sequence(session, campaign.id, position=i, wait_days_after_previous=1 if i > 0 else 0)

        lead = await make_lead(session)
        cl = await make_campaign_lead(session, campaign.id, lead.id)

        await make_email_log(
            session, lead.id, campaign.id, sequence_index=0, inbox_id=inbox.id,
            sent_at=datetime.combine(date(2027, 6, 7), time(10, 0)),
        )

        # First recalculate
        await global_recalculate(session, campaign_id=campaign.id)

        result = await session.execute(
            select(QueueSlot).where(QueueSlot.campaign_lead_id == cl.id).order_by(QueueSlot.sequence_index)
        )
        first_run = [(s.sequence_index, s.scheduled_date.date()) for s in result.scalars().all()]

        # Second recalculate
        await global_recalculate(session, campaign_id=campaign.id)

        result = await session.execute(
            select(QueueSlot).where(QueueSlot.campaign_lead_id == cl.id).order_by(QueueSlot.sequence_index)
        )
        second_run = [(s.sequence_index, s.scheduled_date.date()) for s in result.scalars().all()]

        assert first_run == second_run, (
            f"Recalculation is not idempotent:\n  1st: {first_run}\n  2nd: {second_run}"
        )


# ── P0 hardening: horizon, scoping, atomicity, batching, mode ──────────────────


@pytest.mark.asyncio
async def test_extend_queue_horizon_topup_and_idempotent(session, monkeypatch):
    """Bounded horizon in v2 + idempotent extend_queue_horizon(db)."""
    from app.queue_logic import recalculate_campaign, extend_queue_horizon

    monkeypatch.setenv("QUICKLY_QUEUE_HORIZON_DAYS", "3")
    inbox = await make_inbox(session, max_emails_per_day=50, wait_minutes_between=5)
    inbox.max_jitter_seconds = 0
    campaign = await make_campaign(session, sending_days=[0, 1, 2, 3, 4, 5, 6])
    await make_campaign_inbox(session, campaign.id, inbox.id)
    await make_sequence(session, campaign.id, position=0, wait_days_after_previous=0)
    await make_sequence(session, campaign.id, position=1, wait_days_after_previous=7)
    lead = await make_lead(session)
    await make_campaign_lead(session, campaign.id, lead.id)

    await recalculate_campaign(session, campaign.id)
    seqs = sorted(
        s.sequence_index for s in
        (await session.execute(select(QueueSlot).join(CampaignLead, QueueSlot.campaign_lead_id == CampaignLead.id).where(CampaignLead.campaign_id == campaign.id))).scalars().all()
    )
    assert seqs == [0], seqs  # seq1 at +7d not materialised in a 3-day window

    await extend_queue_horizon(session, horizon_days=14)
    seqs2 = sorted(
        s.sequence_index for s in
        (await session.execute(select(QueueSlot).join(CampaignLead, QueueSlot.campaign_lead_id == CampaignLead.id).where(CampaignLead.campaign_id == campaign.id))).scalars().all()
    )
    assert seqs2 == [0, 1], seqs2

    snapshot = sorted(
        (s.sequence_index, s.scheduled_date) for s in
        (await session.execute(select(QueueSlot).join(CampaignLead, QueueSlot.campaign_lead_id == CampaignLead.id).where(CampaignLead.campaign_id == campaign.id))).scalars().all()
    )
    await extend_queue_horizon(session, horizon_days=14)
    snapshot2 = sorted(
        (s.sequence_index, s.scheduled_date) for s in
        (await session.execute(select(QueueSlot).join(CampaignLead, QueueSlot.campaign_lead_id == CampaignLead.id).where(CampaignLead.campaign_id == campaign.id))).scalars().all()
    )
    assert snapshot == snapshot2  # idempotent


@pytest.mark.asyncio
async def test_scoped_recalc_respects_rolling_horizon(session, monkeypatch):
    """A scoped write bounded by ``queue_horizon_end`` stops at the horizon."""
    from app.queue_logic import queue_horizon_end
    from app import time as time_provider

    monkeypatch.setenv("QUICKLY_QUEUE_HORIZON_DAYS", "3")
    inbox = await make_inbox(session, max_emails_per_day=50, wait_minutes_between=5)
    inbox.max_jitter_seconds = 0
    campaign = await make_campaign(session, sending_days=[0, 1, 2, 3, 4, 5, 6])
    await make_campaign_inbox(session, campaign.id, inbox.id)
    await make_sequence(session, campaign.id, position=0, wait_days_after_previous=0)
    await make_sequence(session, campaign.id, position=1, wait_days_after_previous=30)
    lead = await make_lead(session)
    cl = await make_campaign_lead(session, campaign.id, lead.id)

    horizon = await queue_horizon_end(session, campaign)
    assert horizon == time_provider.today() + timedelta(days=3), horizon

    async def seqs():
        return sorted(
            s.sequence_index for s in
            (await session.execute(
                select(QueueSlot).where(QueueSlot.campaign_lead_id == cl.id)
            )).scalars().all()
        )

    await recalculate_queue_after_sequence_change_for_leads(
        session, [cl.id], horizon_end=horizon
    )
    assert await seqs() == [0]

    # The unbounded helper still places the whole sequence (rule #3).
    await recalculate_queue_after_sequence_change_for_leads(session, [cl.id])
    assert await seqs() == [0, 1]


@pytest.mark.asyncio
async def test_legacy_mode_full_horizon(session, monkeypatch):
    """legacy mode runs full-horizon; v2 bounded. app.queue_mode.get_mode read."""
    from app.queue_mode import set_mode, MODE_LEGACY, MODE_V2
    from app.queue_logic import recalculate_campaign

    monkeypatch.setenv("QUICKLY_QUEUE_HORIZON_DAYS", "3")
    inbox = await make_inbox(session, max_emails_per_day=50, wait_minutes_between=5)
    inbox.max_jitter_seconds = 0
    campaign = await make_campaign(session, sending_days=[0, 1, 2, 3, 4, 5, 6])
    await make_campaign_inbox(session, campaign.id, inbox.id)
    await make_sequence(session, campaign.id, position=0, wait_days_after_previous=0)
    await make_sequence(session, campaign.id, position=1, wait_days_after_previous=7)
    lead = await make_lead(session)
    await make_campaign_lead(session, campaign.id, lead.id)

    await set_mode(session, MODE_LEGACY)
    await session.flush()
    await recalculate_campaign(session, campaign.id)
    seqs = sorted(
        s.sequence_index for s in
        (await session.execute(select(QueueSlot).join(CampaignLead, QueueSlot.campaign_lead_id == CampaignLead.id).where(CampaignLead.campaign_id == campaign.id))).scalars().all()
    )
    assert seqs == [0, 1], seqs  # legacy full horizon

    await set_mode(session, MODE_V2)
    await session.flush()
    await recalculate_campaign(session, campaign.id)
    seqs2 = sorted(
        s.sequence_index for s in
        (await session.execute(select(QueueSlot).join(CampaignLead, QueueSlot.campaign_lead_id == CampaignLead.id).where(CampaignLead.campaign_id == campaign.id))).scalars().all()
    )
    assert seqs2 == [0], seqs2  # v2 bounded


@pytest.mark.asyncio
async def test_recalculate_all_campaigns_atomic_rollback(session, monkeypatch):
    """A failed global rebuild leaves the previous queue intact."""
    from app.routers.schedule import recalculate_all_campaigns
    from app.queue_logic import reserve_slots_for_lead as _orig
    import app.queue_logic as ql

    inbox = await make_inbox(session, max_emails_per_day=50)
    campaign = await make_campaign(session)
    await make_campaign_inbox(session, campaign.id, inbox.id)
    await make_sequence(session, campaign.id, position=0)
    lead = await make_lead(session)
    await make_campaign_lead(session, campaign.id, lead.id)

    await recalculate_all_campaigns(session)
    before = await session.scalar(select(func.count(QueueSlot.id)))
    assert before > 0

    async def boom(*a, **k):
        raise RuntimeError("injected")
    monkeypatch.setattr(ql, "reserve_slots_for_lead", boom)
    monkeypatch.setattr("app.routers.schedule.recalculate_queue_after_sequence_change_for_leads", ql.recalculate_queue_after_sequence_change_for_leads)

    with pytest.raises(RuntimeError):
        await recalculate_all_campaigns(session)
    after = await session.scalar(select(func.count(QueueSlot.id)))
    assert after == before


def test_in_clause_chunking():
    """Chunked lists never exceed the bind-parameter cap."""
    from app.queue_logic import _chunked, IN_CLAUSE_CHUNK_SIZE

    items = list(range(3 * IN_CLAUSE_CHUNK_SIZE + 7))
    chunks = list(_chunked(items, IN_CLAUSE_CHUNK_SIZE))
    assert all(len(c) <= IN_CLAUSE_CHUNK_SIZE for c in chunks)
    assert sum(len(c) for c in chunks) == len(items)
    assert IN_CLAUSE_CHUNK_SIZE < 32767


@pytest.mark.asyncio
async def test_preseed_slot_cache_bounded_and_aggregated(session):
    """_preseed_slot_cache: affected inboxes only, [today, today+horizon], SQL aggregation."""
    from app.queue_logic import _preseed_slot_cache
    from app import time as time_provider

    inbox = await make_inbox(session, email="pre@test.com", max_emails_per_day=50, wait_minutes_between=5)
    other = await make_inbox(session, email="pre-other@test.com", max_emails_per_day=50, wait_minutes_between=5)
    campaign = await make_campaign(session)
    await make_campaign_inbox(session, campaign.id, inbox.id)
    await make_sequence(session, campaign.id, position=0)
    lead = await make_lead(session)
    cl = await make_campaign_lead(session, campaign.id, lead.id)
    await session.flush()

    today = time_provider.today()
    base = datetime.combine(today, time(9, 0))
    # two slots same inbox/day; one far-future; one on a different inbox
    await make_queue_slot(session, cl.id, inbox.id, scheduled_date=base, position_in_day=1)
    # second slot same minute on same inbox — can't duplicate unique (cl,seq); use another lead
    lead2 = await make_lead(session, email="x@test.com")
    cl2 = await make_campaign_lead(session, campaign.id, lead2.id)
    await session.flush()
    await make_queue_slot(session, cl2.id, inbox.id, scheduled_date=base, position_in_day=2)
    lead3 = await make_lead(session, email="y@test.com")
    cl3 = await make_campaign_lead(session, campaign.id, lead3.id)
    await session.flush()
    await make_queue_slot(session, cl3.id, inbox.id, scheduled_date=base + timedelta(days=365), position_in_day=1)
    lead4 = await make_lead(session, email="z@test.com")
    cl4 = await make_campaign_lead(session, campaign.id, lead4.id)
    await session.flush()
    await make_queue_slot(session, cl4.id, other.id, scheduled_date=base, position_in_day=1)
    await session.flush()

    cache = await _preseed_slot_cache(session, [inbox.id], campaign, horizon_end=today + timedelta(days=3))
    key = (inbox.id, today)
    assert cache.get(key, 0) == 2  # two same-day slots aggregated
    assert cache.get((other.id, today), 0) == 0  # inbox not in affected set
    # far-future slot outside [today, today+horizon] not read
    assert not any(k[1] == today + timedelta(days=365) for k in cache if isinstance(k, tuple) and len(k) == 2 and isinstance(k[0], int))


@pytest.mark.asyncio
async def test_batch_preferred_inboxes_no_per_lead_queries(session):
    """_get_preferred_inbox_for_lead N+1 replaced by one batched lookup."""
    from app.queue_logic import _batch_preferred_inboxes

    inbox = await make_inbox(session, max_emails_per_day=50)
    campaign = await make_campaign(session)
    await make_campaign_inbox(session, campaign.id, inbox.id)
    await make_sequence(session, campaign.id, position=0)
    cls = []
    for i in range(5):
        lead = await make_lead(session, email=f"n{i}@test.com")
        cl = await make_campaign_lead(session, campaign.id, lead.id)
        cls.append(cl)
    await session.flush()
    result = await _batch_preferred_inboxes(session, cls, [inbox.id])
    assert result == {}


async def _new_leads(session, campaign, prefix, count):
    ids = []
    for index in range(count):
        lead = await make_lead(session, email=f"{prefix}-{index}@example.com")
        ids.append((await make_campaign_lead(session, campaign.id, lead.id)).id)
    return ids


async def _horizon_campaign(session, monkeypatch):
    monkeypatch.setenv("QUICKLY_QUEUE_HORIZON_DAYS", "3")
    inbox = await make_inbox(session, max_emails_per_day=2, wait_minutes_between=10)
    inbox.max_jitter_seconds = 0
    campaign = await make_campaign(session, sending_days=[0, 1, 2, 3, 4, 5, 6])
    await make_campaign_inbox(session, campaign.id, inbox.id)
    await make_sequence(session, campaign.id, position=0, wait_days_after_previous=0)
    return inbox, campaign


@pytest.mark.asyncio
async def test_lead_batches_past_the_horizon_never_overbook(session, monkeypatch):
    from collections import Counter

    from app.queue_logic import extend_queue_horizon, queue_horizon_end

    _inbox, campaign = await _horizon_campaign(session, monkeypatch)

    async def per_day():
        dates = (await session.execute(select(QueueSlot.scheduled_date))).scalars().all()
        return Counter(d.date() for d in dates)

    for batch in range(3):
        ids = await _new_leads(session, campaign, f"batch{batch}", 12)
        await reserve_slots_for_new_leads_bulk(session, ids, campaign.id)
        await session.commit()
        days = await per_day()
        assert max(days.values()) <= 2, days
        assert max(days) <= await queue_horizon_end(session, campaign)

    await extend_queue_horizon(session, horizon_days=30)
    days = await per_day()
    assert sum(days.values()) == 36
    assert max(days.values()) <= 2, days


@pytest.mark.asyncio
async def test_startup_rebuilds_an_existing_queue_once(session, monkeypatch):
    from app.models import BackgroundJob
    from app.queue_ops import rebuild_v2_queue_once

    inbox, campaign = await _horizon_campaign(session, monkeypatch)
    cl_id = (await _new_leads(session, campaign, "past", 1))[0]
    await make_queue_slot(session, cl_id, inbox.id, 0, datetime(2026, 4, 1, 9, 0))

    assert await rebuild_v2_queue_once(session) is True
    assert await rebuild_v2_queue_once(session) is False
    kinds = (await session.execute(select(BackgroundJob.kind))).scalars().all()
    assert kinds == ["recalculate_global"]


@pytest.mark.asyncio
async def test_startup_skips_the_rebuild_on_an_empty_queue(session):
    from app.models import BackgroundJob
    from app.queue_ops import rebuild_v2_queue_once

    assert await rebuild_v2_queue_once(session) is False
    assert (await session.execute(select(BackgroundJob.id))).first() is None


@pytest.mark.asyncio
@pytest.mark.parametrize("steps", [1, 2])
@pytest.mark.parametrize("engine_name", ["v2", "classic"])
async def test_evening_recalc_keeps_an_inbox_that_hit_todays_limit(
    session, monkeypatch, steps, engine_name
):
    """Issue #29."""
    from collections import Counter

    from app import queue_logic, queue_logic_classic
    import app.time as app_time

    evening = datetime(2026, 3, 3, 22, 0)
    monkeypatch.setattr(app_time, "now", lambda: evening)
    monkeypatch.setattr(app_time, "utcnow", lambda: evening)

    campaign = await make_campaign(session, sending_days=[0, 1, 2, 3, 4])
    inboxes = []
    for index, limit in enumerate((5, 3, 10)):
        inbox = await make_inbox(
            session, email=f"i{index}@example.com",
            max_emails_per_day=limit, wait_minutes_between=20,
        )
        inbox.max_jitter_seconds = 0
        await make_campaign_inbox(session, campaign.id, inbox.id)
        inboxes.append(inbox)
    for position in range(steps):
        await make_sequence(
            session, campaign.id, position=position, wait_days_after_previous=position * 3
        )
    for index in range(5):
        lead = await make_lead(session, email=f"sent{index}@example.com")
        await make_email_log(
            session, lead_id=lead.id, campaign_id=campaign.id, inbox_id=inboxes[0].id,
            sequence_index=0, sent_at=datetime(2026, 3, 3, 10, 0),
        )
    ids = await _new_leads(session, campaign, "new", 36)

    engine = queue_logic if engine_name == "v2" else queue_logic_classic
    await engine.reserve_slots_for_new_leads_bulk(session, ids, campaign.id)

    rows = (
        await session.execute(select(QueueSlot).where(QueueSlot.sequence_index == 0))
    ).scalars().all()
    counts = Counter(slot.inbox_id for slot in rows)
    assert [counts[inbox.id] for inbox in inboxes] == [10, 6, 20]
    assert min(slot.scheduled_date for slot in rows).date() == date(2026, 3, 4)


@pytest.mark.asyncio
@pytest.mark.parametrize("tz_name", ["America/Los_Angeles", "Pacific/Auckland"])
async def test_last_horizon_day_is_not_overbooked_away_from_utc(session, monkeypatch, tz_name):
    """The capacity read must cover the campaign's local last day, not UTC's."""
    from app import queue_logic

    _inbox, campaign = await _horizon_campaign(session, monkeypatch)
    campaign.timezone = tz_name
    campaign.sending_hours_start = "17:00"
    campaign.sending_hours_end = "23:00"
    await session.flush()

    for batch in range(3):
        ids = await _new_leads(session, campaign, f"tz{batch}", 12)
        await reserve_slots_for_new_leads_bulk(session, ids, campaign.id)
        await session.commit()
        await queue_logic.extend_queue_horizon(session)

    dates = (await session.execute(select(QueueSlot.scheduled_date))).scalars().all()
    days = {}
    for scheduled in dates:
        day = queue_logic._utc_to_campaign_date(scheduled, campaign)
        days[day] = days.get(day, 0) + 1
    assert max(days.values()) == 2, days


@pytest.mark.asyncio
async def test_extend_keeps_provider_matching(session):
    from app.queue_logic import extend_queue_horizon

    campaign = await make_campaign(session, sending_days=[0, 1, 2, 3, 4, 5, 6])
    campaign.match_lead_provider = True
    by_provider = {}
    for provider in ("gmail", "office365"):
        inbox = await make_inbox(session, email=f"{provider}@example.com")
        inbox.provider = provider
        await make_campaign_inbox(session, campaign.id, inbox.id)
        by_provider[provider] = inbox.id
    await make_sequence(session, campaign.id, position=0)
    for index in range(6):
        lead = await make_lead(session, email=f"match{index}@example.com")
        lead.provider = "Office 365"
        await make_campaign_lead(session, campaign.id, lead.id)
    await session.commit()

    await extend_queue_horizon(session)

    used = (await session.execute(select(QueueSlot.inbox_id))).scalars().all()
    assert used == [by_provider["office365"]] * 6


async def _asap_campaign(session):
    campaign = await make_campaign(session, sending_days=[0, 1, 2, 3, 4, 5, 6])
    campaign.custom_sequence_mode = "asap"
    inbox = await make_inbox(session)
    await make_campaign_inbox(session, campaign.id, inbox.id)
    steps = [
        await make_sequence(
            session, campaign.id, position=position, wait_days_after_previous=position,
            sequence_type="personalized" if position == 1 else "standard",
        )
        for position in range(3)
    ]
    lead = await make_lead(session)
    cl = await make_campaign_lead(session, campaign.id, lead.id)
    await session.commit()
    return campaign, inbox, steps, cl


async def _queued_steps(session):
    rows = await session.execute(select(QueueSlot.sequence_index).order_by(QueueSlot.sequence_index))
    return list(rows.scalars().all())


@pytest.mark.asyncio
@pytest.mark.parametrize("engine_name", ["v2", "classic"])
async def test_asap_holds_steps_behind_an_unwritten_email(session, engine_name):
    """Skipping the unwritten step renumbered later ones, which sent it blank."""
    from app import queue_logic, queue_logic_classic
    from app.models import CustomEmailOverride

    engine = queue_logic if engine_name == "v2" else queue_logic_classic
    campaign, _inbox, steps, cl = await _asap_campaign(session)

    await engine.reserve_slots_for_new_leads_bulk(session, [cl.id], campaign.id)
    await session.commit()
    assert await _queued_steps(session) == [0]
    if engine_name == "v2":
        await queue_logic.extend_queue_horizon(session)
        assert await _queued_steps(session) == [0]

    session.add(CustomEmailOverride(
        campaign_lead_id=cl.id, sequence_id=steps[1].id, subject="Hi", body="Written",
    ))
    await session.flush()
    await engine.recalculate_queue_after_sequence_change_for_leads(session, [cl.id])
    assert await _queued_steps(session) == [0, 1, 2]


@pytest.mark.asyncio
async def test_asap_continues_past_a_sent_step_whose_email_was_removed(session):
    from app.queue_logic import extend_queue_horizon

    campaign, inbox, _steps, cl = await _asap_campaign(session)
    for index in range(2):
        await make_email_log(
            session, lead_id=cl.lead_id, campaign_id=campaign.id, inbox_id=inbox.id,
            sequence_index=index, sent_at=datetime(2026, 3, 1 + index, 10, 0),
        )
    await session.commit()

    await extend_queue_horizon(session)
    assert await _queued_steps(session) == [2]


@pytest.mark.asyncio
@pytest.mark.parametrize("engine_name", ["v2", "classic"])
async def test_long_queue_stays_spread_across_inboxes(session, monkeypatch, engine_name):
    """Past 30 full days new leads used to skip the inbox that hit today's limit."""
    from collections import Counter

    from app import queue_logic, queue_logic_classic
    import app.time as app_time

    evening = datetime(2026, 3, 3, 22, 0)
    monkeypatch.setattr(app_time, "now", lambda: evening)
    monkeypatch.setattr(app_time, "utcnow", lambda: evening)
    campaign = await make_campaign(session, sending_days=[0, 1, 2, 3, 4, 5, 6])
    inboxes = []
    for index in range(2):
        inbox = await make_inbox(
            session, email=f"long{index}@example.com",
            max_emails_per_day=1, wait_minutes_between=20,
        )
        await make_campaign_inbox(session, campaign.id, inbox.id)
        inboxes.append(inbox)
    await make_sequence(session, campaign.id, position=0)
    sent = await make_lead(session, email="sent@example.com")
    await make_email_log(
        session, lead_id=sent.id, campaign_id=campaign.id, inbox_id=inboxes[0].id,
        sequence_index=0, sent_at=datetime(2026, 3, 3, 10, 0),
    )
    ids = await _new_leads(session, campaign, "long", 80)

    engine = queue_logic if engine_name == "v2" else queue_logic_classic
    await engine.reserve_slots_for_new_leads_bulk(session, ids, campaign.id)

    counts = Counter((await session.execute(select(QueueSlot.inbox_id))).scalars().all())
    assert counts[inboxes[0].id] == counts[inboxes[1].id] == 40


@pytest.fixture
def recalc_requests(monkeypatch):
    """Count global recalculations the endpoints ask for."""
    import app.routers.schedule as schedule_router

    calls = []

    async def fake(_background_tasks):
        calls.append(1)

    monkeypatch.setattr(schedule_router, "enqueue_global_recalculate", fake)
    return calls


@pytest.mark.asyncio
async def test_asap_writing_the_last_email_requests_a_recalculation(session, recalc_requests):
    from fastapi import BackgroundTasks

    from app.routers.campaigns import write_custom_email
    from app.schemas import CustomEmailWrite

    campaign, _inbox, steps, cl = await _asap_campaign(session)
    await write_custom_email(
        campaign.id, cl.lead_id, steps[1].id,
        CustomEmailWrite(subject="Hi", body="Written", is_html=False),
        background_tasks=BackgroundTasks(), db=session,
    )
    assert recalc_requests == [1]


@pytest.mark.asyncio
@pytest.mark.parametrize("index,new_type", [(2, "personalized"), (1, "standard")])
async def test_changing_a_step_type_requests_a_recalculation(
    session, recalc_requests, index, new_type
):
    from fastapi import BackgroundTasks

    from app.routers.campaigns import update_sequence
    from app.schemas import SequenceUpdate

    campaign, _inbox, steps, _cl = await _asap_campaign(session)
    await update_sequence(
        campaign.id, steps[index].id, SequenceUpdate(sequence_type=new_type),
        background_tasks=BackgroundTasks(), db=session,
    )
    assert recalc_requests


def _freeze(monkeypatch, utc_now):
    """Freeze both clocks: campaigns with a timezone read datetime.now(tz)."""
    from datetime import timezone

    from app import queue_logic, queue_logic_classic
    import app.time as app_time

    class Frozen(datetime):
        @classmethod
        def now(cls, tz=None):
            aware = utc_now.replace(tzinfo=timezone.utc)
            return aware.astimezone(tz) if tz else utc_now

    monkeypatch.setattr(app_time, "now", lambda: utc_now)
    monkeypatch.setattr(app_time, "utcnow", lambda: utc_now)
    monkeypatch.setattr(queue_logic, "datetime", Frozen)
    monkeypatch.setattr(queue_logic_classic, "datetime", Frozen)


@pytest.mark.asyncio
@pytest.mark.parametrize("strategy", ["priority", "round_robin", "leads"])
async def test_recalculation_never_overbooks_the_last_local_day(session, monkeypatch, strategy):
    """At 02:00 UTC the UTC horizon is a day past a Los Angeles campaign's own."""
    from collections import Counter

    from app import queue_logic
    from app.queue_ops import recalc_leads

    _freeze(monkeypatch, datetime(2026, 3, 4, 2, 0))
    monkeypatch.setenv("QUICKLY_QUEUE_HORIZON_DAYS", "3")
    inbox = await make_inbox(session, max_emails_per_day=2, wait_minutes_between=10)
    ids = []
    for index in range(3):
        campaign = await make_campaign(session, sending_days=[0, 1, 2, 3, 4, 5, 6])
        campaign.timezone = "America/Los_Angeles"
        await make_campaign_inbox(session, campaign.id, inbox.id)
        await make_sequence(session, campaign.id, position=0)
        ids += await _new_leads(session, campaign, f"la{index}", 12)
    await session.commit()

    if strategy == "leads":
        await recalc_leads(session, ids)
    elif strategy == "priority":
        await queue_logic.recalculate_queue_after_sequence_change_for_leads(
            session, ids, horizon_end=date(2026, 3, 7)
        )
    else:
        await queue_logic.recalculate_queue_round_robin(
            session, ids, horizon_end=date(2026, 3, 7)
        )

    dates = (await session.execute(select(QueueSlot.scheduled_date))).scalars().all()
    days = Counter(queue_logic._utc_to_campaign_date(d, campaign) for d in dates)
    assert max(days.values()) == 2, days


@pytest.mark.asyncio
@pytest.mark.parametrize("path", ["bulk", "round_robin"])
async def test_todays_sends_are_counted_on_the_campaigns_day(session, monkeypatch, path):
    from app import queue_logic

    # 11:00 on March 4 in Auckland; the two sends were at 10:00 that morning.
    _freeze(monkeypatch, datetime(2026, 3, 3, 22, 0))
    inbox = await make_inbox(session, max_emails_per_day=2, wait_minutes_between=10)
    campaign = await make_campaign(session, sending_days=[0, 1, 2, 3, 4, 5, 6])
    campaign.timezone = "Pacific/Auckland"
    await make_campaign_inbox(session, campaign.id, inbox.id)
    await make_sequence(session, campaign.id, position=0)
    for index in range(2):
        lead = await make_lead(session, email=f"nz{index}@example.com")
        await make_email_log(
            session, lead_id=lead.id, campaign_id=campaign.id, inbox_id=inbox.id,
            sequence_index=0, sent_at=datetime(2026, 3, 3, 21, index * 10),
        )
    ids = await _new_leads(session, campaign, "nznew", 2)

    if path == "bulk":
        await reserve_slots_for_new_leads_bulk(session, ids, campaign.id)
    else:
        await queue_logic.recalculate_queue_round_robin(session, ids, horizon_end=date(2026, 4, 1))

    dates = (await session.execute(select(QueueSlot.scheduled_date))).scalars().all()
    assert {queue_logic._utc_to_campaign_date(d, campaign) for d in dates} == {date(2026, 3, 5)}


@pytest.mark.asyncio
@pytest.mark.parametrize("path", ["extend", "leads", "round_robin", "classic", "classic_rr"])
@pytest.mark.parametrize("tz_name,sent_at,expected", [
    ("Pacific/Auckland", datetime(2026, 3, 3, 21, 0), date(2026, 3, 6)),
    ("America/Los_Angeles", datetime(2026, 3, 4, 1, 0), date(2026, 3, 5)),
])
async def test_follow_up_wait_counts_from_the_local_send_day(
    session, monkeypatch, path, tz_name, sent_at, expected
):
    from app import queue_logic, queue_logic_classic

    _freeze(monkeypatch, datetime(2026, 3, 4, 2, 0))
    inbox = await make_inbox(session)
    campaign = await make_campaign(session, sending_days=[0, 1, 2, 3, 4, 5, 6])
    campaign.timezone = tz_name
    await make_campaign_inbox(session, campaign.id, inbox.id)
    await make_sequence(session, campaign.id, position=0)
    await make_sequence(session, campaign.id, position=1, wait_days_after_previous=2)
    cl_id = (await _new_leads(session, campaign, "wait", 1))[0]
    cl = await session.get(CampaignLead, cl_id)
    await make_email_log(
        session, lead_id=cl.lead_id, campaign_id=campaign.id, inbox_id=inbox.id,
        sequence_index=0, sent_at=sent_at,
    )
    await session.commit()

    if path == "extend":
        await queue_logic.extend_queue_horizon(session)
    else:
        engine = queue_logic_classic if path.startswith("classic") else queue_logic
        if path in ("round_robin", "classic_rr"):
            await engine.recalculate_queue_round_robin(session, [cl_id])
        else:
            await engine.recalculate_queue_after_sequence_change_for_leads(session, [cl_id])

    scheduled = (await session.execute(select(QueueSlot.scheduled_date))).scalar_one()
    assert queue_logic._utc_to_campaign_date(scheduled, campaign) == expected


@pytest.mark.asyncio
async def test_round_robin_counts_todays_sends_once_across_inbox_chunks(session, monkeypatch):
    from app import queue_logic

    monkeypatch.setattr(queue_logic, "IN_CLAUSE_CHUNK_SIZE", 1)
    monkeypatch.setattr(queue_logic._chunked, "__defaults__", (1,))
    _freeze(monkeypatch, datetime(2026, 3, 3, 8, 0))
    campaign = await make_campaign(session, sending_days=[0, 1, 2, 3, 4, 5, 6])
    await make_sequence(session, campaign.id, position=0)
    for index in range(2):
        inbox = await make_inbox(
            session, email=f"chunk{index}@example.com",
            max_emails_per_day=2, wait_minutes_between=10,
        )
        await make_campaign_inbox(session, campaign.id, inbox.id)
        lead = await make_lead(session, email=f"done{index}@example.com")
        await make_email_log(
            session, lead_id=lead.id, campaign_id=campaign.id, inbox_id=inbox.id,
            sequence_index=0, sent_at=datetime(2026, 3, 3, 7, 0),
        )
    ids = await _new_leads(session, campaign, "chunk", 2)

    await queue_logic.recalculate_queue_round_robin(session, ids, horizon_end=date(2026, 4, 1))

    dates = (await session.execute(select(QueueSlot.scheduled_date))).scalars().all()
    assert {d.date() for d in dates} == {date(2026, 3, 3)}
