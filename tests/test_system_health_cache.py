"""System-health snapshot caching: repeat reads skip the expensive probes."""
import pytest
from sqlalchemy import event

from app.models import BackgroundJob
from app.routers import system_health
from tests.conftest import make_inbox


@pytest.fixture(autouse=True)
def _clear_health_cache():
    system_health._health_cache.update({"expires": 0.0, "payload": None})
    yield
    system_health._health_cache.update({"expires": 0.0, "payload": None})


@pytest.mark.asyncio
async def test_health_snapshot_is_cached_and_refresh_requeries(session, engine):
    await make_inbox(session, email="health@example.com", provider="smtp")
    await session.flush()

    statements: list[str] = []

    def _record(conn, cursor, statement, parameters, context, executemany):
        statements.append(statement)

    event.listen(engine.sync_engine, "before_cursor_execute", _record)
    try:
        first = await system_health.get_system_health(db=session)
        first_count = len(statements)
        assert first_count > 0

        cached = await system_health.get_system_health(db=session)
        assert cached == first
        assert len(statements) == first_count, "cached read must not touch the database"

        refreshed = await system_health.get_system_health(refresh=True, db=session)
        assert refreshed["inboxes"] == first["inboxes"]
        assert len(statements) > first_count, "refresh must bypass the cache"
    finally:
        event.remove(engine.sync_engine, "before_cursor_execute", _record)


@pytest.mark.asyncio
async def test_health_reports_durable_job_backlog(session):
    await make_inbox(session, email="jobs@example.com", provider="smtp")
    session.add_all(
        [
            BackgroundJob(
                kind="recalculate_global", payload={}, status="queued", dedupe_key="q1"
            ),
            BackgroundJob(
                kind="webhook_delivery", payload={}, status="failed", dedupe_key="f1"
            ),
        ]
    )
    await session.commit()

    payload = await system_health.get_system_health(refresh=True, db=session)

    jobs = payload["durable_jobs"]
    assert jobs["queued"] == 1
    assert jobs["failed"] == 1
    assert jobs["running"] == 0
    assert jobs["active_by_kind"] == {"recalculate_global": 1}
    assert jobs["oldest_queued_at"]
    assert isinstance(payload["version"], str)
    assert set(payload["db_pool"]).issubset({"size", "checked_out", "overflow"})


@pytest.mark.asyncio
async def test_health_reports_queue_audit_fields(session):
    from app.app_settings import put_setting
    from app.models import QueueIncident
    from app.queue_mode import MODE_LEGACY, get_mode, set_mode

    await make_inbox(session, email="queue-health@example.com", provider="smtp")
    await set_mode(session, MODE_LEGACY)
    session.add(
        QueueIncident(
            severity="critical",
            reason_codes=["over_capacity"],
            mode=MODE_LEGACY,
            resolved=False,
        )
    )
    await session.flush()
    await put_setting(
        session,
        "queue_audit_state",
        '{"last_run_at": "2026-01-02T03:04:05Z", "last_result": "violations", "days": {}}',
    )

    payload = await system_health.get_system_health(refresh=True, db=session)
    queue = payload["queue"]

    assert queue["mode"] == MODE_LEGACY
    assert await get_mode(session) == MODE_LEGACY
    assert queue["last_audit_at"] == "2026-01-02T03:04:05Z"
    assert queue["unresolved_incidents"] == 1
    assert queue["latched"] is False
    assert queue["legacy_wins"] == 0
    assert queue["last_incident"]["reason_codes"] == ["over_capacity"]
    assert queue["last_incident"]["resolved"] is False
    assert queue["last_incident"]["created_at"]
    assert isinstance(queue["legacy_available"], bool)


@pytest.mark.asyncio
async def test_queue_mode_endpoint_switches_and_rejects_unavailable_legacy(session, monkeypatch):
    from fastapi import HTTPException

    from app.queue_mode import MODE_LEGACY, MODE_V2, get_mode
    from app.routers.system_health import _QueueModePayload

    result = await system_health.set_queue_mode(
        _QueueModePayload(mode="legacy"), db=session, _admin=None
    )
    assert result["mode"] == MODE_LEGACY
    assert await get_mode(session) == MODE_LEGACY

    result = await system_health.set_queue_mode(
        _QueueModePayload(mode="v2"), db=session, _admin=None
    )
    assert result["mode"] == MODE_V2
    assert await get_mode(session) == MODE_V2

    monkeypatch.setattr("app.queue_mode.LEGACY_AVAILABLE", False)
    with pytest.raises(HTTPException) as exc:
        await system_health.set_queue_mode(
            _QueueModePayload(mode="legacy"), db=session, _admin=None
        )
    assert exc.value.status_code == 409

    payload = await system_health.get_system_health(refresh=True, db=session)
    assert payload["queue"]["legacy_available"] is False

    with pytest.raises(HTTPException) as exc:
        await system_health.set_queue_mode(
            _QueueModePayload(mode="bogus"), db=session, _admin=None
        )
    assert exc.value.status_code == 400


@pytest.mark.asyncio
async def test_queue_mode_v2_clears_the_latch_even_when_already_v2(session):
    from app.app_settings import get_setting, put_setting
    from app.queue_mode import MODE_V2, get_mode
    from app.routers.system_health import _QueueModePayload

    await put_setting(session, "queue_audit_legacy_latched", "1")
    await session.commit()

    result = await system_health.set_queue_mode(
        _QueueModePayload(mode="v2"), db=session, _admin=None
    )

    assert result["mode"] == MODE_V2
    assert await get_mode(session) == MODE_V2
    assert await get_setting(session, "queue_audit_legacy_latched") == "0"
    assert await get_setting(session, "queue_audit_latch_cleared_at")


def test_legacy_switch_ui_guards_and_escape_hatch():
    """No JS test runner here: pin the render guards in both places that show it."""
    import pathlib

    src = pathlib.Path(__file__).resolve().parents[1] / "frontend" / "src"
    settings = (src / "pages" / "Settings.jsx").read_text(encoding="utf-8")
    schedule = (src / "pages" / "Schedule.jsx").read_text(encoding="utf-8")

    assert "Scheduling engine (temporary)" in settings
    # The section stays visible when the previous engine is unavailable, and
    # the switch back to v2 is always offered from legacy mode.
    assert "{queue && (" in settings
    assert "queue.mode === 'legacy' || queue.legacy_available" in settings
    assert "queue.legacy_available && isAdmin && !auditDismissed" in schedule
    assert "Switch back to the new engine" in schedule
    assert "Using the previous engine after repeated repairs." in schedule
    assert "queue.latched ?" in schedule
