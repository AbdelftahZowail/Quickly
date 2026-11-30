"""Scale-focused unibox tests: page-bounded list, bounded detail and sync fan-out."""

from __future__ import annotations

import asyncio
import json
from datetime import datetime, timedelta

import pytest
from sqlalchemy import event, select

from app.models import (
    CampaignLead,
    EmailLog,
    GmailMessage,
    GmailThread,
    Office365Message,
    Office365Thread,
    SmtpMessage,
    SmtpThread,
)
from app.unibox import (
    THREAD_MESSAGE_PAGE_SIZE,
    get_thread_messages,
    list_unibox_conversations,
    run_inboxes_bounded,
)
from tests.conftest import make_campaign, make_campaign_lead, make_inbox, make_lead


def _ms(dt: datetime) -> int:
    return int(dt.timestamp() * 1000)


class _StatementRecorder:
    def __init__(self, engine):
        self.statements: list[str] = []
        self._engine = engine

    def __enter__(self):
        def _listener(conn, cursor, statement, parameters, context, executemany):
            self.statements.append(statement)

        self._listener = _listener
        event.listen(self._engine.sync_engine, "before_cursor_execute", _listener)
        return self

    def __exit__(self, *exc):
        event.remove(self._engine.sync_engine, "before_cursor_execute", self._listener)
        return False


async def _seed_provider_threads(
    session,
    *,
    provider: str,
    inbox_id: int,
    count: int,
    start_day: int = 0,
    messages_per_thread: int = 1,
    is_lead: bool = False,
):
    base = datetime(2026, 1, 1, 9, 0, 0)
    for i in range(count):
        ts = base + timedelta(days=start_day, minutes=i)
        thread_id = f"{provider}-thread-{start_day}-{i}"
        if provider == "gmail":
            session.add(
                GmailThread(
                    inbox_id=inbox_id,
                    thread_id=thread_id,
                    snippet=f"snippet {thread_id}",
                    last_internal_date=_ms(ts),
                    is_lead_thread=is_lead,
                )
            )
            for m in range(messages_per_thread):
                session.add(
                    GmailMessage(
                        inbox_id=inbox_id,
                        message_id=f"{thread_id}-m{m}",
                        thread_id=thread_id,
                        internal_date=_ms(ts + timedelta(seconds=m)),
                        snippet=f"body snippet {m}",
                        headers_json=json.dumps([{"name": "Subject", "value": f"Subject {thread_id}"}]),
                        label_ids_json=json.dumps(["INBOX"]),
                        body_fetched=True,
                        body_plain="x" * 4096,
                        body_html="<p>" + "y" * 4096 + "</p>",
                    )
                )
        elif provider == "office365":
            session.add(
                Office365Thread(
                    inbox_id=inbox_id,
                    conversation_id=thread_id,
                    subject=f"Subject {thread_id}",
                    last_received_at=ts,
                    is_lead_thread=is_lead,
                )
            )
            for m in range(messages_per_thread):
                session.add(
                    Office365Message(
                        inbox_id=inbox_id,
                        message_id=f"{thread_id}-m{m}",
                        conversation_id=thread_id,
                        received_at=ts + timedelta(seconds=m),
                        subject=f"Subject {thread_id}",
                        from_address="lead@example.com",
                        to_addresses=json.dumps(["owner@example.com"]),
                        body_plain="z" * 4096,
                        body_html="<p>" + "w" * 4096 + "</p>",
                    )
                )
        else:
            session.add(
                SmtpThread(
                    inbox_id=inbox_id,
                    thread_key=thread_id,
                    subject=f"Subject {thread_id}",
                    last_received_at=ts,
                    is_lead_thread=is_lead,
                )
            )
            for m in range(messages_per_thread):
                session.add(
                    SmtpMessage(
                        inbox_id=inbox_id,
                        message_id=f"{thread_id}-m{m}",
                        thread_key=thread_id,
                        received_at=ts + timedelta(seconds=m),
                        subject=f"Subject {thread_id}",
                        from_address="lead@example.com",
                        to_addresses=json.dumps(["owner@example.com"]),
                        body_plain="q" * 4096,
                        body_html="<p>" + "r" * 4096 + "</p>",
                        direction="received",
                    )
                )
    await session.flush()


