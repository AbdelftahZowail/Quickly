"""Durable CSV import: staging, progress, resume after a crash, replay safety."""
from __future__ import annotations

import asyncio

import pytest
from fastapi import HTTPException
from sqlalchemy import func, select

import app.csv_import as csv_import
from app.durable_jobs import _handle_csv_import
from app.models import BackgroundJob, CampaignLead, Lead
from app.routers import campaigns as campaigns_router
from tests.conftest import make_campaign, make_campaign_lead, make_lead


class _Upload:
    filename = "leads.csv"

    def __init__(self, data: bytes) -> None:
        self._data = data

    async def read(self) -> bytes:
        return self._data


def _csv(rows: int) -> bytes:
    lines = ["email,name"] + [f"durable{i}@test.com,Lead {i}" for i in range(rows)]
    return ("\n".join(lines) + "\n").encode()


@pytest.fixture(autouse=True)
def _staging(tmp_path, monkeypatch):
    monkeypatch.setenv("QUICKLY_IMPORT_STAGING_DIR", str(tmp_path / "imports"))
    yield


@pytest.fixture(autouse=True)
def _no_background_tasks(monkeypatch):
    async def _noop(*args, **kwargs):
        return None

    monkeypatch.setattr(campaigns_router, "_detect_providers_background", _noop)
    monkeypatch.setattr(campaigns_router, "_run_background_verification", _noop)


async def _queued_job(session, campaign_id: int, rows: int, **overrides) -> BackgroundJob:
    path = csv_import.stage_csv_bytes(_csv(rows))
    payload = {
        "campaign_id": campaign_id,
        "staged_path": str(path),
        "skip_duplicates": True,
        "verify_emails": False,
        "row_offset": 0,
        "added": 0,
        "already_enrolled": 0,
        "duplicates_in_batch": 0,
        "errors": 0,
        "duplicate_leads": [],
        **overrides,
    }
    job = BackgroundJob(kind="csv_import", payload=dict(payload), status="running")
    session.add(job)
    await session.commit()
    job.payload = {**payload, "job_id": job.id}
    await session.commit()
    return job


@pytest.mark.asyncio
async def test_durable_import_completes_and_checkpoints_rows(session, monkeypatch):
    monkeypatch.setattr(csv_import, "IMPORT_BATCH", 2)
    campaign = await make_campaign(session)
    job = await _queued_job(session, campaign.id, 5)

    await _handle_csv_import(session, job.payload)
    await session.commit()

    await session.refresh(job)
    assert job.payload["row_offset"] == 5
    assert job.payload["added"] == 5
    assert job.payload["errors"] == 0
    enrolled = await session.scalar(
        select(func.count(CampaignLead.id)).where(CampaignLead.campaign_id == campaign.id)
    )
    assert enrolled == 5
    assert await session.scalar(select(func.count(Lead.id))) == 5
    # The staged upload is removed once the job owns no more work.
    assert not csv_import.Path(job.payload["staged_path"]).exists()


@pytest.mark.asyncio
async def test_resume_skips_committed_prefix_without_duplicates(session, monkeypatch):
    monkeypatch.setattr(csv_import, "IMPORT_BATCH", 2)
    campaign = await make_campaign(session)
    # The first four rows were committed by the run that crashed.
    for i in range(4):
        lead = await make_lead(session, email=f"durable{i}@test.com", name=f"Lead {i}")
        await make_campaign_lead(session, campaign.id, lead.id)
    await session.commit()

    staged = csv_import.stage_csv_bytes(_csv(6))
    resumed = BackgroundJob(
        kind="csv_import",
        payload={
            "campaign_id": campaign.id,
            "staged_path": str(staged),
            "skip_duplicates": True,
            "verify_emails": False,
            "row_offset": 4,
            "added": 4,
            "already_enrolled": 0,
            "duplicates_in_batch": 0,
            "errors": 0,
            "duplicate_leads": [],
        },
        status="running",
    )
    session.add(resumed)
    await session.commit()
    resumed.payload = {**resumed.payload, "job_id": resumed.id}
    await session.commit()

    await _handle_csv_import(session, resumed.payload)
    await session.commit()
    await session.refresh(resumed)
    assert resumed.payload["row_offset"] == 6
    # Cumulative: four rows committed before the crash, two after it.
    assert resumed.payload["added"] == 6
    enrolled = await session.scalar(
        select(func.count(CampaignLead.id)).where(CampaignLead.campaign_id == campaign.id)
    )
    assert enrolled == 6
    assert await session.scalar(select(func.count(Lead.id))) == 6

    # A crash *between* a batch commit and its checkpoint replays rows 1..4;
    # enrollment is checked per campaign, so nothing is added twice.
    replay_path = csv_import.stage_csv_bytes(_csv(6))
    replay = BackgroundJob(
        kind="csv_import",
        payload={
            "campaign_id": campaign.id,
            "staged_path": str(replay_path),
            "skip_duplicates": True,
            "verify_emails": False,
            "row_offset": 0,
            "added": 0,
            "already_enrolled": 0,
            "duplicates_in_batch": 0,
            "errors": 0,
            "duplicate_leads": [],
        },
        status="running",
    )
    session.add(replay)
    await session.commit()
    replay.payload = {**replay.payload, "job_id": replay.id}
    await session.commit()

    await _handle_csv_import(session, replay.payload)
    await session.commit()
    await session.refresh(replay)
    assert replay.payload["added"] == 0
    assert replay.payload["already_enrolled"] == 6
    enrolled = await session.scalar(
        select(func.count(CampaignLead.id)).where(CampaignLead.campaign_id == campaign.id)
    )
    assert enrolled == 6
    assert await session.scalar(select(func.count(Lead.id))) == 6


