"""Day-boundary semantics of the send jobs' daily predicates.

Quota and due-slot lookups use half-open ranges ``[day_start, next_day_start)``
so the lower boundary is inclusive and the previous midnight is not.
"""
from datetime import datetime, timedelta

import pytest
from sqlalchemy import func, select

from app import jobs as jobs_mod
from app.models import EmailLog, GmailAccount
from tests.conftest import (
    make_campaign,
    make_campaign_lead,
    make_email_log,
    make_inbox,
    make_lead,
    make_queue_slot,
    make_sequence,
)

NOW = datetime(2026, 3, 2, 12, 0)
DAY_START = datetime(2026, 3, 2, 0, 0)


class _SessionCtx:
    def __init__(self, session):
        self.session = session

    async def __aenter__(self):
        return self.session

    async def __aexit__(self, exc_type, exc, tb):
        return None


async def _setup(session, *, max_per_day=50):
    inbox = await make_inbox(
        session,
        email="range@test.com",
        max_emails_per_day=max_per_day,
        wait_minutes_between=0,
    )
    session.add(
        GmailAccount(
            inbox_id=inbox.id,
            google_email=inbox.email,
            access_token="token",
            refresh_token="refresh",
        )
    )
    campaign = await make_campaign(
        session,
        sending_days=[0, 1, 2, 3, 4, 5, 6],
        sending_hours_start="00:00",
        sending_hours_end="23:59",
    )
    await make_sequence(session, campaign.id, position=0)
    await session.flush()
    return inbox, campaign


async def _add_slot(session, campaign, inbox, *, email, scheduled_date):
    lead = await make_lead(session, email=email)
    cl = await make_campaign_lead(session, campaign.id, lead.id)
    return lead, await make_queue_slot(
        session, cl.id, inbox.id, scheduled_date=scheduled_date
    )


def _patch_jobs(monkeypatch, session, sends, events):
    def fake_send(**kwargs):
        sends.append(kwargs)
        from app.sender import SendResult

        return SendResult(message_id=f"<{len(sends)}@test>")

    async def fake_webhook(db, event, data):
        events.append((event, data))

    monkeypatch.setattr(jobs_mod, "send_email", fake_send)
    monkeypatch.setattr(jobs_mod, "fire_webhook_event", fake_webhook)
    monkeypatch.setattr(jobs_mod, "AsyncSessionLocal", lambda: _SessionCtx(session))
    monkeypatch.setattr(jobs_mod.time_provider, "now", lambda: NOW)
    # Quota/min-gap compare against UTC ``sent_at``, so freeze the same instant.
    monkeypatch.setattr(jobs_mod.time_provider, "utcnow", lambda: NOW)
    jobs_mod._inbox_auth_cooldown_until.clear()


@pytest.mark.asyncio
async def test_send_job_selects_only_slots_inside_the_day(session, monkeypatch):
    inbox, campaign = await _setup(session)
    inside, _ = await _add_slot(
        session, campaign, inbox, email="inside@test.com", scheduled_date=DAY_START
    )
    previous, _ = await _add_slot(
        session, campaign, inbox, email="previous@test.com",
        scheduled_date=DAY_START - timedelta(microseconds=1),
    )
    future, _ = await _add_slot(
        session, campaign, inbox, email="future@test.com",
        scheduled_date=DAY_START + timedelta(hours=23, minutes=59, seconds=59),
    )

    sends: list[dict] = []
    events: list[tuple[str, dict]] = []
    _patch_jobs(monkeypatch, session, sends, events)

    await jobs_mod.run_send_job()

    sent_leads = (
        await session.execute(select(EmailLog.lead_id).where(EmailLog.inbox_id == inbox.id))
    ).scalars().all()
    assert sent_leads == [inside.id]
    assert previous.id not in sent_leads
    assert future.id not in sent_leads


@pytest.mark.asyncio
async def test_send_slot_job_counts_a_log_at_midnight(session, monkeypatch):
    inbox, campaign = await _setup(session, max_per_day=1)
    lead, slot = await _add_slot(
        session, campaign, inbox, email="counts@test.com",
        scheduled_date=NOW - timedelta(minutes=1),
    )
    other = await make_lead(session, email="earlier@test.com")
    await make_email_log(
        session, other.id, campaign.id, inbox_id=inbox.id, sent_at=DAY_START
    )
    await session.flush()

    sends: list[dict] = []
    events: list[tuple[str, dict]] = []
    _patch_jobs(monkeypatch, session, sends, events)

    await jobs_mod.send_slot_job(slot.id)

    assert sends == []
    assert any(event == "daily_limit" for event, _data in events)
    assert await session.scalar(
        select(func.count(EmailLog.id)).where(EmailLog.lead_id == lead.id)
    ) == 0