@pytest.mark.asyncio
async def test_list_page_statement_count_is_constant_and_no_bodies(session, engine):
    gmail = await make_inbox(session, email="g@example.com", provider="gmail")
    o365 = await make_inbox(session, email="o@example.com", provider="office365")
    smtp = await make_inbox(session, email="s@example.com", provider="smtp")
    await _seed_provider_threads(session, provider="gmail", inbox_id=gmail.id, count=4)
    await _seed_provider_threads(session, provider="office365", inbox_id=o365.id, count=4)
    await _seed_provider_threads(session, provider="smtp", inbox_id=smtp.id, count=4)

    with _StatementRecorder(engine) as small:
        await list_unibox_conversations(session, page=1, page_size=12)
    small_count = len(small.statements)

    # Older extra threads must not change the page's statement count.
    await _seed_provider_threads(
        session, provider="gmail", inbox_id=gmail.id, count=200, start_day=-1
    )
    await _seed_provider_threads(
        session, provider="office365", inbox_id=o365.id, count=200, start_day=-1
    )

    with _StatementRecorder(engine) as large:
        await list_unibox_conversations(session, page=1, page_size=12)
    large_count = len(large.statements)

    assert large_count == small_count
    assert large_count <= 9
    for statement in large.statements:
        lowered = statement.lower()
        assert "body_html" not in lowered
        if "body_plain" in lowered:
            # Only a bounded snippet may be read from the mirror; never a body.
            assert "substr(" in lowered


@pytest.mark.asyncio
async def test_list_pagination_and_lead_filters_still_work(session):
    inbox = await make_inbox(session, email="page@example.com", provider="gmail")
    campaign = await make_campaign(session)
    lead = await make_lead(session, email="lead@example.com")

    base = datetime(2026, 2, 1, 9, 0, 0)
    for i in range(10):
        thread_id = f"thr-{i:02d}"
        is_lead = i < 5
        session.add(
            GmailThread(
                inbox_id=inbox.id,
                thread_id=thread_id,
                snippet="s",
                last_internal_date=_ms(base + timedelta(minutes=i)),
                is_lead_thread=is_lead,
            )
        )
        session.add(
            GmailMessage(
                inbox_id=inbox.id,
                message_id=f"m-{i}",
                thread_id=thread_id,
                internal_date=_ms(base + timedelta(minutes=i)),
                snippet="s",
                headers_json=json.dumps([{"name": "Subject", "value": f"S{i}"}]),
                label_ids_json=json.dumps(["INBOX"]),
            )
        )
        if is_lead:
            cl = CampaignLead(campaign_id=campaign.id, lead_id=lead.id)
            session.add(cl)
            await session.flush()
            cl.enrollment_status = "contacted"
            session.add(
                EmailLog(
                    lead_id=lead.id,
                    campaign_id=campaign.id,
                    sequence_index=i,
                    inbox_id=inbox.id,
                    thread_id=thread_id,
                    subject=f"S{i}",
                )
            )
    await session.flush()

    page1 = await list_unibox_conversations(session, page=1, page_size=4)
    page2 = await list_unibox_conversations(session, page=2, page_size=4)
    assert page1["total"] == 10
    assert page1["page"] == 1 and page1["page_size"] == 4
    assert [i["thread_id"] for i in page1["items"]] == ["thr-09", "thr-08", "thr-07", "thr-06"]
    assert [i["thread_id"] for i in page2["items"]] == ["thr-05", "thr-04", "thr-03", "thr-02"]
    assert not {i["thread_id"] for i in page1["items"]} & {i["thread_id"] for i in page2["items"]}

    leads_only = await list_unibox_conversations(session, page=1, page_size=20, leads_only=True)
    assert leads_only["total"] == 5
    assert all(i["is_lead_thread"] for i in leads_only["items"])
    assert all(i["lead_email"] == "lead@example.com" for i in leads_only["items"])

    contacted = await list_unibox_conversations(
        session, page=1, page_size=20, leads_only=True, lead_status="contacted"
    )
    assert contacted["total"] == 5

    replied = await list_unibox_conversations(
        session, page=1, page_size=20, lead_status="replied"
    )
    assert replied["total"] == 0