@pytest.mark.asyncio
async def test_async_endpoint_queues_job_and_status_reports_progress(session):
    campaign = await make_campaign(session)

    queued = await campaigns_router.import_campaign_leads_async(
        campaign_id=campaign.id,
        file=_Upload(_csv(3)),
        skip_duplicates=True,
        verify_emails=False,
        db=session,
    )
    assert queued["status"] == "queued"

    status = await campaigns_router.import_campaign_leads_status(
        campaign_id=campaign.id, job_id=queued["job_id"], db=session
    )
    assert status["status"] == "queued"
    assert status["row_offset"] == 0

    job = await session.get(BackgroundJob, queued["job_id"])
    await _handle_csv_import(session, job.payload)

    status = await campaigns_router.import_campaign_leads_status(
        campaign_id=campaign.id, job_id=queued["job_id"], db=session
    )
    assert status["row_offset"] == 3
    assert status["added"] == 3
    assert status["total_rows"] == 3

    with pytest.raises(HTTPException):
        await campaigns_router.import_campaign_leads_status(
            campaign_id=campaign.id + 1, job_id=queued["job_id"], db=session
        )


def test_staging_purges_only_old_files(tmp_path, monkeypatch):
    import os
    import time

    monkeypatch.setenv("QUICKLY_IMPORT_STAGING_DIR", str(tmp_path / "imports"))
    fresh = csv_import.stage_csv_bytes(b"email\na@test.com\n")
    old = csv_import.stage_csv_bytes(b"email\nb@test.com\n")
    os.utime(old, (time.time() - 3 * 86400, time.time() - 3 * 86400))

    assert csv_import.purge_stale_staged_imports() == 1
    assert fresh.exists() and not old.exists()

    csv_import.delete_staged_import(fresh)
    assert not fresh.exists()


@pytest.mark.asyncio
async def test_crash_after_commit_before_delete_does_not_retry_against_missing_file(
    session, monkeypatch
):
    """A crash between the final commit and staged-file removal must not fail the retry."""
    campaign = await make_campaign(session)
    job = await _queued_job(session, campaign.id, 5)

    real_delete = csv_import.delete_staged_import
    events: list[str] = []

    def crash_after_commit(path):
        events.append("delete")
        raise RuntimeError("crash between commit and delete")

    monkeypatch.setattr(csv_import, "delete_staged_import", crash_after_commit)

    with pytest.raises(RuntimeError, match="crash between commit and delete"):
        await _handle_csv_import(session, job.payload)

    # final payload/progress was committed BEFORE the staged-file removal
    await session.refresh(job)
    assert job.payload["finalized"] is True
    assert job.payload["row_offset"] == 5
    assert job.payload["added"] == 5

    # retry against the committed job; no missing-file error, no duplicates
    monkeypatch.setattr(csv_import, "delete_staged_import", real_delete)
    await _handle_csv_import(session, job.payload)
    await session.commit()

    enrolled = await session.scalar(
        select(func.count(CampaignLead.id)).where(CampaignLead.campaign_id == campaign.id)
    )
    assert enrolled == 5
    assert await session.scalar(select(func.count(Lead.id))) == 5


@pytest.mark.asyncio
async def test_crash_after_delete_is_recovered_from_committed_progress(
    session, monkeypatch
):
    """Crash after commit AND after staged-file removal still retries cleanly."""
    campaign = await make_campaign(session)
    job = await _queued_job(session, campaign.id, 3)

    real_delete = csv_import.delete_staged_import

    def crash_after_delete(path):
        real_delete(path)
        raise RuntimeError("crash after staged file removed")

    monkeypatch.setattr(csv_import, "delete_staged_import", crash_after_delete)
    with pytest.raises(RuntimeError, match="crash after staged file removed"):
        await _handle_csv_import(session, job.payload)

    staged = job.payload["staged_path"]
    assert not csv_import.Path(staged).exists()
    await session.refresh(job)
    assert job.payload["finalized"] is True

    # retry: staged file is gone, but committed progress proves completion
    monkeypatch.setattr(csv_import, "delete_staged_import", real_delete)
    await _handle_csv_import(session, job.payload)
    await session.commit()

    enrolled = await session.scalar(
        select(func.count(CampaignLead.id)).where(CampaignLead.campaign_id == campaign.id)
    )
    assert enrolled == 3


