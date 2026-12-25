"""Queue invariant audit: injected corruption, bounded report and snapshots."""
from __future__ import annotations

from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest
from sqlalchemy import func, select, text

from app import queue_audit
from app.app_settings import (
    GLOBAL_RECALC_FINISHED_AT_KEY,
    get_setting,
    put_setting,
)
from app.models import BackgroundJob, CampaignLead, QueueIncident, QueueSlot
from tests.conftest import (
    make_campaign,
    make_campaign_inbox,
    make_campaign_lead,
    make_email_log,
    make_inbox,
    make_lead,
    make_queue_slot,
    make_sequence,
)


async def _scheduled_campaign(session, name="Audit Campaign", **kwargs):
    """Campaign that accepts any future day, any hour, in UTC."""
    campaign = await make_campaign(session, name=name, **kwargs)
    campaign.sending_days = [0, 1, 2, 3, 4, 5, 6]
    campaign.sending_hours_start = "00:00"
    campaign.sending_hours_end = "23:59"
    campaign.timezone = "UTC"
    await session.flush()
    return campaign


async def _fresh_rebuild(session):
    await put_setting(
        session, GLOBAL_RECALC_FINISHED_AT_KEY, datetime.utcnow().isoformat() + "Z"
    )


def _future_slot(days: int = 1, hour: int = 10) -> datetime:
    return (datetime.utcnow() + timedelta(days=days)).replace(
        hour=hour, minute=0, second=0, microsecond=0
    )


async def _one_step_campaign(session, *, email="audit-inbox@example.com", max_per_day=50, wait=0):
    campaign = await _scheduled_campaign(session)
    inbox = await make_inbox(
        session, email=email, max_emails_per_day=max_per_day, wait_minutes_between=wait
    )
    await make_campaign_inbox(session, campaign.id, inbox.id)
    await make_sequence(session, campaign.id, position=0)
    lead = await make_lead(session, email=f"lead-{email}")
    cl = await make_campaign_lead(session, campaign.id, lead.id)
    return campaign, inbox, cl


async def _clean_queue(session):
    campaign, inbox, cl = await _one_step_campaign(session)
    await make_queue_slot(session, cl.id, inbox.id, sequence_index=0, scheduled_date=_future_slot())
    await _fresh_rebuild(session)
    return campaign, inbox, cl


@pytest.mark.asyncio
async def test_clean_queue_has_no_violations(session):
    await _clean_queue(session)

    report = await queue_audit.run_audit(session)

    assert report["ok"] is True
    assert report["violated"] is False
    assert report["codes"] == []
    assert set(report) >= {"ok", "violated", "severity", "total", "violations", "codes", "truncated", "generated_at"}


@pytest.mark.asyncio
async def test_deleting_half_a_campaign_slots_reports_missing_next_step(session):
    campaign = await _scheduled_campaign(session)
    inbox = await make_inbox(session, email="missing@example.com", wait_minutes_between=0)
    await make_campaign_inbox(session, campaign.id, inbox.id)
    await make_sequence(session, campaign.id, position=0)
    await make_sequence(session, campaign.id, position=1, wait_days_after_previous=0)

    leads = []
    for index in range(2):
        lead = await make_lead(session, email=f"missing-{index}@example.com")
        cl = await make_campaign_lead(session, campaign.id, lead.id)
        leads.append((lead, cl))
        await make_queue_slot(session, cl.id, inbox.id, 0, _future_slot(1))
        await make_queue_slot(session, cl.id, inbox.id, 1, _future_slot(2))

    # Corrupt: remove every slot of the second lead.
    await session.execute(
        QueueSlot.__table__.delete().where(QueueSlot.campaign_lead_id == leads[1][1].id)
    )
    await session.commit()
    await _fresh_rebuild(session)

    report = await queue_audit.run_audit(session)

    assert "missing_next_step" in report["codes"]
    assert report["violations"]["missing_next_step"] >= 1


