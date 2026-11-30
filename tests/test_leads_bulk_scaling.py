"""Lead list leanness and set-based bulk selection."""
import pytest
from fastapi import BackgroundTasks

from app.routers.leads import (
    MAX_SELECTION_IDS,
    bulk_delete_leads_selection,
    bulk_update_lead_status,
    list_leads,
    list_leads_page,
)
from app.schemas import LeadBulkStatusRequest, LeadSelectionFilters, LeadSelectionRequest
from tests.conftest import make_campaign, make_campaign_lead, make_lead


@pytest.mark.asyncio
async def test_list_rows_omit_detail_fields(session):
    camp = await make_campaign(session)
    lead = await make_lead(session, email="lean@test.com", name="Lean")
    await make_campaign_lead(session, camp.id, lead.id)

    page = await list_leads_page(
        status=None, bad_only=False, interest=None, q=None, page=1, page_size=10, db=session
    )
    assert page["total"] == 1
    row = page["items"][0]
    data = row.model_dump()
    assert "interactions" not in data
    assert "custom_data" not in data
    assert data["campaigns"][0]["campaign_id"] == camp.id
    assert data["campaigns"][0]["campaign_name"] == camp.name


@pytest.mark.asyncio
async def test_unpaged_list_is_capped(session):
    for i in range(5):
        await make_lead(session, email=f"cap{i}@test.com")
    rows = await list_leads(limit=3, status=None, bad_only=False, interest=None, q=None, db=session)
    assert len(rows) == 3


@pytest.mark.asyncio
async def test_bulk_status_applies_filter_in_sql(session):
    camp = await make_campaign(session)
    keep = await make_lead(session, email="keep@test.com", name="Keep")
    move = await make_lead(session, email="move@test.com", name="Move")
    cl_keep = await make_campaign_lead(session, camp.id, keep.id)
    cl_move = await make_campaign_lead(session, camp.id, move.id)
    cl_keep.enrollment_status = "active"
    cl_move.enrollment_status = "active"
    await session.flush()

    res = await bulk_update_lead_status(
        LeadBulkStatusRequest(
            all_selected=True,
            filters=LeadSelectionFilters(q="move"),
            enrollment_status="unsubscribed",
        ),
        BackgroundTasks(),
        session,
    )
    assert res["updated"] == 1

    await session.refresh(cl_move)
    await session.refresh(cl_keep)
    assert cl_move.enrollment_status == "unsubscribed"
    assert cl_keep.enrollment_status == "active"


@pytest.mark.asyncio
async def test_bulk_delete_selection_excludes_ids(session):
    camp = await make_campaign(session)
    keep = await make_lead(session, email="keep@test.com")
    drop1 = await make_lead(session, email="drop1@test.com")
    drop2 = await make_lead(session, email="drop2@test.com")
    for lead in (keep, drop1, drop2):
        await make_campaign_lead(session, camp.id, lead.id)

    res = await bulk_delete_leads_selection(
        LeadSelectionRequest(
            all_selected=True,
            filters=LeadSelectionFilters(),
            excluded_ids=[keep.id],
        ),
        BackgroundTasks(),
        session,
    )
    assert res["deleted"] == 2

    from sqlalchemy import select

    from app.models import Lead

    remaining = (await session.execute(select(Lead.email))).scalars().all()
    assert remaining == ["keep@test.com"]


@pytest.mark.asyncio
async def test_explicit_selection_is_capped(session):
    from fastapi import HTTPException

    from app.routers.leads import _selection_subquery

    too_many = LeadSelectionRequest(lead_ids=list(range(1, MAX_SELECTION_IDS + 2)))
    with pytest.raises(HTTPException) as exc:
        _selection_subquery(too_many)
    assert exc.value.status_code == 400
