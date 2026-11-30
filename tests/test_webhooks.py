"""Unit tests for app.webhooks — fire_webhook_event dispatch and _post_webhook delivery.

Uses the `session` fixture from conftest for DB-backed tests and
monkeypatches / unittest.mock for HTTP calls so no real network is needed.
"""
from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from sqlalchemy import select

from app.models import BackgroundJob, Webhook
from app.webhooks import deliver_webhook_payload, fire_webhook_event, _post_webhook


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

async def _make_webhook(
    session,
    url: str = "https://example.com/hook",
    events: list[str] | None = None,
    active: bool = True,
    secret: str = "",
) -> Webhook:
    wh = Webhook(
        url=url,
        events=events if events is not None else [],
        active=active,
        secret=secret,
    )
    session.add(wh)
    await session.commit()
    return wh


def _make_mock_client(status_code: int = 200, raise_exc: Exception | None = None):
    """Return a mock httpx.AsyncClient context manager."""
    mock_resp = MagicMock()
    mock_resp.status_code = status_code

    mock_client = AsyncMock()
    if raise_exc:
        mock_client.post = AsyncMock(side_effect=raise_exc)
    else:
        mock_client.post = AsyncMock(return_value=mock_resp)
    mock_client.__aenter__ = AsyncMock(return_value=mock_client)
    mock_client.__aexit__ = AsyncMock(return_value=None)
    return mock_client


# ---------------------------------------------------------------------------
# fire_webhook_event — durable dispatch (outbox)
# ---------------------------------------------------------------------------


async def _webhook_jobs(session) -> list[BackgroundJob]:
    rows = await session.execute(
        select(BackgroundJob)
        .where(BackgroundJob.kind == "webhook_delivery")
        .order_by(BackgroundJob.id)
    )
    return list(rows.scalars().all())


@pytest.mark.asyncio
async def test_no_webhooks_returns_without_error(session):
    """With no webhooks in the DB fire_webhook_event must complete silently."""
    await fire_webhook_event(session, "email.sent", {"x": 1})
    assert await _webhook_jobs(session) == []


@pytest.mark.asyncio
async def test_fires_active_webhook_with_matching_event(session):
    wh = await _make_webhook(session, events=["email.sent"])

    await fire_webhook_event(session, "email.sent", {"x": 1})

    jobs = await _webhook_jobs(session)
    assert len(jobs) == 1
    assert jobs[0].payload["webhook_id"] == wh.id
    assert jobs[0].payload["event_type"] == "email.sent"
    assert jobs[0].payload["data"] == {"x": 1}
    assert jobs[0].payload["delivery_id"]
    assert jobs[0].status == "queued"


@pytest.mark.asyncio
async def test_skips_inactive_webhook(session):
    await _make_webhook(session, events=["email.sent"], active=False)

    await fire_webhook_event(session, "email.sent", {})

    assert await _webhook_jobs(session) == []


@pytest.mark.asyncio
async def test_skips_webhook_subscribed_to_different_event(session):
    await _make_webhook(session, events=["email.opened"])

    await fire_webhook_event(session, "email.sent", {})

    assert await _webhook_jobs(session) == []


@pytest.mark.asyncio
async def test_empty_events_list_subscribes_to_all(session):
    """A webhook with events=[] must receive every event type."""
    await _make_webhook(session, events=[])

    await fire_webhook_event(session, "email.sent", {})
    await fire_webhook_event(session, "lead.replied", {})

    events = {job.payload["event_type"] for job in await _webhook_jobs(session)}
    assert events == {"email.sent", "lead.replied"}


@pytest.mark.asyncio
async def test_multiple_webhooks_each_receives_event(session):
    wh1 = await _make_webhook(session, url="https://a.com/hook", events=["email.sent"])
    wh2 = await _make_webhook(session, url="https://b.com/hook", events=["email.sent"])

    await fire_webhook_event(session, "email.sent", {})

    job_ids = {job.payload["webhook_id"] for job in await _webhook_jobs(session)}
    assert job_ids == {wh1.id, wh2.id}


@pytest.mark.asyncio
async def test_only_matching_webhook_fires_when_mixed(session):
    wh_match = await _make_webhook(session, events=["email.sent"])
    await _make_webhook(session, events=["email.opened"])

    await fire_webhook_event(session, "email.sent", {})

    jobs = await _webhook_jobs(session)
    assert [job.payload["webhook_id"] for job in jobs] == [wh_match.id]


@pytest.mark.asyncio
async def test_notifications_go_through_durable_outbox(session):
    await fire_webhook_event(session, "email.sent", {"lead_id": 7})

    rows = await session.execute(
        select(BackgroundJob).where(BackgroundJob.kind == "notification_dispatch")
    )
    jobs = list(rows.scalars().all())
    assert len(jobs) == 1
    assert jobs[0].payload["event_type"] == "email.sent"
    assert jobs[0].payload["data"] == {"lead_id": 7}