@pytest.mark.asyncio
async def test_commit_happens_before_delete_and_tasks_after_commit(session, monkeypatch):
    """Ordering: final commit -> staged-file removal -> verification/provider tasks."""
    campaign = await make_campaign(session)
    job = await _queued_job(session, campaign.id, 2, verify_emails=True)

    events: list[str] = []

    real_commit = session.commit

    async def tracked_commit():
        events.append("commit")
        await real_commit()

    monkeypatch.setattr(session, "commit", tracked_commit)

    real_delete = csv_import.delete_staged_import

    def tracked_delete(path):
        events.append("delete")
        real_delete(path)

    monkeypatch.setattr(csv_import, "delete_staged_import", tracked_delete)

    async def _noop_verify(ids):
        events.append("task_verify")

    async def _noop_providers(items):
        events.append("task_providers")

    from app.routers import campaigns as campaigns_router

    monkeypatch.setattr(campaigns_router, "_run_background_verification", _noop_verify)
    monkeypatch.setattr(campaigns_router, "_detect_providers_background", _noop_providers)

    await _handle_csv_import(session, job.payload)
    # let any spawned tasks run
    await asyncio.sleep(0)
    await asyncio.sleep(0)

    delete_idx = events.index("delete")
    last_commit_before_delete = max(i for i, e in enumerate(events[:delete_idx]) if e == "commit")
    assert last_commit_before_delete < delete_idx
    # verification/provider tasks are created only after commit + delete
    for task_event in ("task_verify", "task_providers"):
        if task_event in events:
            assert events.index(task_event) > delete_idx
    assert "task_verify" in events  # verify_emails=True produces verification ids


@pytest.mark.asyncio
async def test_resume_queues_verification_for_committed_prefix(session, monkeypatch):
    """A crash before the verification task must not leave committed rows pending."""
    monkeypatch.setattr(csv_import, "IMPORT_BATCH", 2)
    campaign = await make_campaign(session)
    prefix_ids = []
    for i in range(2):
        lead = await make_lead(session, email=f"durable{i}@test.com", name=f"Lead {i}")
        lead.email_verification_status = "pending"
        await make_campaign_lead(session, campaign.id, lead.id)
        prefix_ids.append(lead.id)
    await session.commit()

    job = await _queued_job(
        session, campaign.id, 4, row_offset=2, added=2, verify_emails=True
    )
    seen: list[int] = []

    async def _capture(ids, **kwargs):
        seen.extend(ids)

    monkeypatch.setattr(campaigns_router, "_run_background_verification", _capture)

    await _handle_csv_import(session, job.payload)
    await asyncio.sleep(0)
    await asyncio.sleep(0)

    assert set(prefix_ids) <= set(seen)


@pytest.mark.asyncio
async def test_finalized_retry_requeues_pending_verification(session, monkeypatch):
    """The final commit may be followed by a crash before the verification task starts."""
    campaign = await make_campaign(session)
    lead = await make_lead(session, email="pending@test.com", name="Pending")
    lead.email_verification_status = "pending"
    await make_campaign_lead(session, campaign.id, lead.id)
    await session.commit()

    job = await _queued_job(session, campaign.id, 0)
    job.payload = {
        **job.payload,
        "finalized": True,
        "verify_emails": True,
    }
    await session.commit()
    seen: list[int] = []

    async def _capture(ids, **kwargs):
        seen.extend(ids)

    monkeypatch.setattr(campaigns_router, "_run_background_verification", _capture)

    await _handle_csv_import(session, job.payload)
    await asyncio.sleep(0)
    await asyncio.sleep(0)

    assert lead.id in seen


@pytest.mark.asyncio
async def test_nul_cell_is_a_row_error_not_a_batch_abort(session, monkeypatch):
    """Postgres rejects NUL; the bad row must not fail the whole batch."""
    monkeypatch.setattr(csv_import, "IMPORT_BATCH", 2)
    campaign = await make_campaign(session)
    data = b"email,name\nok1@test.com,A\nbad\x00one@test.com,B\nok2@test.com,C\n"
    staged = csv_import.stage_csv_bytes(data)
    job = BackgroundJob(
        kind="csv_import",
        payload={
            "campaign_id": campaign.id,
            "staged_path": str(staged),
            "skip_duplicates": True,
            "verify_emails": False,
            "row_offset": 0,
            "added": 0,
            "already_enrolled": 0,
            "duplicates_in_batch": 0,
            "errors": 0,
            "duplicate_leads": [],
        },
        status="running",
    )
    session.add(job)
    await session.commit()
    job.payload = {**job.payload, "job_id": job.id}
    await session.commit()

    await _handle_csv_import(session, job.payload)
    await session.commit()
    await session.refresh(job)
    assert job.payload["added"] == 2
    assert job.payload["errors"] == 1
    assert await session.scalar(select(func.count(Lead.id))) == 2
