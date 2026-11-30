"""Helpers for firing outbound webhooks when events occur.

The webhook system supports multiple webhook endpoints, each subscribing
to a configurable set of event types.  Webhooks are stored in the ``webhook``
table and managed via CRUD endpoints in ``app.routers.settings``.

Payload format:

    {"event": "<event_type>", "data": {...}, "timestamp": "..."}

The implementation is deliberately tolerant of failures: a network error or
bad URL will be logged but otherwise ignored so that the primary workflow
(sending emails or syncing) is not interrupted.  Each matching webhook is
called independently.
"""
from __future__ import annotations

import logging
import uuid
from typing import Any

import httpx
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import Webhook
from app import time as time_provider
from app.security import validate_webhook_url

log = logging.getLogger("quickly.webhooks")


def _build_headers(secret: str | None) -> dict[str, str]:
    headers: dict[str, str] = {"Content-Type": "application/json"}
    if secret:
        headers["Authorization"] = f"Bearer {secret}"
    return headers




def _sanitize_for_webhook(value: Any) -> Any:
    """Recursively strip angle-bracket characters from strings.

    Webhook payloads are passed to external endpoints and we want to make
    sure they never contain ``"<"`` or ``">"`` characters, so that downstream
    systems cannot inadvertently interpret them as markup.  The function
    handles nested dictionaries and lists as well as plain strings; other
    values are returned unchanged.
    """
    if isinstance(value, str):
        # remove both opening and closing angle brackets
        return value.replace("<", "").replace(">", "")
    elif isinstance(value, dict):
        return {k: _sanitize_for_webhook(v) for k, v in value.items()}
    elif isinstance(value, list):
        return [_sanitize_for_webhook(v) for v in value]
    else:
        return value


async def _post_webhook(
    wh: Webhook, event_type: str, data: dict[str, Any], delivery_id: str | None = None
) -> bool:
    """POST a single payload to one webhook.  Returns ``True`` on success."""
    # sanitize the inputs before generating JSON so that outgoing payloads
    # have no forbidden characters.
    event_type = _sanitize_for_webhook(event_type)
    data = _sanitize_for_webhook(data)

    timestamp = time_provider.utcnow().isoformat() + "Z"
    payload = {"event": event_type, "data": data, "timestamp": timestamp}
    headers = _build_headers(wh.secret)
    if delivery_id:
        # Stable ID lets the receiver drop a retried delivery it already saw.
        payload["delivery_id"] = delivery_id
        headers["X-Quickly-Delivery"] = delivery_id

    # Re-validate and re-resolve right before the request: the URL was checked
    # at save time, but DNS can be rebound to a private address afterwards.
    guard_error = validate_webhook_url(wh.url, strict_dns=True)
    if guard_error:
        log.warning(
            "webhook id=%s blocked before dispatch for event=%s: %s",
            wh.id, event_type, guard_error,
        )
        return False

    try:
        async with httpx.AsyncClient(timeout=10.0, follow_redirects=False) as client:
            resp = await client.post(wh.url, json=payload, headers=headers)
            if resp.status_code >= 400:
                log.warning(
                    "webhook id=%s returned HTTP %s for event=%s",
                    wh.id, resp.status_code, event_type,
                )
                return False
            return True
    except Exception as exc:
        log.warning(
            "webhook id=%s POST failed for event=%s: %s",
            wh.id, event_type, exc,
        )
        return False


async def fire_webhook_event(
    db: AsyncSession, event_type: str, data: dict[str, Any]
) -> None:
    """Queue *event_type* for every active webhook subscribed to it.

    Delivery is a durable ``webhook_delivery`` background job, so a slow or
    failing endpoint cannot delay the send/tracking path and a restart does not
    drop the event. Each delivery carries a stable ``delivery_id``; a retry
    reuses it, letting the receiver de-duplicate.

    Also sends email notifications to users who have opted in.
    """
    result = await db.execute(
        select(Webhook).where(Webhook.active == True)  # noqa: E712
    )
    webhooks = result.scalars().all()

    matching = [wh for wh in webhooks if not wh.events or event_type in wh.events]
    if matching:
        for wh in matching:
            delivery_id = uuid.uuid4().hex
            try:
                from app.durable_jobs import enqueue_job_in_new_session

                # No dedupe key: every event is a distinct delivery. Retries of
                # the job reuse delivery_id so receivers can de-duplicate.
                await enqueue_job_in_new_session(
                    "webhook_delivery",
                    {
                        "webhook_id": wh.id,
                        "event_type": event_type,
                        "data": data,
                        "delivery_id": delivery_id,
                    },
                    max_attempts=5,
                )
            except Exception:
                log.exception(
                    "webhook id=%s enqueue failed for event=%s", wh.id, event_type
                )

    # Notifications use the same durable worker: in-app rows and opt-in emails
    # are written after the request returns, and a restart does not drop them.
    try:
        from app.durable_jobs import enqueue_job_in_new_session

        await enqueue_job_in_new_session(
            "notification_dispatch",
            {"event_type": event_type, "data": data},
            max_attempts=3,
        )
    except Exception:
        log.debug("Notification enqueue failed for event=%s", event_type, exc_info=True)


async def deliver_webhook_payload(session: AsyncSession, payload: dict[str, Any]) -> None:
    """Deliver one queued webhook event; raise so the durable job retries."""
    webhook_id = payload.get("webhook_id")
    if webhook_id is None:
        return
    wh = await session.get(Webhook, int(webhook_id))
    if wh is None or not wh.active:
        return
    event_type = str(payload.get("event_type") or "")
    data = payload.get("data") or {}
    ok = await _post_webhook(
        wh, event_type, data, delivery_id=payload.get("delivery_id")
    )
    if not ok:
        raise RuntimeError(f"webhook delivery failed id={wh.id} event={event_type}")


# ── Convenience aliases kept for backward compatibility with callers ──────

async def maybe_fire_email_event(
    db: AsyncSession, event_type: str, data: dict[str, Any]
) -> None:
    """Backward-compatible alias — routes through the new webhook system."""
    await fire_webhook_event(db, event_type, data)


async def fire_lead_reply_webhook(
    db: AsyncSession, data: dict[str, Any]
) -> None:
    """Backward-compatible alias — routes through the new webhook system."""
    await fire_webhook_event(db, "lead.replied", data)