@pytest.mark.asyncio
async def test_delivery_job_posts_with_stable_delivery_id(session):
    wh = await _make_webhook(session, events=["email.sent"])
    captured: dict = {}

    async def fake_post(webhook, event_type, data, delivery_id=None):
        captured.update(
            webhook_id=webhook.id,
            event_type=event_type,
            data=data,
            delivery_id=delivery_id,
        )
        return True

    with patch("app.webhooks._post_webhook", fake_post):
        await deliver_webhook_payload(
            session,
            {
                "webhook_id": wh.id,
                "event_type": "email.sent",
                "data": {"lead_id": 7},
                "delivery_id": "delivery-123",
            },
        )

    assert captured == {
        "webhook_id": wh.id,
        "event_type": "email.sent",
        "data": {"lead_id": 7},
        "delivery_id": "delivery-123",
    }


@pytest.mark.asyncio
async def test_delivery_failure_raises_for_retry(session):
    wh = await _make_webhook(session, events=["email.sent"])

    async def failing_post(webhook, event_type, data, delivery_id=None):
        return False

    with patch("app.webhooks._post_webhook", failing_post):
        with pytest.raises(RuntimeError):
            await deliver_webhook_payload(
                session,
                {
                    "webhook_id": wh.id,
                    "event_type": "email.sent",
                    "data": {},
                    "delivery_id": "d",
                },
            )


@pytest.mark.asyncio
async def test_delivery_skips_deleted_or_inactive_webhook(session):
    active = await _make_webhook(session, events=["email.sent"], active=False)

    async def must_not_post(*args, **kwargs):
        raise AssertionError("inactive webhook must not be posted")

    with patch("app.webhooks._post_webhook", must_not_post):
        await deliver_webhook_payload(
            session,
            {"webhook_id": active.id, "event_type": "email.sent", "data": {}},
        )
        await deliver_webhook_payload(
            session, {"webhook_id": 999999, "event_type": "email.sent", "data": {}}
        )


# ---------------------------------------------------------------------------
# _post_webhook — HTTP delivery
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_post_webhook_returns_true_on_2xx():
    wh = Webhook(id=1, url="https://example.com/hook", secret="", events=[], active=True)
    mock_client = _make_mock_client(status_code=200)

    with patch("app.webhooks.httpx.AsyncClient", return_value=mock_client):
        result = await _post_webhook(wh, "email.sent", {"x": 1})

    assert result is True


@pytest.mark.asyncio
async def test_post_webhook_returns_false_on_4xx():
    wh = Webhook(id=1, url="https://example.com/hook", secret="", events=[], active=True)
    mock_client = _make_mock_client(status_code=400)

    with patch("app.webhooks.httpx.AsyncClient", return_value=mock_client):
        result = await _post_webhook(wh, "email.sent", {})

    assert result is False


@pytest.mark.asyncio
async def test_post_webhook_returns_false_on_5xx():
    wh = Webhook(id=1, url="https://example.com/hook", secret="", events=[], active=True)
    mock_client = _make_mock_client(status_code=500)

    with patch("app.webhooks.httpx.AsyncClient", return_value=mock_client):
        result = await _post_webhook(wh, "email.sent", {})

    assert result is False


@pytest.mark.asyncio
async def test_post_webhook_handles_network_error_gracefully():
    """A network exception must be swallowed and return False."""
    import httpx

    wh = Webhook(id=1, url="https://bad.invalid/hook", secret="", events=[], active=True)
    mock_client = _make_mock_client(raise_exc=httpx.ConnectError("unreachable"))

    with patch("app.webhooks.httpx.AsyncClient", return_value=mock_client):
        result = await _post_webhook(wh, "email.sent", {})

    assert result is False


@pytest.mark.asyncio
async def test_post_webhook_sends_bearer_token():
    """When secret is set the Authorization header must be 'Bearer <secret>'."""
    wh = Webhook(id=1, url="https://example.com/hook", secret="my-secret", events=[], active=True)
    mock_client = _make_mock_client(status_code=200)

    with patch("app.webhooks.httpx.AsyncClient", return_value=mock_client):
        await _post_webhook(wh, "email.sent", {})

    call_kwargs = mock_client.post.call_args
    headers = call_kwargs.kwargs.get("headers") or call_kwargs.args[1] if call_kwargs.args else {}
    # headers are passed as kwarg
    headers = mock_client.post.call_args.kwargs["headers"]
    assert headers["Authorization"] == "Bearer my-secret"