@pytest.mark.asyncio
async def test_list_returns_no_body_payload(session):
    inbox = await make_inbox(session, email="nobody@example.com", provider="gmail")
    await _seed_provider_threads(session, provider="gmail", inbox_id=inbox.id, count=1)
    payload = await list_unibox_conversations(session, page=1, page_size=10)
    assert payload["items"][0]["last_message_snippet"] == "body snippet 0"
    assert "body_plain" not in payload["items"][0]
    assert "body_html" not in payload["items"][0]


@pytest.mark.asyncio
async def test_giant_thread_returns_capped_window_with_has_more(session):
    inbox = await make_inbox(session, email="giant@example.com", provider="gmail")
    total = THREAD_MESSAGE_PAGE_SIZE + 100
    base = datetime(2026, 3, 1, 9, 0, 0)
    thread_id = "giant-thread"
    session.add(
        GmailThread(
            inbox_id=inbox.id,
            thread_id=thread_id,
            snippet="latest",
            last_internal_date=_ms(base + timedelta(seconds=total - 1)),
        )
    )
    session.add_all(
        [
            GmailMessage(
                inbox_id=inbox.id,
                message_id=f"g-{i:04d}",
                thread_id=thread_id,
                internal_date=_ms(base + timedelta(seconds=i)),
                snippet=f"s{i}",
                headers_json=json.dumps([{"name": "Subject", "value": "Giant"}]),
                label_ids_json=json.dumps(["INBOX"]),
                body_plain="body",
                body_html="",
            )
            for i in range(total)
        ]
    )
    await session.flush()

    payload = await get_thread_messages(session, thread_id=thread_id, inbox_id=inbox.id)
    assert payload["has_more"] is True
    assert len(payload["messages"]) == THREAD_MESSAGE_PAGE_SIZE
    ids = [m["message_id"] for m in payload["messages"]]
    assert ids == [f"g-{i:04d}" for i in range(total - THREAD_MESSAGE_PAGE_SIZE, total)]
    assert ids == sorted(ids)
    assert payload["subject"] == "Giant"

    small_thread = "small-thread"
    session.add(
        GmailThread(
            inbox_id=inbox.id,
            thread_id=small_thread,
            snippet="only",
            last_internal_date=_ms(base),
        )
    )
    session.add(
        GmailMessage(
            inbox_id=inbox.id,
            message_id="small-1",
            thread_id=small_thread,
            internal_date=_ms(base),
            snippet="only",
            headers_json=json.dumps([{"name": "Subject", "value": "Small"}]),
            label_ids_json=json.dumps(["INBOX"]),
        )
    )
    await session.flush()
    small = await get_thread_messages(session, thread_id=small_thread, inbox_id=inbox.id)
    assert small["has_more"] is False
    assert [m["message_id"] for m in small["messages"]] == ["small-1"]


@pytest.mark.asyncio
async def test_run_inboxes_bounded_runs_all_and_records_failures():
    seen: list[int] = []
    state = {"active": 0, "peak": 0}

    async def worker(inbox_id: int) -> bool:
        seen.append(inbox_id)
        state["active"] += 1
        state["peak"] = max(state["peak"], state["active"])
        try:
            await asyncio.sleep(0.005)
            if inbox_id in (3, 7):
                return False
            if inbox_id == 5:
                raise RuntimeError("provider exploded")
            return True
        finally:
            state["active"] -= 1

    succeeded, failed = await run_inboxes_bounded(
        list(range(1, 21)), worker, concurrency=3, batch_size=6
    )

    assert sorted(seen) == list(range(1, 21))
    assert succeeded == 17
    assert sorted(failed) == [3, 5, 7]
    assert state["peak"] <= 3


