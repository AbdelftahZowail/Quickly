"""Schedule page read filters: server-side campaign/search, body opt-in."""
from datetime import datetime, timedelta

import pytest

from app.routers.schedule import global_scheduled, global_sent
from tests.conftest import (
    make_campaign,
    make_campaign_lead,
    make_email_log,
    make_inbox,
    make_lead,
    make_queue_slot,
)


@pytest.mark.asyncio
async def test_sent_filters_by_campaign_and_search(session):
    camp_a = await make_campaign(session, name="Alpha")
    camp_b = await make_campaign(session, name="Beta")
    lead = await make_lead(session, email="findme@test.com", name="Find Me")
    other = await make_lead(session, email="other@test.com", name="Other")
    inbox = await make_inbox(session)

    await make_email_log(
        session, lead.id, camp_a.id, inbox_id=inbox.id,
        sent_at=datetime.now() - timedelta(hours=1), subject="Hello",
    )
    await make_email_log(
        session, other.id, camp_b.id, inbox_id=inbox.id,
        sent_at=datetime.now() - timedelta(hours=1), subject="Unrelated",
    )

    by_campaign = await global_sent(
        days_back=7, limit=50, offset=0, include_body=False, include_events=False,
        campaign_id=camp_a.id, q=None, db=session,
    )
    assert [row["log_id"] for row in by_campaign] == [1] or len(by_campaign) == 1
    assert by_campaign[0]["campaign_id"] == camp_a.id

    by_search = await global_sent(
        days_back=7, limit=50, offset=0, include_body=False, include_events=False,
        campaign_id=None, q="findme", db=session,
    )
    assert len(by_search) == 1
    assert by_search[0]["campaign_id"] == camp_a.id
    # The list is body-less unless asked; detail endpoints resolve content.
    assert not by_search[0].get("sequence_body")


@pytest.mark.asyncio
async def test_scheduled_filters_by_campaign(session):
    camp_a = await make_campaign(session, name="Alpha")
    camp_b = await make_campaign(session, name="Beta")
    inbox = await make_inbox(session)
    soon = datetime.now() + timedelta(days=1)

    rows_created = []
    for camp in (camp_a, camp_b):
        lead = await make_lead(session, email=f"lead{camp.id}@test.com")
        cl = await make_campaign_lead(session, camp.id, lead.id)
        await make_queue_slot(session, cl.id, inbox.id, scheduled_date=soon)
        rows_created.append(cl)

    result = await global_scheduled(
        days_ahead=7, limit=50, offset=0, include_body=False,
        campaign_id=camp_b.id, q=None, db=session,
    )
    assert len(result) == 1
    assert result[0]["campaign_id"] == camp_b.id

    searched = await global_scheduled(
        days_ahead=7, limit=50, offset=0, include_body=False,
        campaign_id=None, q=f"lead{camp_a.id}", db=session,
    )
    assert len(searched) == 1
    assert searched[0]["campaign_id"] == camp_a.id


@pytest.mark.asyncio
async def test_sent_pages_are_stable_when_timestamps_tie(session):
    """Identical timestamps must not let a row jump between pages."""
    camp = await make_campaign(session, name="Ties")
    inbox = await make_inbox(session)
    same = datetime(2026, 3, 2, 9, 0)
    for i in range(6):
        lead = await make_lead(session, email=f"tie{i}@test.com")
        await make_email_log(session, lead.id, camp.id, inbox_id=inbox.id, sent_at=same)

    first = await global_sent(
        days_back=0, limit=3, offset=0, include_body=False, include_events=False,
        campaign_id=camp.id, q=None, db=session,
    )
    second = await global_sent(
        days_back=0, limit=3, offset=3, include_body=False, include_events=False,
        campaign_id=camp.id, q=None, db=session,
    )
    ids = [r["log_id"] for r in first] + [r["log_id"] for r in second]
    assert len(ids) == 6
    assert len(set(ids)) == 6


@pytest.mark.asyncio
async def test_scheduled_pages_are_stable_when_dates_tie(session):
    camp = await make_campaign(session, name="Scheduled ties")
    inbox = await make_inbox(session)
    same = datetime.now() + timedelta(days=2)
    for i in range(6):
        lead = await make_lead(session, email=f"slot{i}@test.com")
        cl = await make_campaign_lead(session, camp.id, lead.id)
        await make_queue_slot(session, cl.id, inbox.id, scheduled_date=same)

    first = await global_scheduled(
        days_ahead=0, limit=3, offset=0, include_body=False,
        campaign_id=camp.id, q=None, db=session,
    )
    second = await global_scheduled(
        days_ahead=0, limit=3, offset=3, include_body=False,
        campaign_id=camp.id, q=None, db=session,
    )
    ids = [r["slot_id"] for r in first] + [r["slot_id"] for r in second]
    assert len(ids) == 6
    assert len(set(ids)) == 6
