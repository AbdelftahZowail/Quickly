"""Lead timeline: mailbox messages matched by address, not only by thread."""
import json
from datetime import datetime

from app.models import GmailMessage, GmailThread, Office365Message, Office365Thread
from app.routers.leads import (
    _EXTERNAL_MAIL_BATCH_LIMIT,
    _fetch_lead_interactions,
    _fetch_lead_interactions_batch,
)
from tests.conftest import (
    make_campaign,
    make_campaign_lead,
    make_email_log,
    make_inbox,
    make_lead,
)


def _headers(**values) -> str:
    return json.dumps(
        [{"name": name.replace("_", "-"), "value": str(value)} for name, value in values.items()]
    )


def _ms(when: datetime) -> int:
    return int(when.timestamp() * 1000)


async def _add_gmail(
    session,
    inbox_id: int,
    thread_id: str,
    message_id: str,
    *,
    sender: str,
    to: str,
    subject: str = "Hello",
    when: datetime = datetime(2026, 3, 2, 9, 0),
    labels: str = '["INBOX"]',
    message_id_header: str | None = None,
):
    headers = {"From": sender, "To": to, "Subject": subject}
    if message_id_header:
        headers["Message-Id"] = message_id_header
    session.add(
        GmailThread(
            inbox_id=inbox_id,
            thread_id=thread_id,
            snippet="",
            last_internal_date=_ms(when),
        )
    )
    await session.flush()
    session.add(
        GmailMessage(
            inbox_id=inbox_id,
            message_id=message_id,
            thread_id=thread_id,
            internal_date=_ms(when),
            snippet="mail body",
            headers_json=_headers(**headers),
            label_ids_json=labels,
        )
    )
    await session.flush()


async def _add_o365(
    session,
    inbox_id: int,
    conversation_id: str,
    message_id: str,
    *,
    sender: str,
    to: list[str],
    subject: str = "Hello",
    when: datetime = datetime(2026, 3, 2, 9, 0),
):
    session.add(
        Office365Thread(
            inbox_id=inbox_id,
            conversation_id=conversation_id,
            subject=subject,
            last_received_at=when,
        )
    )
    await session.flush()
    session.add(
        Office365Message(
            inbox_id=inbox_id,
            message_id=message_id,
            conversation_id=conversation_id,
            received_at=when,
            subject=subject,
            from_address=sender,
            to_addresses=json.dumps([{"address": address} for address in to]),
            body_plain="mail body",
        )
    )
    await session.flush()


async def test_inbound_from_lead_outside_any_quickly_thread(session):
    inbox = await make_inbox(session)
    lead = await make_lead(session, email="outside@example.com")
    await _add_gmail(
        session,
        inbox.id,
        "external-thread",
        "m1",
        sender="Outside <outside@example.com>",
        to=inbox.email,
    )

    events = await _fetch_lead_interactions(session, lead.id)

    assert [(e["direction"], e["kind"]) for e in events] == [("inbound", "received")]
    assert events[0]["thread_id"] == "external-thread"
    assert events[0]["inbox_id"] == inbox.id
    assert events[0]["message_id"] == "m1"


async def test_mail_sent_to_lead_from_the_mailbox_is_outbound(session):
    inbox = await make_inbox(session)
    lead = await make_lead(session, email="sent-to@example.com")
    await _add_gmail(
        session,
        inbox.id,
        "manual-send",
        "m2",
        sender=inbox.email,
        to="Sent To <sent-to@example.com>",
        labels='["SENT"]',
    )

    events = await _fetch_lead_interactions(session, lead.id)

    assert [(e["direction"], e["kind"]) for e in events] == [("outbound", "sent_external")]