@pytest.mark.asyncio
async def test_sync_all_inboxes_keeps_going_after_a_failure(session, monkeypatch):
    import app.unibox as unibox_mod

    attempted: list[int] = []

    async def fake_ids() -> list[int]:
        return [1, 2, 3, 4, 5]

    async def fake_sync(inbox_id: int, reason: str = "scheduled") -> bool:
        attempted.append(inbox_id)
        return inbox_id != 3

    monkeypatch.setattr(unibox_mod, "_syncable_inbox_ids", fake_ids)
    monkeypatch.setattr(unibox_mod, "sync_single_inbox", fake_sync)

    count = await unibox_mod.sync_all_inboxes(reason="unit")
    assert sorted(attempted) == [1, 2, 3, 4, 5]
    assert count == 4


@pytest.mark.asyncio
async def test_newest_thread_is_not_crowded_out_by_null_dates(session):
    """A LIMIT on the provider query must prefer real timestamps over NULLs.

    Postgres orders ``DESC`` with NULLs first, so threads mirrored without a
    date could otherwise fill the page and hide the true newest threads.
    """
    inbox = await make_inbox(session, email="nulls@example.com", provider="gmail")
    base = datetime(2026, 4, 1, 9, 0, 0)
    session.add_all(
        [
            GmailThread(
                inbox_id=inbox.id,
                thread_id=f"no-date-{i:02d}",
                snippet="",
                last_internal_date=None,
            )
            for i in range(60)
        ]
    )
    session.add(
        GmailThread(
            inbox_id=inbox.id,
            thread_id="newest-real",
            snippet="newest",
            last_internal_date=_ms(base),
        )
    )
    await session.flush()

    payload = await list_unibox_conversations(session, page=1, page_size=5)

    assert payload["total"] == 61
    assert payload["items"][0]["thread_id"] == "newest-real"
    assert all(item["thread_id"] != "newest-real" for item in payload["items"][1:])


@pytest.mark.asyncio
async def test_unread_replies_first_then_newest_across_pages(session):
    gmail = await make_inbox(session, email="u-g@example.com", provider="gmail")
    o365 = await make_inbox(session, email="u-o@example.com", provider="office365")
    smtp = await make_inbox(session, email="u-s@example.com", provider="smtp")
    base = datetime(2026, 5, 1, 9, 0, 0)

    session.add_all(
        [
            # Older unread reply must still outrank every read thread.
            GmailThread(
                inbox_id=gmail.id,
                thread_id="gmail-unread",
                snippet="",
                last_internal_date=_ms(base - timedelta(days=10)),
                unread_lead_reply=True,
            ),
            Office365Thread(
                inbox_id=o365.id,
                conversation_id="o365-unread",
                subject="",
                last_received_at=base - timedelta(days=20),
                unread_lead_reply=True,
            ),
            SmtpThread(
                inbox_id=smtp.id,
                thread_key="smtp-read-newest",
                subject="",
                last_received_at=base + timedelta(days=5),
            ),
            GmailThread(
                inbox_id=gmail.id,
                thread_id="gmail-read",
                snippet="",
                last_internal_date=_ms(base),
            ),
            Office365Thread(
                inbox_id=o365.id,
                conversation_id="o365-read",
                subject="",
                last_received_at=base + timedelta(days=2),
            ),
        ]
    )
    await session.flush()

    expected = [
        "gmail-unread",  # unread, newer than the o365 unread
        "o365-unread",
        "smtp-read-newest",
        "o365-read",
        "gmail-read",
    ]
    seen: list[str] = []
    for page in (1, 2, 3):
        payload = await list_unibox_conversations(session, page=page, page_size=2)
        assert payload["total"] == 5
        seen.extend(item["thread_id"] for item in payload["items"])
    assert seen == expected


