"""Concurrent dispatch must honour inbox capacity and the min-gap rule.

A slot scan can dispatch a whole batch at once.  The per-slot send job must
serialise on the inbox budget so a burst cannot exceed the effective daily
limit (ramp-up included) or send two messages closer than
``Inbox.wait_minutes_between``.  Skipped slots stay queued; the accounting
assertion is therefore ``sent + pending == due``.
"""
from __future__ import annotations

import asyncio
from datetime import datetime, timedelta
from email.utils import make_msgid

import pytest
import pytest_asyncio
from sqlalchemy import func, select

from app.models import EmailLog, QueueSlot, SmtpAccount
from app.sender import SendResult
from tests.conftest import (
    make_campaign,
    make_campaign_inbox,
    make_campaign_lead,
    make_inbox,
    make_lead,
    make_sequence,
)
from tests.r2_support import (
    make_engine,
    patch_app_database,
    r2_pg_url,
    require_postgres,
    reset_schema,
    session_factory,
)


@pytest_asyncio.fixture
async def db_engine(monkeypatch):
    url = r2_pg_url()
    await require_postgres(url)
    engine = make_engine(url, pool_size=12)
    await reset_schema(engine)
    factory = patch_app_database(monkeypatch, engine)

    import app.jobs as jobs

    monkeypatch.setattr(jobs, "AsyncSessionLocal", factory)
    jobs._inbox_auth_cooldown_until.clear()
    try:
        yield engine
    finally:
        jobs._inbox_auth_cooldown_until.clear()
        await engine.dispose()


async def _due_scene(session, *, inbox_limit: int, wait_minutes: int, slots: int, ramp=False):
    inbox = await make_inbox(
        session,
        email=f"dispatch-{slots}-{wait_minutes}@example.test",
        max_emails_per_day=inbox_limit,
        wait_minutes_between=wait_minutes,
        provider="smtp",
    )
    inbox.max_jitter_seconds = 0
    if ramp:
        inbox.ramp_up_enabled = True
        inbox.ramp_up_start = 1
        inbox.ramp_up_step_size = 1
        inbox.ramp_up_started_at = datetime.utcnow()
    session.add(
        SmtpAccount(
            inbox_id=inbox.id,
            smtp_host="smtp.example.test",
            smtp_port=587,
            smtp_username="r2",
            smtp_password="r2",
            smtp_use_tls=True,
        )
    )
    campaign = await make_campaign(
        session,
        name=f"dispatch-{slots}",
        sending_days=[0, 1, 2, 3, 4, 5, 6],
        sending_hours_start="00:00",
        sending_hours_end="23:59",
    )
    await make_campaign_inbox(session, campaign.id, inbox.id)
    await make_sequence(session, campaign.id, position=0)

    due = datetime.utcnow() - timedelta(minutes=1)
    slot_ids = []
    for index in range(slots):
        lead = await make_lead(session, email=f"dispatch-{inbox.id}-{index}@example.test")
        cl = await make_campaign_lead(session, campaign.id, lead.id)
        slot = QueueSlot(
            campaign_lead_id=cl.id,
            inbox_id=inbox.id,
            sequence_index=0,
            scheduled_date=due + timedelta(milliseconds=index),
            position_in_day=index + 1,
        )
        session.add(slot)
        await session.flush()
        slot_ids.append(slot.id)
    await session.commit()
    return inbox, slot_ids


def _install_send(monkeypatch):
    import time

    import app.jobs as jobs

    sent_at: list[datetime] = []

    def fake_send(**kwargs):
        time.sleep(0.2)  # keep the concurrent window open
        sent_at.append(datetime.utcnow())
        return SendResult(message_id=make_msgid(domain="r2.test"))

    async def fake_webhook(*args, **kwargs):
        return None

    monkeypatch.setattr(jobs, "send_email", fake_send)
    monkeypatch.setattr(jobs, "fire_webhook_event", fake_webhook)
    return sent_at


async def _accounting(engine, inbox_id: int, total: int):
    async with session_factory(engine)() as session:
        sent = int(
            (
                await session.scalar(
                    select(func.count(EmailLog.id)).where(EmailLog.inbox_id == inbox_id)
                )
            )
            or 0
        )
        pending = int(
            (
                await session.scalar(
                    select(func.count(QueueSlot.id)).where(QueueSlot.inbox_id == inbox_id)
                )
            )
            or 0
        )
    assert sent + pending == total, (
        f"sent={sent} + pending={pending} != due={total}; "
        "a dispatched slot must be sent or still queued"
    )
    return sent, pending


@pytest.mark.asyncio
async def test_concurrent_dispatch_respects_effective_daily_limit(db_engine, monkeypatch):
    import app.jobs as jobs

    async with session_factory(db_engine)() as session:
        inbox, slot_ids = await _due_scene(
            session, inbox_limit=5, wait_minutes=0, slots=4, ramp=True
        )
        inbox_id = inbox.id
    _install_send(monkeypatch)

    await asyncio.gather(*(jobs.send_slot_job(slot_id) for slot_id in slot_ids))

    sent, _pending = await _accounting(db_engine, inbox_id, len(slot_ids))
    assert sent <= 1, (
        f"ramped inbox with effective limit 1 sent {sent} messages concurrently"
    )


@pytest.mark.asyncio
async def test_concurrent_dispatch_respects_min_gap(db_engine, monkeypatch):
    import app.jobs as jobs

    async with session_factory(db_engine)() as session:
        inbox, slot_ids = await _due_scene(
            session, inbox_limit=10, wait_minutes=60, slots=3
        )
        inbox_id = inbox.id
    sent_at = _install_send(monkeypatch)

    await asyncio.gather(*(jobs.send_slot_job(slot_id) for slot_id in slot_ids))

    sent, _pending = await _accounting(db_engine, inbox_id, len(slot_ids))
    assert sent <= 1, f"min-gap 60m violated: {sent} sends in one burst"
    ordered = sorted(sent_at)
    for earlier, later in zip(ordered, ordered[1:]):
        assert later - earlier >= timedelta(minutes=60), (
            f"min-gap violation: {later - earlier} between sends"
        )