async def test_quickly_send_is_not_duplicated_by_its_mailbox_copy(session):
    inbox = await make_inbox(session)
    campaign = await make_campaign(session)
    lead = await make_lead(session, email="dedupe@example.com")
    await make_campaign_lead(session, campaign.id, lead.id)
    log = await make_email_log(session, lead.id, campaign.id, inbox_id=inbox.id)
    log.message_id = "<abc@example.com>"
    log.thread_id = "quickly-thread"
    await session.flush()
    await _add_gmail(
        session,
        inbox.id,
        "quickly-thread",
        "m3",
        sender=inbox.email,
        to=lead.email,
        labels='["SENT"]',
        message_id_header="<abc@example.com>",
    )

    events = await _fetch_lead_interactions(session, lead.id)

    assert [e["kind"] for e in events] == ["sent"]
    assert events[0]["channel"] == "quickly"
    assert events[0]["thread_id"] == "quickly-thread"
    assert events[0]["inbox_id"] == inbox.id


async def test_batch_matches_the_same_mailbox_messages(session):
    inbox = await make_inbox(session)
    first = await make_lead(session, email="batch-a@example.com")
    second = await make_lead(session, email="batch-b@example.com")
    await _add_gmail(
        session, inbox.id, "thread-a", "m4", sender=first.email, to=inbox.email
    )
    await _add_gmail(
        session, inbox.id, "thread-b", "m5", sender=inbox.email, to=second.email
    )

    events = await _fetch_lead_interactions_batch(session, [first.id, second.id])

    assert [(e["direction"], e["kind"]) for e in events[first.id]] == [("inbound", "received")]
    assert [(e["direction"], e["kind"]) for e in events[second.id]] == [
        ("outbound", "sent_external")
    ]


async def test_office365_matches_both_directions(session):
    inbox = await make_inbox(session)
    lead = await make_lead(session, email="o365@example.com")
    await _add_o365(
        session, inbox.id, "conv-1", "o1", sender=lead.email, to=[inbox.email]
    )
    await _add_o365(
        session, inbox.id, "conv-2", "o2", sender=inbox.email, to=[lead.email]
    )

    events = await _fetch_lead_interactions(session, lead.id)

    assert [(e["direction"], e["kind"]) for e in events] == [
        ("inbound", "received"),
        ("outbound", "sent_external"),
    ]


async def test_other_leads_address_is_not_matched(session):
    inbox = await make_inbox(session)
    lead = await make_lead(session, email="mine@example.com")
    await _add_gmail(
        session, inbox.id, "someone-else", "m6", sender="other@example.com", to=inbox.email
    )

    events = await _fetch_lead_interactions(session, lead.id)

    assert events == []


async def test_large_unpaginated_batch_skips_mailbox_scan(session):
    inbox = await make_inbox(session)
    leads = [
        await make_lead(session, email=f"bulk-{i}@example.com")
        for i in range(_EXTERNAL_MAIL_BATCH_LIMIT + 1)
    ]
    await _add_gmail(
        session, inbox.id, "bulk-thread", "m7", sender=leads[0].email, to=inbox.email
    )

    events = await _fetch_lead_interactions_batch(session, [lead.id for lead in leads])

    assert events[leads[0].id] == []
    assert (await _fetch_lead_interactions(session, leads[0].id))[0]["kind"] == "received"


async def test_third_party_mail_with_lead_in_to_is_inbound(session):
    inbox = await make_inbox(session)
    lead = await make_lead(session, email="cc@example.com")
    await _add_gmail(
        session,
        inbox.id,
        "third-party",
        "m8",
        sender="colleague@other.com",
        to=f"someone@example.com, {lead.email}",
    )

    events = await _fetch_lead_interactions(session, lead.id)

    assert [(e["direction"], e["kind"]) for e in events] == [("inbound", "received")]


async def test_batch_maps_every_lead_when_an_email_is_shared(session):
    inbox = await make_inbox(session)
    first = await make_lead(session, email="shared@example.com")
    second = await make_lead(session, email="shared@example.com")
    await _add_gmail(
        session, inbox.id, "shared-thread", "m9", sender=first.email, to=inbox.email
    )

    events = await _fetch_lead_interactions_batch(session, [first.id, second.id])

    assert [e["kind"] for e in events[first.id]] == ["received"]
    assert [e["kind"] for e in events[second.id]] == ["received"]
