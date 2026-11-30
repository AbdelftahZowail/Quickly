"""Streaming exports, batched CSV import and provider-domain caching."""
import asyncio
import csv
import io
from datetime import datetime

import pytest

from app.email_provider import clear_domain_cache, detect_provider_for_email
from app.models import CampaignLead, Lead
from app.csv_import import IMPORT_BATCH
from app.routers.campaigns import export_campaign_leads, import_campaign_leads
from app.routers.leads import export_leads_csv
from tests.conftest import (
    make_campaign,
    make_campaign_lead,
    make_email_log,
    make_lead,
)


async def _consume(response) -> str:
    parts = []
    async for chunk in response.body_iterator:
        parts.append(chunk.decode() if isinstance(chunk, bytes) else chunk)
    return "".join(parts)


@pytest.mark.asyncio
async def test_global_export_streams_header_and_rows(session):
    camp = await make_campaign(session, name="Alpha")
    lead = await make_lead(session, email="exp@test.com", name="Exp")
    lead.custom_data = {"source": "web", "score": 7}
    await session.flush()
    await make_campaign_lead(session, camp.id, lead.id)
    await make_email_log(session, lead.id, camp.id, sent_at=datetime(2026, 3, 1, 9, 0))

    response = await export_leads_csv(status=None, bad_only=False, interest=None, q=None, db=session)
    text = await _consume(response)
    rows = list(csv.reader(io.StringIO(text)))
    header, body = rows[0], rows[1:]
    assert {"id", "email", "name", "campaigns", "enrollments_json", "enrolled_earliest"} <= set(header)
    assert {"source", "score"} <= set(header)
    assert len(body) == 1
    record = dict(zip(header, body[0]))
    assert record["email"] == "exp@test.com"
    assert record["campaigns"] == "Alpha"
    assert record["source"] == "web"


@pytest.mark.asyncio
async def test_campaign_export_streams_batches(session):
    camp = await make_campaign(session, name="Beta")
    for i in range(3):
        lead = await make_lead(session, email=f"c{i}@test.com", name=f"C{i}")
        await make_campaign_lead(session, camp.id, lead.id)

    response = await export_campaign_leads(
        campaign_id=camp.id, verification_status=None, status=None, interest=None, db=session
    )
    text = await _consume(response)
    rows = list(csv.reader(io.StringIO(text)))
    assert len(rows) == 4
    assert rows[0][0] == "email"
    assert sorted(r[0] for r in rows[1:]) == ["c0@test.com", "c1@test.com", "c2@test.com"]


class _Upload:
    def __init__(self, data: bytes):
        self._data = data
        self.filename = "leads.csv"

    async def read(self):
        return self._data


@pytest.mark.asyncio
async def test_import_processes_more_than_one_batch(session):
    camp = await make_campaign(session, name="Batch")
    total = IMPORT_BATCH + 7
    lines = ["email,name"] + [f"batch{i}@test.com,Lead {i}" for i in range(total)]
    upload = _Upload(("\n".join(lines) + "\n").encode())

    result = await import_campaign_leads(
        campaign_id=camp.id, file=upload, skip_duplicates=True, verify_emails=False, db=session
    )
    assert result["added"] == total
    assert result["errors"] == 0
    from sqlalchemy import func, select

    enrolled = await session.scalar(
        select(func.count(CampaignLead.id)).where(CampaignLead.campaign_id == camp.id)
    )
    assert enrolled == total
    stored = await session.scalar(select(func.count(Lead.id)))
    assert stored == total


@pytest.mark.asyncio
async def test_import_preview_streams_without_writing(session):
    camp = await make_campaign(session, name="Preview")
    upload = _Upload(b"email,name\na@test.com,A\nb@test.com,B\na@test.com,A\n")

    result = await import_campaign_leads(
        campaign_id=camp.id, file=upload, skip_duplicates=True, verify_emails=False,
        confirm_only=True, db=session,
    )
    assert result["preview"] is True
    assert result["total_valid"] == 2
    assert result["flagged"]["duplicates_in_batch"] == 1

    from sqlalchemy import func, select

    assert await session.scalar(select(func.count(Lead.id))) == 0


@pytest.mark.asyncio
async def test_provider_detection_caches_by_domain(monkeypatch):
    clear_domain_cache()
    calls = []

    def _fake_sync(email: str):
        calls.append(email)
        return "Google Workspace"

    monkeypatch.setattr("app.email_provider._sync_detect_provider", _fake_sync)

    first = await detect_provider_for_email("one@example.com")
    second = await detect_provider_for_email("two@example.com")
    third = await detect_provider_for_email("x@other.com")

    assert first == second == third == "Google Workspace"
    assert len(calls) == 2
    clear_domain_cache()


@pytest.mark.asyncio
async def test_provider_detection_retries_after_failed_lookup(monkeypatch):
    """A DNS failure is transient; it must not be cached as a permanent answer."""
    clear_domain_cache()
    calls = []

    def _flaky_sync(email: str):
        calls.append(email)
        return None if len(calls) == 1 else "Office 365"

    monkeypatch.setattr("app.email_provider._sync_detect_provider", _flaky_sync)

    assert await detect_provider_for_email("a@retry.com") is None
    assert await detect_provider_for_email("b@retry.com") == "Office 365"
    assert len(calls) == 2
    clear_domain_cache()


@pytest.mark.asyncio
async def test_unparseable_csv_returns_400_not_500(session):
    """A field past the csv module's limit must surface as a client error."""
    camp = await make_campaign(session, name="Broken")
    huge = "a" * 200_000
    upload = _Upload(f"email,name\n{huge}@x.com,Big\n".encode())

    from fastapi import HTTPException

    with pytest.raises(HTTPException) as exc:
        await import_campaign_leads(
            campaign_id=camp.id, file=upload, skip_duplicates=True, verify_emails=False, db=session
        )
    assert exc.value.status_code == 400

    with pytest.raises(HTTPException) as exc:
        await import_campaign_leads(
            campaign_id=camp.id, file=_Upload(upload._data), skip_duplicates=True,
            verify_emails=False, confirm_only=True, db=session,
        )
    assert exc.value.status_code == 400


@pytest.mark.asyncio
async def test_import_counts_oversized_email_as_row_error(session):
    camp = await make_campaign(session, name="Oversize")
    long_email = "x" * 250 + "@" + "y" * 20 + ".com"  # > 255 chars
    upload = _Upload(
        f"email,name\n{long_email},Long\nok@test.com,OK\n".encode()
    )

    result = await import_campaign_leads(
        campaign_id=camp.id, file=upload, skip_duplicates=True, verify_emails=False, db=session
    )
    assert result["added"] == 1
    assert result["errors"] == 1
    assert result["total_rows"] == 2
    from sqlalchemy import func, select

    assert await session.scalar(select(func.count(Lead.id))) == 1