@pytest.mark.asyncio
async def test_detail_window_ignores_null_dates(session):
    inbox = await make_inbox(session, email="detail-nulls@example.com", provider="smtp")
    base = datetime(2026, 6, 1, 9, 0, 0)
    thread_key = "detail-null-thread"
    session.add(
        SmtpThread(
            inbox_id=inbox.id,
            thread_key=thread_key,
            subject="Detail nulls",
            last_received_at=base + timedelta(seconds=THREAD_MESSAGE_PAGE_SIZE),
        )
    )
    session.add_all(
        [
            SmtpMessage(
                inbox_id=inbox.id,
                message_id=f"null-{i}",
                thread_key=thread_key,
                received_at=None,
                subject="no date",
                from_address="lead@example.com",
                to_addresses="[]",
                body_plain="null date",
                direction="received",
            )
            for i in range(3)
        ]
    )
    session.add_all(
        [
            SmtpMessage(
                inbox_id=inbox.id,
                message_id=f"real-{i:04d}",
                thread_key=thread_key,
                received_at=base + timedelta(seconds=i),
                subject="dated",
                from_address="lead@example.com",
                to_addresses="[]",
                body_plain="dated",
                direction="received",
            )
            for i in range(THREAD_MESSAGE_PAGE_SIZE + 1)
        ]
    )
    await session.flush()

    payload = await get_thread_messages(session, thread_id=thread_key, inbox_id=inbox.id)

    assert payload["has_more"] is True
    ids = [m["message_id"] for m in payload["messages"]]
    assert len(ids) == THREAD_MESSAGE_PAGE_SIZE
    assert ids[-1] == f"real-{THREAD_MESSAGE_PAGE_SIZE:04d}"
    assert not [mid for mid in ids if mid.startswith("null-")]


@pytest.mark.asyncio
async def test_backfill_restart_skips_already_mirrored_messages(session, monkeypatch):
    """A replayed backfill window only fetches what the crash left unprocessed."""
    from app.models import GmailAccount, GmailSyncState
    from app.unibox import _backfill_older_window

    inbox = await make_inbox(session, email="bf@example.com", provider="gmail")
    oldest = datetime(2026, 7, 1, 9, 0, 0)
    session.add(
        GmailAccount(
            inbox_id=inbox.id,
            google_email="bf@example.com",
            access_token="token",
            refresh_token="refresh",
        )
    )
    session.add(GmailSyncState(inbox_id=inbox.id, oldest_internal_date=_ms(oldest)))
    session.add(
        GmailThread(
            inbox_id=inbox.id,
            thread_id="bf-thread",
            snippet="old",
            last_internal_date=_ms(oldest),
        )
    )
    session.add(
        GmailMessage(
            inbox_id=inbox.id,
            message_id="already",
            thread_id="bf-thread",
            internal_date=_ms(oldest),
        )
    )
    await session.commit()

    older = oldest - timedelta(days=1)
    fetched: list[str] = []

    def fake_get_message(access_token, message_id, **kwargs):
        fetched.append(message_id)
        return {
            "id": message_id,
            "threadId": "bf-thread",
            "internalDate": str(_ms(older)),
            "snippet": "fresh",
            "labelIds": ["INBOX"],
            "payload": {"headers": [{"name": "Subject", "value": "Fresh"}]},
        }

    monkeypatch.setattr(
        "app.unibox._gmail_list_message_ids_in_window",
        lambda *args, **kwargs: ["already", "fresh"],
    )
    monkeypatch.setattr("app.unibox._gmail_get_message", fake_get_message)

    touched, meta = await _backfill_older_window(session, inbox, window_days=7)

    assert fetched == ["fresh"]
    assert meta["messages_synced"] == 2
    assert touched == {(inbox.id, "bf-thread")}
    state = (
        await session.execute(
            select(GmailSyncState).where(GmailSyncState.inbox_id == inbox.id)
        )
    ).scalar_one()
    assert state.oldest_internal_date == _ms(older)


@pytest.mark.asyncio
async def test_list_falls_back_to_thread_snippet_without_message_rows(session):
    """HEAD used the latest message, then the thread snippet; keep that order."""
    inbox = await make_inbox(session, email="fallback@example.com", provider="gmail")
    session.add(
        GmailThread(
            inbox_id=inbox.id,
            thread_id="no-messages",
            snippet="thread-only snippet",
            last_internal_date=_ms(datetime(2026, 8, 1, 9, 0, 0)),
        )
    )
    await session.flush()

    payload = await list_unibox_conversations(session, page=1, page_size=10)

    item = payload["items"][0]
    assert item["last_message_snippet"] == "thread-only snippet"
    assert item["subject"] == "(no subject)"
