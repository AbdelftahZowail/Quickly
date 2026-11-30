"""Queue and sent-history pagination for a single campaign."""
from datetime import datetime

import pytest

from app.models import LeadReply
from app.routers.campaigns import (
    list_queue,
    list_sent_emails_page,
    queue_summary,
)
from tests.conftest import (
    make_campaign,
    make_campaign_lead,
    make_email_log,
    make_inbox,
    make_lead,
    make_queue_slot,
    make_sequence,
)


@pytest.mark.asyncio
async def test_queue_page_returns_one_page_and_total(session):
    inbox = await make_inbox(session)
    campaign = await make_campaign(session)
    await make_sequence(session, campaign.id, position=0)
    slots = []
    for day in (2, 3, 4):
        lead = await make_lead(session, email=f"lead{day}@test.com")
        cl = await make_campaign_lead(session, campaign.id, lead.id)
        slots.append(
            await make_queue_slot(
                session, cl.id, inbox.id, scheduled_date=datetime(2026, 3, day, 9, 0)
            )
        )

    page = await list_queue(campaign.id, page=1, page_size=2, lead_email="", db=session)

    assert page["total"] == 3
    assert page["page"] == 1
    assert page["has_more"] is True
    assert [item["slot_id"] for item in page["items"]] == [slots[0].id, slots[1].id]

    last = await list_queue(campaign.id, page=2, page_size=2, lead_email="", db=session)
    assert last["has_more"] is False
    assert [item["slot_id"] for item in last["items"]] == [slots[2].id]


@pytest.mark.asyncio
async def test_queue_page_filters_by_lead_email(session):
    inbox = await make_inbox(session)
    campaign = await make_campaign(session)
    await make_sequence(session, campaign.id, position=0)
    wanted = await make_lead(session, email="wanted@test.com")
    other = await make_lead(session, email="other@test.com")
    cl_wanted = await make_campaign_lead(session, campaign.id, wanted.id)
    cl_other = await make_campaign_lead(session, campaign.id, other.id)
    await make_queue_slot(session, cl_wanted.id, inbox.id)
    await make_queue_slot(
        session,
        cl_other.id,
        inbox.id,
        scheduled_date=datetime(2026, 3, 3, 9, 0),
    )

    page = await list_queue(
        campaign.id, page=1, page_size=100, lead_email="wanted@test.com", db=session
    )

    assert page["total"] == 1
    assert [item["lead_email"] for item in page["items"]] == ["wanted@test.com"]


@pytest.mark.asyncio
async def test_queue_summary_reports_gap_and_load(session):
    inbox = await make_inbox(session)
    campaign = await make_campaign(session)
    await make_sequence(session, campaign.id, position=0)
    await make_sequence(session, campaign.id, position=1, wait_days_after_previous=7)

    started = await make_lead(session, email="started@test.com")
    cl_started = await make_campaign_lead(session, campaign.id, started.id)
    await make_email_log(session, started.id, campaign.id, sequence_index=0)
    await make_queue_slot(
        session,
        cl_started.id,
        inbox.id,
        sequence_index=1,
        scheduled_date=datetime(2026, 3, 10, 9, 0),
    )

    skipped = await make_lead(session, email="skipped@test.com")
    cl_skipped = await make_campaign_lead(session, campaign.id, skipped.id)
    await make_queue_slot(
        session,
        cl_skipped.id,
        inbox.id,
        sequence_index=1,
        scheduled_date=datetime(2026, 3, 2, 9, 0),
    )

    summary = await queue_summary(campaign.id, db=session)

    assert summary["total_slots"] == 2
    assert summary["first_scheduled_date"] == "2026-03-02"
    assert summary["last_scheduled_date"] == "2026-03-10"
    assert summary["incomplete_leads"] == 1
    assert summary["total_leads"] == 2
    assert summary["slots_per_inbox"] == [
        {"inbox_id": inbox.id, "inbox_email": inbox.email, "count": 2}
    ]
    assert [d["date"] for d in summary["slots_per_day"]] == ["2026-03-02", "2026-03-10"]


@pytest.mark.asyncio
async def test_sent_page_returns_one_page_and_total(session):
    inbox = await make_inbox(session)
    campaign = await make_campaign(session)
    for day in (2, 3, 4):
        lead = await make_lead(session, email=f"sent{day}@test.com")
        await make_campaign_lead(session, campaign.id, lead.id)
        await make_email_log(
            session,
            lead.id,
            campaign.id,
            inbox_id=inbox.id,
            sent_at=datetime(2026, 3, day, 9, 0),
        )

    page = await list_sent_emails_page(
        campaign.id, page=1, page_size=2, lead_email="", db=session
    )

    assert page["total"] == 3
    assert page["has_more"] is True
    assert len(page["items"]) == 2
    # Newest first.
    assert page["items"][0]["lead_email"] == "sent4@test.com"

    last = await list_sent_emails_page(
        campaign.id, page=2, page_size=2, lead_email="", db=session
    )
    assert last["has_more"] is False
    assert [i["lead_email"] for i in last["items"]] == ["sent2@test.com"]