@pytest.mark.asyncio
async def test_follow_up_beyond_the_horizon_is_not_missing(session, monkeypatch):
    """Only steps inside the horizon can be missing; a later follow-up is deferred."""
    campaign = await _scheduled_campaign(session)
    inbox = await make_inbox(session, email="horizon@example.com", wait_minutes_between=0)
    await make_campaign_inbox(session, campaign.id, inbox.id)
    await make_sequence(session, campaign.id, position=0)
    await make_sequence(session, campaign.id, position=1, wait_days_after_previous=60)
    lead = await make_lead(session, email="horizon-lead@example.com")
    cl = await make_campaign_lead(session, campaign.id, lead.id)
    await make_email_log(
        session, lead.id, campaign.id, inbox_id=inbox.id, sent_at=datetime.utcnow()
    )
    await session.commit()
    await _fresh_rebuild(session)

    monkeypatch.setenv("QUICKLY_QUEUE_AUDIT_HORIZON_DAYS", "45")
    report = await queue_audit.run_audit(session)
    assert "missing_next_step" not in report["codes"]

    monkeypatch.setenv("QUICKLY_QUEUE_AUDIT_HORIZON_DAYS", "400")
    report = await queue_audit.run_audit(session)
    assert "missing_next_step" in report["codes"]


@pytest.mark.asyncio
async def test_idle_capacity_is_ignored_below_the_volume_gate(session, monkeypatch):
    """A small install legitimately has idle capacity; that is not a finding."""
    monkeypatch.setenv("QUICKLY_QUEUE_AUDIT_EFFICIENCY_MIN_ENROLLMENTS", "1000")
    campaign = await _scheduled_campaign(session)
    inbox = await make_inbox(session, email="small@example.com", max_emails_per_day=50, wait_minutes_between=0)
    await make_campaign_inbox(session, campaign.id, inbox.id)
    await make_sequence(session, campaign.id, position=0)
    lead = await make_lead(session, email="small-1@example.com")
    cl = await make_campaign_lead(session, campaign.id, lead.id)
    await make_queue_slot(session, cl.id, inbox.id, 0, _future_slot(1))
    second = await make_lead(session, email="small-2@example.com")
    await make_campaign_lead(session, campaign.id, second.id)
    await _fresh_rebuild(session)

    report = await queue_audit.run_audit(session)

    assert report["efficiency"]["volume_ok"] is False
    assert "idle_capacity_with_demand" not in report["codes"]


@pytest.mark.asyncio
async def test_idle_capacity_with_waiting_demand_is_flagged_at_volume(session, monkeypatch):
    monkeypatch.setenv("QUICKLY_QUEUE_AUDIT_EFFICIENCY_MIN_ENROLLMENTS", "3")
    monkeypatch.setenv("QUICKLY_QUEUE_AUDIT_EFFICIENCY_MIN_UTILIZATION", "50")
    campaign = await _scheduled_campaign(session)
    inbox = await make_inbox(session, email="big@example.com", max_emails_per_day=50, wait_minutes_between=0)
    await make_campaign_inbox(session, campaign.id, inbox.id)
    await make_sequence(session, campaign.id, position=0)
    lead = await make_lead(session, email="big-1@example.com")
    cl = await make_campaign_lead(session, campaign.id, lead.id)
    await make_queue_slot(session, cl.id, inbox.id, 0, _future_slot(1))
    for index in range(2, 6):
        extra = await make_lead(session, email=f"big-{index}@example.com")
        await make_campaign_lead(session, campaign.id, extra.id)
    await _fresh_rebuild(session)

    report = await queue_audit.run_audit(session)

    assert report["efficiency"]["volume_ok"] is True
    assert report["efficiency"]["utilization_pct"] < 50
    assert "idle_capacity_with_demand" in report["codes"]


@pytest.mark.asyncio
async def test_zero_load_inbox_reports_half_inbox_underuse(session):
    # Inbox A gets an active campaign with waiting demand but no slots.
    idle_campaign = await _scheduled_campaign(session, name="Idle")
    idle_inbox = await make_inbox(session, email="idle@example.com", wait_minutes_between=0)
    await make_campaign_inbox(session, idle_campaign.id, idle_inbox.id)
    await make_sequence(session, idle_campaign.id, position=0)
    idle_lead = await make_lead(session, email="waiting@example.com")
    await make_campaign_lead(session, idle_campaign.id, idle_lead.id)

    # Inbox B is saturated for the next three days.
    busy_campaign = await _scheduled_campaign(session, name="Busy")
    busy_inbox = await make_inbox(
        session, email="busy@example.com", max_emails_per_day=1, wait_minutes_between=0
    )
    await make_campaign_inbox(session, busy_campaign.id, busy_inbox.id)
    for position in range(3):
        await make_sequence(session, busy_campaign.id, position=position)
    busy_lead = await make_lead(session, email="busy-lead@example.com")
    busy_cl = await make_campaign_lead(session, busy_campaign.id, busy_lead.id)
    for position in range(3):
        await make_queue_slot(
            session, busy_cl.id, busy_inbox.id, position, _future_slot(position + 1)
        )
    await _fresh_rebuild(session)

    report = await queue_audit.run_audit(session)

    assert "half_inbox_underuse" in report["codes"]
    assert report["violations"]["half_inbox_underuse"] >= 1


