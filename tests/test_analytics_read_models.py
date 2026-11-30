"""SQL-aggregated analytics: daily summary, leaderboard and filter caps."""
from datetime import datetime

import pytest
from fastapi import HTTPException

from app.models import EmailOpen, LeadReply
from app.routers.analytics import (
    MAX_CAMPAIGN_FILTER,
    campaign_leaderboard,
    daily_analytics,
    daily_summary,
)
from tests.conftest import (
    make_campaign,
    make_campaign_lead,
    make_email_click,
    make_email_log,
    make_lead,
)


async def _fixture(session):
    camp = await make_campaign(session, name="Alpha")
    other = await make_campaign(session, name="Beta")
    lead1 = await make_lead(session, email="one@test.com")
    lead2 = await make_lead(session, email="two@test.com")
    cl1 = await make_campaign_lead(session, camp.id, lead1.id)
    await make_campaign_lead(session, camp.id, lead2.id)
    await make_campaign_lead(session, other.id, lead2.id)

    log1 = await make_email_log(session, lead1.id, camp.id, sent_at=datetime(2026, 3, 2, 9, 0))
    log2 = await make_email_log(session, lead1.id, camp.id, sent_at=datetime(2026, 3, 3, 9, 0))
    log3 = await make_email_log(session, lead2.id, camp.id, sent_at=datetime(2026, 3, 2, 10, 0))
    log4 = await make_email_log(session, lead2.id, other.id, sent_at=datetime(2026, 3, 2, 11, 0))

    session.add_all([
        EmailOpen(email_log_id=log1.id, opened_at=datetime(2026, 3, 2, 12, 0), ip_address="1.1.1.1"),
        EmailOpen(email_log_id=log1.id, opened_at=datetime(2026, 3, 3, 12, 0), ip_address="1.1.1.1"),
        EmailOpen(email_log_id=log3.id, opened_at=datetime(2026, 3, 2, 12, 0), ip_address="2.2.2.2"),
    ])
    await make_email_click(session, log3.id, ip_address="3.3.3.3", clicked_at=datetime(2026, 3, 2, 13, 0))
    session.add(LeadReply(lead_id=lead1.id, campaign_id=camp.id, replied_at=datetime(2026, 3, 3, 14, 0)))
    await session.flush()
    return camp, other, lead1, lead2, cl1


@pytest.mark.asyncio
async def test_daily_summary_is_one_row_per_day(session):
    await _fixture(session)

    rows = await daily_summary(
        start_date="2026-03-02", end_date="2026-03-03", campaign_id=None, db=session
    )
    by_date = {r["date"]: r for r in rows}
    assert set(by_date) == {"2026-03-02", "2026-03-03"}
    assert by_date["2026-03-02"]["sent"] == 3
    assert by_date["2026-03-02"]["total_opens"] == 2
    assert by_date["2026-03-02"]["unique_opens"] == 2
    assert by_date["2026-03-02"]["total_clicks"] == 1
    assert by_date["2026-03-03"]["sent"] == 1
    assert by_date["2026-03-03"]["total_replies"] == 1


@pytest.mark.asyncio
async def test_daily_summary_respects_campaign_filter(session):
    camp, other, _, _, _ = await _fixture(session)

    rows = await daily_summary(
        start_date="2026-03-02", end_date="2026-03-03", campaign_id=[other.id], db=session
    )
    assert [(r["date"], r["sent"]) for r in rows] == [("2026-03-02", 1)]


@pytest.mark.asyncio
async def test_leaderboard_lists_only_active_campaigns(session):
    camp, other, _, _, _ = await _fixture(session)

    data = await campaign_leaderboard(
        start_date="2026-03-02",
        end_date="2026-03-03",
        page=1,
        page_size=50,
        search=None,
        sort="sent",
        campaign_id=None,
        db=session,
    )
    assert data["total"] == 2
    assert [r["campaign_id"] for r in data["items"]] == [camp.id, other.id]
    alpha = data["items"][0]
    assert alpha["sent"] == 3
    assert alpha["leads"] == 2
    assert alpha["replies"] == 1
    assert alpha["total_opens"] == 3
    assert alpha["unique_opens"] == 2
    assert alpha["total_clicks"] == 1
    assert alpha["pending"] == 0


@pytest.mark.asyncio
async def test_leaderboard_pagination_and_search(session):
    camp, other, _, _, _ = await _fixture(session)

    page2 = await campaign_leaderboard(
        start_date="2026-03-02",
        end_date="2026-03-03",
        page=2,
        page_size=1,
        search=None,
        sort="sent",
        campaign_id=None,
        db=session,
    )
    assert page2["total"] == 2
    assert [r["campaign_id"] for r in page2["items"]] == [other.id]

    searched = await campaign_leaderboard(
        start_date="2026-03-02",
        end_date="2026-03-03",
        page=1,
        page_size=50,
        search="alpha",
        sort="name",
        campaign_id=None,
        db=session,
    )
    assert [r["campaign_name"] for r in searched["items"]] == ["Alpha"]


@pytest.mark.asyncio
async def test_leaderboard_pending_counts_queue_slots(session):
    from app.models import QueueSlot
    from tests.conftest import make_inbox, make_queue_slot

    camp, _, _, _, cl1 = await _fixture(session)
    inbox = await make_inbox(session)
    await make_queue_slot(
        session,
        cl1.id,
        inbox.id,
        sequence_index=1,
        scheduled_date=datetime(2026, 4, 1, 9, 0),
    )

    data = await campaign_leaderboard(
        start_date="2026-03-02",
        end_date="2026-03-03",
        page=1,
        page_size=50,
        search=None,
        sort="sent",
        campaign_id=None,
        db=session,
    )
    assert data["items"][0]["pending"] == 1
    assert data["items"][0]["all_time_sent"] == 3


@pytest.mark.asyncio
async def test_campaign_filter_cap(session):
    too_many = list(range(1, MAX_CAMPAIGN_FILTER + 2))
    with pytest.raises(HTTPException) as exc:
        await daily_analytics(
            start_date="2026-03-02", end_date="2026-03-03", campaign_id=too_many, db=session
        )
    assert exc.value.status_code == 400

    with pytest.raises(HTTPException) as exc:
        await daily_summary(
            start_date="2026-03-02", end_date="2026-03-03", campaign_id=too_many, db=session
        )
    assert exc.value.status_code == 400


@pytest.mark.asyncio
async def test_daily_requires_campaign_selection(session):
    with pytest.raises(HTTPException) as exc:
        await daily_analytics(start_date="2026-03-02", end_date="2026-03-03", campaign_id=None, db=session)
    assert exc.value.status_code == 400
