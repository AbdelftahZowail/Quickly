"""v2.7 response shapes stay the default; v2.8 shapes need explicit flags."""
from datetime import datetime

import httpx
import pytest_asyncio

from tests.conftest import (
    make_campaign,
    make_campaign_lead,
    make_email_log,
    make_inbox,
    make_lead,
    make_queue_slot,
)


@pytest_asyncio.fixture
async def client(session):
    from app.auth import get_current_user
    from app.database import get_db
    from app.main import app

    async def _fake_user():
        return object()

    async def _test_session():
        yield session

    app.dependency_overrides[get_current_user] = _fake_user
    app.dependency_overrides[get_db] = _test_session
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as c:
        yield c
    app.dependency_overrides.pop(get_current_user, None)
    app.dependency_overrides.pop(get_db, None)


async def test_campaign_list_defaults_to_plain_list(client, session):
    await make_campaign(session, name="Alpha")
    await make_campaign(session, name="Beta")

    r = await client.get("/api/campaigns")
    assert r.status_code == 200
    data = r.json()
    assert isinstance(data, list)
    assert [c["name"] for c in data] == ["Alpha", "Beta"]
    assert "stats" in data[0]

    r = await client.get("/api/campaigns?page=1&page_size=2")
    assert r.status_code == 200
    page = r.json()
    assert isinstance(page, dict)
    assert page["total"] == 2
    assert page["page"] == 1
    assert page["page_size"] == 2
    assert [c["name"] for c in page["items"]] == ["Alpha", "Beta"]


async def test_queue_defaults_to_plain_list(client, session):
    inbox = await make_inbox(session)
    campaign = await make_campaign(session)
    lead = await make_lead(session, email="queued@test.com")
    other = await make_lead(session, email="queued2@test.com")
    cl = await make_campaign_lead(session, campaign.id, lead.id)
    cl_other = await make_campaign_lead(session, campaign.id, other.id)
    await make_queue_slot(session, cl.id, inbox.id, scheduled_date=datetime(2026, 3, 2, 9, 0))
    await make_queue_slot(session, cl_other.id, inbox.id, scheduled_date=datetime(2026, 3, 3, 9, 0))

    r = await client.get(f"/api/campaigns/{campaign.id}/queue")
    assert r.status_code == 200
    rows = r.json()
    assert isinstance(rows, list)
    assert [row["scheduled_date"] for row in rows] == ["2026-03-02T09:00:00Z", "2026-03-03T09:00:00Z"]

    r = await client.get(f"/api/campaigns/{campaign.id}/queue?page=1&page_size=1")
    assert r.status_code == 200
    page = r.json()
    assert page["total"] == 2
    assert page["has_more"] is True
    assert len(page["items"]) == 1


async def test_leads_default_includes_detail_fields(client, session):
    campaign = await make_campaign(session)
    lead = await make_lead(session, email="detail@test.com")
    await make_campaign_lead(session, campaign.id, lead.id)

    r = await client.get("/api/leads")
    assert r.status_code == 200
    rows = r.json()
    assert isinstance(rows, list)
    row = rows[0]
    for key in ("custom_data", "pre_send_decision", "pre_send_check", "interactions"):
        assert key in row
    assert row["custom_data"] == {}

    r = await client.get("/api/leads?fields=lean")
    assert r.status_code == 200
    lean = r.json()
    assert isinstance(lean, list)
    assert lean[0]["email"] == "detail@test.com"
    for key in ("custom_data", "interactions", "pre_send_decision"):
        assert key not in lean[0]


async def test_daily_analytics_without_campaign_filter(client, session):
    campaign = await make_campaign(session)
    lead = await make_lead(session, email="analytic@test.com")
    await make_email_log(session, lead.id, campaign.id, sent_at=datetime(2026, 3, 2, 9, 0))

    r = await client.get("/api/analytics/daily?start_date=2026-03-01&end_date=2026-03-03")
    assert r.status_code == 200
    rows = r.json()
    assert isinstance(rows, list)
    assert rows[0]["campaign_id"] == campaign.id
    assert rows[0]["sent"] == 1


async def test_daily_analytics_accepts_many_campaign_ids(client):
    ids = "&".join(f"campaign_id={i}" for i in range(1, 61))
    r = await client.get(
        f"/api/analytics/daily?start_date=2026-03-01&end_date=2026-03-03&{ids}"
    )
    assert r.status_code == 200


async def test_schedule_limit_bounds(client):
    assert (await client.get("/api/schedule/sent?limit=5000")).status_code == 200
    assert (await client.get("/api/schedule/scheduled?limit=5000")).status_code == 200
    assert (await client.get("/api/schedule/sent?limit=5001")).status_code == 422
    assert (await client.get("/api/schedule/scheduled?limit=5001")).status_code == 422


async def test_bulk_endpoints_accept_more_than_5000_ids(client):
    ids = list(range(1_000_000, 1_005_001))
    assert len(ids) > 5000

    r = await client.post("/api/leads/bulk-delete", json={"lead_ids": ids})
    assert r.status_code == 200

    r = await client.post(
        "/api/leads/bulk-status",
        json={"lead_ids": ids, "enrollment_status": "unsubscribed"},
    )
    assert r.status_code == 200

    r = await client.post(
        "/api/leads/bulk-delete-selection",
        json={"lead_ids": ids, "all_selected": False},
    )
    assert r.status_code == 200


async def test_mcp_list_leads_defaults_to_full_list(monkeypatch):
    import json
    import types

    from app import mcp_leads

    calls = []

    class _Response:
        def __init__(self, body):
            self.body = body
            self.is_error = False

        def json(self):
            return self.body

    class _Client:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def get(self, url, headers=None, params=None):
            calls.append((url, params))
            body = (
                [{"id": 1, "custom_data": {}, "interactions": []}]
                if url.endswith("/api/leads")
                else {"items": [{"id": 1}], "total": 1}
            )
            return _Response(body)

    monkeypatch.setattr(mcp_leads, "httpx", types.SimpleNamespace(AsyncClient=_Client))
    monkeypatch.setattr(mcp_leads, "_outbound_headers", lambda ctx: {})

    out = await mcp_leads.list_leads(None, status="active")
    assert calls[-1][0].endswith("/api/leads")
    assert calls[-1][1] == {"status": "active"}
    assert json.loads(out)[0]["custom_data"] == {}

    out = await mcp_leads.list_leads(None, page=1)
    assert calls[-1][0].endswith("/api/leads/page")
    assert calls[-1][1] == {"page": "1", "page_size": "100"}
    assert json.loads(out) == [{"id": 1}]