async def _sent_fixture(session):
    """One campaign with a row for every Sent Emails filter."""
    inbox = await make_inbox(session)
    campaign = await make_campaign(session)
    rows = {}

    async def add(key, *, email, sent_at, opened=False, clicked=False,
                  interest=None, enrollment="active"):
        lead = await make_lead(session, email=email)
        cl = await make_campaign_lead(session, campaign.id, lead.id)
        cl.enrollment_status = enrollment
        cl.interest_status = interest
        log = await make_email_log(
            session, lead.id, campaign.id, inbox_id=inbox.id, sent_at=sent_at
        )
        log.opened = opened
        log.clicked = clicked
        await session.flush()
        rows[key] = (lead, log)
        return lead, log

    await add(
        "opened_replied_interested", email="one@test.com",
        sent_at=datetime(2026, 3, 5, 9, 0), opened=True, clicked=True,
        interest="interested",
    )
    await add(
        "opened_bounced", email="two@test.com",
        sent_at=datetime(2026, 3, 4, 9, 0), opened=True, enrollment="bounced",
    )
    await add(
        "not_opened_unsubscribed", email="three@test.com",
        sent_at=datetime(2026, 3, 3, 9, 0), enrollment="unsubscribed",
    )
    await add("not_opened", email="four@test.com", sent_at=datetime(2026, 3, 2, 9, 0))

    session.add(
        LeadReply(
            lead_id=rows["opened_replied_interested"][0].id,
            campaign_id=campaign.id,
            replied_at=datetime(2026, 3, 5, 10, 0),
        )
    )
    await session.flush()
    return campaign, rows


@pytest.mark.asyncio
async def test_sent_page_filters_match_display_semantics(session):
    campaign, rows = await _sent_fixture(session)

    async def page(filter_name):
        return await list_sent_emails_page(
            campaign.id, page=1, page_size=100, lead_email="", filter=filter_name, db=session
        )

    assert (await page("all"))["total"] == 4
    assert (await page("opened"))["total"] == 2
    assert (await page("not_opened"))["total"] == 2
    assert (await page("clicked"))["total"] == 1
    assert (await page("replied"))["total"] == 1
    assert (await page("interested"))["total"] == 1
    assert (await page("bounced"))["total"] == 1
    assert (await page("unsubscribed"))["total"] == 1

    opened = await page("opened")
    assert [item["log_id"] for item in opened["items"]] == [
        rows["opened_replied_interested"][1].id,
        rows["opened_bounced"][1].id,
    ]
    by_email = {item["lead_email"]: item for item in opened["items"]}
    assert by_email["one@test.com"]["replied"] is True
    assert by_email["two@test.com"]["replied"] is False


@pytest.mark.asyncio
async def test_sent_page_paginates_within_a_filter(session):
    campaign, _rows = await _sent_fixture(session)

    first = await list_sent_emails_page(
        campaign.id, page=1, page_size=1, lead_email="", filter="opened", db=session
    )
    second = await list_sent_emails_page(
        campaign.id, page=2, page_size=1, lead_email="", filter="opened", db=session
    )

    assert first["total"] == second["total"] == 2
    assert first["has_more"] is True
    assert second["has_more"] is False
    assert first["items"][0]["lead_email"] == "one@test.com"
    assert second["items"][0]["lead_email"] == "two@test.com"


@pytest.mark.asyncio
async def test_sent_page_replied_flag_only_maps_page_rows(session):
    inbox = await make_inbox(session)
    campaign = await make_campaign(session)
    replied_lead = await make_lead(session, email="replied@test.com")
    plain_lead = await make_lead(session, email="plain@test.com")
    await make_campaign_lead(session, campaign.id, replied_lead.id)
    await make_campaign_lead(session, campaign.id, plain_lead.id)
    await make_email_log(
        session, plain_lead.id, campaign.id, inbox_id=inbox.id,
        sent_at=datetime(2026, 3, 5, 9, 0),
    )
    await make_email_log(
        session, replied_lead.id, campaign.id, inbox_id=inbox.id,
        sent_at=datetime(2026, 3, 4, 9, 0),
    )
    session.add(
        LeadReply(
            lead_id=replied_lead.id,
            campaign_id=campaign.id,
            replied_at=datetime(2026, 3, 4, 10, 0),
        )
    )
    await session.flush()

    newest = await list_sent_emails_page(
        campaign.id, page=1, page_size=1, lead_email="", filter="all", db=session
    )
    older = await list_sent_emails_page(
        campaign.id, page=2, page_size=1, lead_email="", filter="all", db=session
    )

    assert newest["items"][0]["lead_email"] == "plain@test.com"
    assert newest["items"][0]["replied"] is False
    assert older["items"][0]["lead_email"] == "replied@test.com"
    assert older["items"][0]["replied"] is True
