"""Bounded retention: old tracking/notification rows are removed, recent kept."""
from datetime import datetime, timedelta

import pytest
from sqlalchemy import func, select

from app.models import EmailClick, EmailOpen, Notification, User
from app.retention import run_retention_sweep
from tests.conftest import (
    make_campaign,
    make_campaign_lead,
    make_email_click,
    make_email_log,
    make_inbox,
    make_lead,
)


@pytest.mark.asyncio
async def test_retention_sweeps_only_old_rows(session):
    now = datetime.utcnow()
    inbox = await make_inbox(session)
    campaign = await make_campaign(session)
    lead = await make_lead(session)
    await make_campaign_lead(session, campaign.id, lead.id)
    email_log = await make_email_log(session, lead.id, campaign.id, inbox_id=inbox.id)

    session.add_all(
        [
            EmailOpen(
                email_log_id=email_log.id,
                ip_address="1.1.1.1",
                opened_at=now - timedelta(days=400),
            ),
            EmailOpen(
                email_log_id=email_log.id,
                ip_address="2.2.2.2",
                opened_at=now - timedelta(days=1),
            ),
        ]
    )
    await make_email_click(
        session, email_log.id, ip_address="1.1.1.1", clicked_at=now - timedelta(days=400)
    )
    await make_email_click(
        session, email_log.id, ip_address="2.2.2.2", clicked_at=now - timedelta(days=1)
    )

    user = User(username="ret", email="ret@example.com", password_hash="x")
    session.add(user)
    await session.flush()
    session.add_all(
        [
            Notification(
                user_id=user.id,
                event_type="email.sent",
                title="old",
                message="old",
                created_at=now - timedelta(days=120),
            ),
            Notification(
                user_id=user.id,
                event_type="email.sent",
                title="new",
                message="new",
                created_at=now - timedelta(days=1),
            ),
        ]
    )
    await session.commit()

    result = await run_retention_sweep(session, now=now)

    assert result == {"opens": 1, "clicks": 1, "notifications": 1}
    assert await session.scalar(select(func.count(EmailOpen.id))) == 1
    assert await session.scalar(select(func.count(EmailClick.id))) == 1
    assert await session.scalar(select(func.count(Notification.id))) == 1
    assert await session.scalar(select(Notification.title)) == "new"


def test_invalid_retention_batch_env_does_not_crash(monkeypatch, caplog):
    import importlib
    import logging

    import app.retention as retention

    monkeypatch.setenv("QUICKLY_RETENTION_BATCH", "not-a-number")
    with caplog.at_level(logging.WARNING, logger="quickly.retention"):
        reloaded = importlib.reload(retention)
    assert reloaded.RETENTION_BATCH == 5000  # default
    assert any("QUICKLY_RETENTION_BATCH" in r.message for r in caplog.records)


def test_retention_batch_stays_bounded(monkeypatch):
    import importlib

    import app.retention as retention

    monkeypatch.setenv("QUICKLY_RETENTION_BATCH", "0")
    reloaded = importlib.reload(retention)
    assert reloaded.RETENTION_BATCH >= 1

    monkeypatch.setenv("QUICKLY_RETENTION_BATCH", "-100")
    reloaded = importlib.reload(retention)
    assert reloaded.RETENTION_BATCH >= 1

    monkeypatch.setenv("QUICKLY_RETENTION_BATCH", "250")
    reloaded = importlib.reload(retention)
    assert reloaded.RETENTION_BATCH == 250


def test_invalid_retention_day_envs_do_not_crash(monkeypatch):
    import importlib

    import app.retention as retention

    monkeypatch.setenv("QUICKLY_TRACKING_RETENTION_DAYS", "soon")
    monkeypatch.setenv("QUICKLY_NOTIFICATION_RETENTION_DAYS", "1.5")
    reloaded = importlib.reload(retention)
    assert reloaded.TRACKING_RETENTION_DAYS == 365
    assert reloaded.NOTIFICATION_RETENTION_DAYS == 90


def test_empty_retention_envs_use_defaults(monkeypatch):
    import importlib

    import app.retention as retention

    monkeypatch.setenv("QUICKLY_RETENTION_BATCH", "")
    monkeypatch.setenv("QUICKLY_TRACKING_RETENTION_DAYS", "  ")
    reloaded = importlib.reload(retention)
    assert reloaded.RETENTION_BATCH == 5000
    assert reloaded.TRACKING_RETENTION_DAYS == 365