@pytest.mark.asyncio
async def test_over_capacity_reports_exact_code(session):
    campaign, inbox, _cl = await _one_step_campaign(session, max_per_day=1, wait=0)
    for index in range(2):
        lead = await make_lead(session, email=f"over-{index}@example.com")
        cl = await make_campaign_lead(session, campaign.id, lead.id)
        await make_queue_slot(session, cl.id, inbox.id, 0, _future_slot(1))
    await _fresh_rebuild(session)

    report = await queue_audit.run_audit(session)

    assert "over_capacity" in report["codes"]
    assert report["violations"]["over_capacity"] >= 1


@pytest.mark.asyncio
async def test_paused_inbox_slot_and_unassigned_inbox_codes(session):
    campaign, inbox, cl = await _one_step_campaign(session, wait=0)
    other_inbox = await make_inbox(session, email="other@example.com", wait_minutes_between=0)
    await make_queue_slot(session, cl.id, inbox.id, 0, _future_slot(1))
    await make_queue_slot(session, cl.id, other_inbox.id, 1, _future_slot(2))
    inbox.paused = True
    await session.flush()
    await _fresh_rebuild(session)

    report = await queue_audit.run_audit(session)

    assert "slot_inbox_paused" in report["codes"]
    assert "slot_inbox_unassigned" in report["codes"]


@pytest.mark.asyncio
async def test_paused_campaign_slot_code(session):
    campaign, _inbox, _cl = await _clean_queue(session)
    campaign.paused = True
    await session.flush()

    report = await queue_audit.run_audit(session)

    assert "slot_campaign_paused" in report["codes"]


def test_duplicate_slot_counter_detects_one_key_twice():
    rows = [
        SimpleNamespace(campaign_lead_id=1, sequence_index=0),
        SimpleNamespace(campaign_lead_id=1, sequence_index=0),
        SimpleNamespace(campaign_lead_id=1, sequence_index=1),
        SimpleNamespace(campaign_lead_id=2, sequence_index=0),
    ]
    assert queue_audit._duplicate_slot_count(rows) == 1


@pytest.mark.asyncio
async def test_duplicate_slot_detected_end_to_end(session, engine):
    """The model's unique constraint hides duplicates; remove it to inject one."""
    if engine.dialect.name != "postgresql":
        pytest.skip("injecting a duplicate needs the constraint dropped (Postgres)")

    _campaign, inbox, cl = await _clean_queue(session)
    await session.commit()
    await session.execute(
        text("ALTER TABLE queue_slot DROP CONSTRAINT uq_campaign_lead_sequence")
    )
    await session.execute(
        QueueSlot.__table__.insert().values(
            campaign_lead_id=cl.id,
            inbox_id=inbox.id,
            sequence_index=0,
            scheduled_date=_future_slot(3),
            position_in_day=2,
        )
    )
    await session.commit()

    report = await queue_audit.run_audit(session)

    assert "duplicate_slot" in report["codes"]


@pytest.mark.asyncio
async def test_quiet_queue_without_a_recent_global_rebuild_is_healthy(session):
    await _clean_queue(session)
    await put_setting(session, GLOBAL_RECALC_FINISHED_AT_KEY, "2020-01-01T00:00:00Z")

    report = await queue_audit.run_audit(session)

    assert report["codes"] == []