@pytest.mark.asyncio
async def test_post_webhook_no_auth_header_when_no_secret():
    """When secret is empty there must be no Authorization header."""
    wh = Webhook(id=1, url="https://example.com/hook", secret="", events=[], active=True)
    mock_client = _make_mock_client(status_code=200)

    with patch("app.webhooks.httpx.AsyncClient", return_value=mock_client):
        await _post_webhook(wh, "email.sent", {})

    headers = mock_client.post.call_args.kwargs["headers"]
    assert "Authorization" not in headers


@pytest.mark.asyncio
async def test_post_webhook_payload_contains_event_and_data():
    """The JSON payload must include 'event', 'data', and 'timestamp' keys."""
    wh = Webhook(id=1, url="https://example.com/hook", secret="", events=[], active=True)
    mock_client = _make_mock_client(status_code=200)

    with patch("app.webhooks.httpx.AsyncClient", return_value=mock_client):
        await _post_webhook(wh, "email.sent", {"lead_id": 99})

    payload = mock_client.post.call_args.kwargs["json"]
    assert payload["event"] == "email.sent"
    assert payload["data"]["lead_id"] == 99
    assert "timestamp" in payload


@pytest.mark.asyncio
async def test_post_webhook_strips_angle_brackets_from_strings():
    """Any ``<`` or ``>`` characters in event or data should be removed."""
    wh = Webhook(id=1, url="https://example.com/hook", secret="", events=[], active=True)
    mock_client = _make_mock_client(status_code=200)

    with patch("app.webhooks.httpx.AsyncClient", return_value=mock_client):
        await _post_webhook(
            wh,
            "email<.sent>",
            {
                "foo": "bar>1<2",
                "nested": {"inner<": "<value>"},
                "lst": ["a<", "b>", {"c<d": "e>f"}],
            },
        )

    payload = mock_client.post.call_args.kwargs["json"]
    # event_type cleaned
    assert "<" not in payload["event"]
    assert ">" not in payload["event"]
    # simple string key/value cleaned
    assert payload["data"]["foo"] == "bar12"
    # nested dict cleaned
    assert payload["data"]["nested"]["inner<"] == "value"
    # list entries cleaned
    assert payload["data"]["lst"][0] == "a"
    assert payload["data"]["lst"][1] == "b"
    assert payload["data"]["lst"][2]["c<d"] == "ef"


@pytest.mark.asyncio
async def test_outbox_worker_delivers_once_with_stable_delivery_id(session):
    """End-to-end: fire -> durable job -> one POST, same id on every attempt."""
    from app.durable_jobs import run_durable_jobs_once
    from app.models import User

    user = User(username="wh-owner", email="wh-owner@example.com", password_hash="x")
    session.add(user)
    await _make_webhook(session, events=["email.sent"])

    await fire_webhook_event(session, "email.sent", {"x": 1})

    calls: list[str | None] = []

    async def fake_post(webhook, event_type, data, delivery_id=None):
        calls.append(delivery_id)
        return True

    with patch("app.webhooks._post_webhook", fake_post):
        await run_durable_jobs_once(max_jobs=10)

    assert len(calls) == 1
    assert calls[0]

    jobs = await _webhook_jobs(session)
    assert [job.status for job in jobs] == ["completed"]
    assert jobs[0].payload["delivery_id"] == calls[0]

    # The same event also reached the in-app notification channel exactly once.
    from sqlalchemy import func

    from app.models import Notification

    total = await session.scalar(
        select(func.count(Notification.id)).where(Notification.user_id == user.id)
    )
    assert total == 1


@pytest.mark.asyncio
async def test_failed_delivery_retries_with_the_same_delivery_id(session):
    """A network failure re-queues the job; the retry reuses delivery_id."""
    from datetime import datetime, timedelta

    from app.durable_jobs import run_durable_jobs_once

    await _make_webhook(session, events=["email.sent"])
    await fire_webhook_event(session, "email.sent", {"x": 1})
    job = (await _webhook_jobs(session))[0]

    ids: list[str | None] = []

    async def failing_post(webhook, event_type, data, delivery_id=None):
        ids.append(delivery_id)
        return False

    with patch("app.webhooks._post_webhook", failing_post):
        await run_durable_jobs_once(max_jobs=10)

    await session.refresh(job)
    assert job.status == "queued" and job.attempts == 1
    job.run_at = datetime.utcnow() - timedelta(seconds=1)
    await session.commit()

    async def ok_post(webhook, event_type, data, delivery_id=None):
        ids.append(delivery_id)
        return True

    with patch("app.webhooks._post_webhook", ok_post):
        await run_durable_jobs_once(max_jobs=10)

    await session.refresh(job)
    assert job.status == "completed"
    assert len(ids) == 2 and ids[0] == ids[1] == job.payload["delivery_id"]
