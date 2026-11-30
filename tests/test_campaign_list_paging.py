"""Campaign list pagination, search and the lightweight options endpoint."""
from datetime import datetime

import pytest
from fastapi import HTTPException
from sqlalchemy import select

from app.models import Campaign
from app.routers.campaigns import campaign_options, list_campaigns
from tests.conftest import make_campaign, make_email_log, make_lead


async def _campaigns(session, count: int) -> list[Campaign]:
    out = []
    for i in range(count):
        out.append(await make_campaign(session, name=f"Campaign {i:02d}"))
    return out


@pytest.mark.asyncio
async def test_list_is_paginated_with_total(session):
    campaigns = await _campaigns(session, 5)

    first = await list_campaigns(page=1, page_size=2, search=None, sort="priority", db=session)
    assert first["total"] == 5
    assert first["page"] == 1
    assert len(first["items"]) == 2
    assert [c.id for c in first["items"]] == [c.id for c in campaigns[:2]]

    last = await list_campaigns(page=3, page_size=2, search=None, sort="priority", db=session)
    assert len(last["items"]) == 1
    assert last["items"][0].id == campaigns[4].id


@pytest.mark.asyncio
async def test_list_search_and_sort(session):
    await make_campaign(session, name="Alpha launch")
    await make_campaign(session, name="Beta launch")
    await make_campaign(session, name="Alpha follow-up")

    alpha = await list_campaigns(page=1, page_size=50, search="alpha", sort="name", db=session)
    assert alpha["total"] == 2
    assert [c.name for c in alpha["items"]] == ["Alpha follow-up", "Alpha launch"]

    # LIKE wildcards in the query are literal text, not patterns.
    literal = await list_campaigns(page=1, page_size=50, search="%", sort="name", db=session)
    assert literal["total"] == 0


@pytest.mark.asyncio
async def test_list_stats_are_page_scoped(session):
    campaigns = await _campaigns(session, 3)
    lead = await make_lead(session, email="lead@test.com")
    await make_email_log(session, lead.id, campaigns[1].id, sent_at=datetime(2026, 3, 1, 9, 0))
    await make_email_log(session, lead.id, campaigns[1].id, sent_at=datetime(2026, 3, 2, 9, 0))

    data = await list_campaigns(page=1, page_size=50, search=None, sort="priority", db=session)
    by_id = {c.id: c for c in data["items"]}
    assert by_id[campaigns[1].id].stats.emails_sent == 2
    assert by_id[campaigns[0].id].stats.emails_sent == 0


@pytest.mark.asyncio
async def test_options_are_light_and_searchable(session):
    await make_campaign(session, name="Alpha launch")
    await make_campaign(session, name="Beta launch")
    await make_campaign(session, name="Gamma")

    rows = await campaign_options(search=None, limit=2, db=session)
    assert len(rows) == 2
    assert set(rows[0]) == {"id", "name", "paused", "priority"}

    alpha = await campaign_options(search="alpha", limit=10, db=session)
    assert [r["name"] for r in alpha] == ["Alpha launch"]


@pytest.mark.asyncio
async def test_priority_reorder_still_sets_contiguous_priorities(session):
    from app.routers.campaigns import CampaignReorder, reorder_campaigns

    campaigns = await _campaigns(session, 3)
    order = [campaigns[2].id, campaigns[0].id, campaigns[1].id]

    class _NoBackground:
        def add_task(self, *args, **kwargs):
            pass

    await reorder_campaigns(CampaignReorder(campaign_ids=order), _NoBackground(), session)

    priorities = {
        cid: priority
        for cid, priority in (
            await session.execute(select(Campaign.id, Campaign.priority))
        ).all()
    }
    assert [priorities[cid] for cid in order] == [0, 1, 2]