@pytest.mark.asyncio
async def test_sending_stalled_needs_due_slots_and_no_recent_send(session):
    campaign, inbox, cl = await _one_step_campaign(session)
    # Two times, so one is clear of midnight whenever this runs.
    for index, hours in enumerate((5, 10)):
        await make_queue_slot(
            session, cl.id, inbox.id, sequence_index=index,
            scheduled_date=datetime.utcnow() - timedelta(hours=hours),
        )
    await _fresh_rebuild(session)

    assert "sending_stalled" in (await queue_audit.run_audit(session))["codes"]

    inbox.paused = True
    await session.flush()
    assert "sending_stalled" not in (await queue_audit.run_audit(session))["codes"]

    inbox.paused = False
    await make_email_log(
        session, lead_id=cl.lead_id, campaign_id=campaign.id, inbox_id=inbox.id,
        sequence_index=0, sent_at=datetime.utcnow() - timedelta(hours=1),
    )
    assert "sending_stalled" not in (await queue_audit.run_audit(session))["codes"]


@pytest.mark.asyncio
async def test_a_crash_that_keeps_happening_stays_in_telemetry(session):
    from app.models import QueueIncident
    from app.telemetry_rollup import error_counts

    now = datetime.utcnow()
    for last_seen in (now, now - timedelta(days=9)):
        session.add(QueueIncident(
            created_at=now - timedelta(days=10), severity="critical",
            reason_codes=["queue_audit_error"], mode="v2", resolved=False,
            details={"error_type": "OperationalError", "last_seen_at": last_seen.isoformat() + "Z"},
        ))
    await session.flush()

    assert [(e["type"], e["count"]) for e in await error_counts(session)] == [
        ("QueueAudit.OperationalError", 1)
    ]


def test_sending_stalled_ignores_slots_that_ran_out_of_window():
    from datetime import timedelta as td

    late, early = datetime(2026, 3, 3, 16, 30), datetime(2026, 3, 3, 10, 0)
    assert not queue_audit._window_open_for(late, None, "17:00", td(hours=2))
    assert queue_audit._window_open_for(early, None, "17:00", td(hours=2))
    # 23:00 UTC is 15:00 in Los Angeles.
    assert queue_audit._window_open_for(
        datetime(2026, 3, 3, 23, 0), "America/Los_Angeles", "17:00", td(hours=2)
    )


@pytest.mark.asyncio
async def test_unwritten_asap_email_is_not_a_missing_step(session):
    from tests.conftest import make_sequence

    campaign, inbox, cl = await _one_step_campaign(session)
    campaign.custom_sequence_mode = "asap"
    await make_sequence(session, campaign.id, position=1, sequence_type="personalized")
    await make_email_log(
        session, lead_id=cl.lead_id, campaign_id=campaign.id, inbox_id=inbox.id,
        sequence_index=0, sent_at=datetime.utcnow() - timedelta(days=1),
    )
    await session.flush()

    assert "missing_next_step" not in (await queue_audit.run_audit(session))["codes"]

    campaign.custom_sequence_mode = "wait_for_all"
    await session.flush()
    assert "missing_next_step" in (await queue_audit.run_audit(session))["codes"]


@pytest.mark.asyncio
async def test_crashed_audit_reports_its_error_class(session, monkeypatch):
    """The failed statement also aborts the transaction on PostgreSQL."""
    from sqlalchemy import text

    from app.telemetry_rollup import error_counts

    async def broken(db, **_kwargs):
        await db.execute(text("SELECT private_column FROM missing_table"))

    await session.commit()
    monkeypatch.setattr(queue_audit, "_run_audit", broken)
    await queue_audit.handle_audit_job(session, {})
    await session.commit()

    errors = await error_counts(session)
    assert [e["count"] for e in errors] == [1]
    assert errors[0]["type"] in ("QueueAudit.OperationalError", "QueueAudit.ProgrammingError")


@pytest.mark.asyncio
async def test_failed_global_rebuild_reports_code(session):
    await _clean_queue(session)
    session.add(
        BackgroundJob(
            kind="recalculate_global",
            payload={},
            status="failed",
            created_at=datetime.utcnow(),
        )
    )
    await session.flush()

    report = await queue_audit.run_audit(session)

    assert "global_rebuild_failed" in report["codes"]


