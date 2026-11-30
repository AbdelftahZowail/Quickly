"""Tracking retries: same log + IP inside the dedupe window records one event."""
import asyncio

import pytest
from sqlalchemy import func, select

from app.models import EmailClick, EmailOpen, TrackedLink
from app.tracking_events import record_email_click, record_email_open
from tests.conftest import (
    make_campaign,
    make_campaign_lead,
    make_email_log,
    make_inbox,
    make_lead,
)


async def _noop(*args, **kwargs):
    return None


async def _seed(session):
    inbox = await make_inbox(session)
    campaign = await make_campaign(session)
    lead = await make_lead(session)
    await make_campaign_lead(session, campaign.id, lead.id)
    email_log = await make_email_log(session, lead.id, campaign.id, inbox_id=inbox.id)
    await session.flush()
    return email_log


@pytest.mark.asyncio
async def test_duplicate_open_same_ip_is_recorded_once(session, monkeypatch):
    monkeypatch.setattr("app.tracking_events.fire_webhook_event", _noop)
    email_log = await _seed(session)
    token = email_log.open_token or str(email_log.id)

    assert await record_email_open(session, token, "9.9.9.9") is True
    assert await record_email_open(session, token, "9.9.9.9") is False
    count = await session.scalar(
        select(func.count(EmailOpen.id)).where(EmailOpen.email_log_id == email_log.id)
    )
    assert count == 1

    # A different client is a real second open.
    assert await record_email_open(session, token, "8.8.8.8") is True
    count = await session.scalar(
        select(func.count(EmailOpen.id)).where(EmailOpen.email_log_id == email_log.id)
    )
    assert count == 2


@pytest.mark.asyncio
async def test_duplicate_click_same_ip_is_recorded_once(session, monkeypatch):
    monkeypatch.setattr("app.tracking_events.fire_webhook_event", _noop)
    email_log = await _seed(session)
    session.add(
        TrackedLink(
            email_log_id=email_log.id,
            token="dedupe-click-token",
            original_url="https://example.com/landing",
        )
    )
    await session.flush()

    assert await record_email_click(session, "dedupe-click-token", "9.9.9.9") is True
    assert await record_email_click(session, "dedupe-click-token", "9.9.9.9") is False
    count = await session.scalar(
        select(func.count(EmailClick.id)).where(EmailClick.email_log_id == email_log.id)
    )
    assert count == 1


@pytest.mark.asyncio
async def test_concurrent_retry_is_serialized_on_postgres(session, engine, monkeypatch):
    """Two overlapping requests for the same log+IP must still record one event."""
    if engine.dialect.name != "postgresql":
        pytest.skip("SELECT ... FOR UPDATE is a Postgres behavior")
    from sqlalchemy.ext.asyncio import async_sessionmaker

    from app.models import EmailLog

    monkeypatch.setattr("app.tracking_events.fire_webhook_event", _noop)
    email_log = await _seed(session)
    await session.commit()
    token = email_log.open_token or str(email_log.id)
    log_id = email_log.id

    factory = async_sessionmaker(engine, expire_on_commit=False)
    async with factory() as holder:
        # The first request is inside its check-then-insert when the retry lands.
        await holder.execute(select(EmailLog.id).where(EmailLog.id == log_id).with_for_update())
        async with factory() as retry:
            task = asyncio.create_task(record_email_open(retry, token, "9.9.9.9"))
            await asyncio.sleep(0.2)
            assert not task.done(), "retry must wait for the in-flight event"
            holder.add(EmailOpen(email_log_id=log_id, ip_address="9.9.9.9"))
            await holder.commit()
            assert await task is False

    count = await session.scalar(
        select(func.count(EmailOpen.id)).where(EmailOpen.email_log_id == log_id)
    )
    assert count == 1
