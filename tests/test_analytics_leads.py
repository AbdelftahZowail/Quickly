"""Distinct-lead analytics aggregate for a date range."""
from datetime import datetime

import pytest
from fastapi import HTTPException

from app.routers.analytics import distinct_lead_count
from tests.conftest import make_campaign, make_email_log, make_lead


@pytest.mark.asyncio
async def test_distinct_leads_counts_once_across_days(session):
    campaign = await make_campaign(session)
    other_campaign = await make_campaign(session, name="Other")
    lead_a = await make_lead(session, email="a@test.com")
    lead_b = await make_lead(session, email="b@test.com")
    lead_c = await make_lead(session, email="c@test.com")

    # lead_a receives mail on two days of the range but counts once.
    await make_email_log(session, lead_a.id, campaign.id, sent_at=datetime(2026, 3, 1, 9, 0))
    await make_email_log(session, lead_a.id, campaign.id, sent_at=datetime(2026, 3, 2, 9, 0))
    await make_email_log(session, lead_b.id, campaign.id, sent_at=datetime(2026, 3, 2, 10, 0))
    # Outside the range / other campaign.
    await make_email_log(session, lead_c.id, campaign.id, sent_at=datetime(2026, 2, 28, 9, 0))
    await make_email_log(session, lead_c.id, other_campaign.id, sent_at=datetime(2026, 3, 2, 9, 0))

    result = await distinct_lead_count(
        start_date="2026-03-01",
        end_date="2026-03-02",
        campaign_id=[campaign.id],
        db=session,
    )

    assert result == {"leads": 2}

    everything = await distinct_lead_count(
        start_date="2026-03-01", end_date="2026-03-02", campaign_id=None, db=session
    )
    assert everything == {"leads": 3}


@pytest.mark.asyncio
async def test_distinct_leads_rejects_bad_dates(session):
    with pytest.raises(HTTPException) as exc:
        await distinct_lead_count(
            start_date="03/01/2026", end_date="2026-03-02", campaign_id=None, db=session
        )
    assert exc.value.status_code == 400