@pytest.mark.asyncio
async def test_snapshot_is_hashed_and_contains_no_pii(session):
    campaign, inbox, cl = await _clean_queue(session)
    lead = await session.get(CampaignLead, cl.id)
    lead.interest_status = "interested"
    await session.flush()

    snapshot = await queue_audit.build_snapshot(session)

    assert set(snapshot) == {"generated_at", "counts", "campaigns", "inboxes", "slots", "queue", "sample"}
    assert snapshot["sample"], "a small hashed sample is kept"
    for row in snapshot["sample"]:
        assert set(row) == {
            "lead_hash",
            "campaign_hash",
            "sequence_index",
            "inbox_hash",
            "day_offset",
            "position",
            "status",
            "interest",
        }
        assert len(row["lead_hash"]) == 12
        assert len(row["campaign_hash"]) == 12
        assert len(row["inbox_hash"]) == 12
    blob = str(snapshot).lower()
    for private in (
        "audit-inbox@example.com",
        "lead-audit-inbox@example.com",
        "Audit Campaign",
    ):
        assert private.lower() not in blob
    assert set(snapshot["slots"]) == {
        "total",
        "scanned",
        "by_day_bucket",
        "by_sequence_index",
        "duplicates",
        "missing_next_step",
    }
    assert snapshot["slots"]["duplicates"] == 0


@pytest.mark.asyncio
async def test_audit_never_raises_and_records_error_code(session, monkeypatch):
    async def _boom(_session):
        raise RuntimeError("injected failure")

    monkeypatch.setattr(queue_audit, "_run_audit", _boom)

    report = await queue_audit.run_audit(session)

    assert report["violated"] is True
    assert report["codes"] == ["queue_audit_error"]
    assert report["severity"] == "critical"


@pytest.mark.asyncio
async def test_enqueue_audit_job_uses_durable_kind(session):
    await queue_audit.enqueue_audit_job()
    await session.commit()

    job = await session.scalar(
        select(BackgroundJob).where(BackgroundJob.kind == queue_audit.AUDIT_JOB_KIND)
    )
    assert job is not None
    assert job.dedupe_key == "queue_audit"


@pytest.mark.asyncio
async def test_efficiency_volume_gate_counts_real_enrollments(session, monkeypatch):
    """Eligible volume is a row count, not a campaign x lead cross product.

    An implicit join inflates it by the number of campaigns and leads, which
    lets a tiny install pass the volume gate and be flagged as idle.
    """
    monkeypatch.setenv("QUICKLY_QUEUE_AUDIT_EFFICIENCY_MIN_ENROLLMENTS", "1000")
    campaign = await _scheduled_campaign(session)
    inbox = await make_inbox(session, email="gate@example.com", wait_minutes_between=0)
    await make_campaign_inbox(session, campaign.id, inbox.id)
    await make_sequence(session, campaign.id, position=0)
    for index in range(4):
        lead = await make_lead(session, email=f"gate-{index}@example.com")
        await make_campaign_lead(session, campaign.id, lead.id)
    for extra in range(2):
        other = await _scheduled_campaign(session, name=f"Other {extra}")
        await make_campaign_inbox(session, other.id, inbox.id)
        await make_sequence(session, other.id, position=0)
    await session.commit()
    await _fresh_rebuild(session)

    report = await queue_audit.run_audit(session)
    assert report["efficiency"]["eligible_enrollments"] == 4
    assert report["efficiency"]["volume_ok"] is False
    assert "idle_capacity_with_demand" not in report["codes"]

    snapshot = await queue_audit.build_snapshot(session, report)
    assert snapshot["queue"]["eligible_enrollments"] == 4


@pytest.mark.asyncio
async def test_truncated_link_scan_cannot_invent_an_unassigned_inbox(session, monkeypatch):
    """A bounded link read must not turn a valid inbox into a critical finding."""
    monkeypatch.setattr(queue_audit, "MAX_LINKS", 1)
    campaign = await _scheduled_campaign(session)
    first = await make_inbox(session, email="link-a@example.com", wait_minutes_between=0)
    second = await make_inbox(session, email="link-b@example.com", wait_minutes_between=0)
    await make_campaign_inbox(session, campaign.id, first.id)
    await make_campaign_inbox(session, campaign.id, second.id)
    await make_sequence(session, campaign.id, position=0)
    lead = await make_lead(session, email="link-lead@example.com")
    cl = await make_campaign_lead(session, campaign.id, lead.id)
    await make_queue_slot(session, cl.id, second.id, 0, _future_slot())
    await _fresh_rebuild(session)

    report = await queue_audit.run_audit(session)

    assert report["truncated"] is True
    assert "slot_inbox_unassigned" not in report["codes"]