@pytest.mark.asyncio
async def test_send_slot_job_ignores_the_previous_day(session, monkeypatch):
    inbox, campaign = await _setup(session, max_per_day=1)
    lead, slot = await _add_slot(
        session, campaign, inbox, email="yesterday@test.com",
        scheduled_date=NOW - timedelta(minutes=1),
    )
    other = await make_lead(session, email="previous-day@test.com")
    await make_email_log(
        session,
        other.id,
        campaign.id,
        inbox_id=inbox.id,
        sent_at=DAY_START - timedelta(microseconds=1),
    )
    await session.flush()

    sends: list[dict] = []
    events: list[tuple[str, dict]] = []
    _patch_jobs(monkeypatch, session, sends, events)

    await jobs_mod.send_slot_job(slot.id)

    assert len(sends) == 1
    assert await session.scalar(
        select(func.count(EmailLog.id)).where(EmailLog.lead_id == lead.id)
    ) == 1


@pytest.mark.asyncio
async def test_scoped_recalc_enqueued_not_global(monkeypatch):
    """app/jobs enqueues scoped per-campaign jobs; never an inline full rebuild."""
    calls = []

    async def fake_enqueue(kind, payload=None, *, dedupe_key=None, max_attempts=3):
        calls.append((kind, payload, dedupe_key))

    monkeypatch.setattr("app.durable_jobs.enqueue_job_in_new_session", fake_enqueue)

    async def fail_global(*a, **k):
        raise AssertionError("global rebuild called")

    monkeypatch.setattr("app.routers.schedule.recalculate_all_campaigns", fail_global)

    await jobs_mod._enqueue_scoped_recalculation([3, 3, 1])

    assert calls == [
        ("recalculate_campaign", {"campaign_id": 1}, "recalculate_campaign:1"),
        ("recalculate_campaign", {"campaign_id": 3}, "recalculate_campaign:3"),
    ]


@pytest.mark.asyncio
async def test_asap_never_sends_an_unwritten_custom_email(session, monkeypatch):
    from app.models import CustomEmailOverride, QueueSlot, Sequence

    inbox, campaign = await _setup(session)
    campaign.custom_sequence_mode = "asap"
    step = (await session.execute(select(Sequence))).scalar_one()
    step.sequence_type = "personalized"
    step.fallback_body = "Writing aid"
    _lead, slot = await _add_slot(
        session, campaign, inbox, email="unwritten@test.com", scheduled_date=NOW
    )
    _lead, written = await _add_slot(
        session, campaign, inbox, email="written@test.com", scheduled_date=NOW
    )
    await make_queue_slot(
        session, slot.campaign_lead_id, inbox.id, sequence_index=1, scheduled_date=NOW
    )
    session.add(CustomEmailOverride(
        campaign_lead_id=written.campaign_lead_id, sequence_id=step.id,
        subject="Hi", body="Written",
    ))
    await session.flush()
    sends: list[dict] = []
    _patch_jobs(monkeypatch, session, sends, [])

    await jobs_mod.send_slot_job(slot.id)
    assert sends == []
    assert (await session.scalar(select(func.count(QueueSlot.id)))) == 1

    await jobs_mod.send_slot_job(written.id)
    assert len(sends) == 1


@pytest.mark.asyncio
async def test_rejected_request_keeps_the_lead_and_waits_a_day(session, monkeypatch):
    """Issue #31: a refused request is not a bounce, and must not retry every scan."""
    from app.sender import SendFailure

    inbox, campaign = await _setup(session)
    campaign.sending_days = [0, 2]  # NOW is a Monday
    lead, slot = await _add_slot(
        session, campaign, inbox, email="rejected@test.com", scheduled_date=NOW
    )
    events: list[tuple[str, dict]] = []
    _patch_jobs(monkeypatch, session, [], events)
    monkeypatch.setattr(
        jobs_mod, "send_email", lambda **_k: SendFailure("request_rejected", "nope")
    )
    await jobs_mod.send_slot_job(slot.id)

    await session.refresh(slot)
    assert slot.scheduled_date == NOW + timedelta(days=2)
    assert [event for event, _data in events] == ["inbox.send_failing"]
    assert (await session.scalar(select(func.count(EmailLog.id)))) == 0
    from app.models import CampaignLead

    enrollment = await session.get(CampaignLead, slot.campaign_lead_id)
    assert enrollment.enrollment_status == "active"
