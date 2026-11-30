"""Synthetic scale harness.

Seeds a dedicated database and times the queries the app runs on its hot
paths. Use a *disposable* database, never a real one:

    createdb quickly_perf
    .venv/bin/python scripts/perf/harness.py seed --leads 100000 --logs 300000
    .venv/bin/python scripts/perf/harness.py bench

``seed`` also creates a controlled backlog (overdue and today-due slots,
paused campaign/inbox slots, sent-today logs, opens/clicks/replies) so the
send-loop and analytics benchmarks see non-zero rows.  ``backlog`` adds the
same rows to an already-seeded database; it is idempotent.

The benchmark calls the real route functions and mirrors the SQL the send
jobs use, so a change in app code shows up here without a running server.
Every run prints the row counts it measured against, so a "faster" number
can always be tied to a dataset.
"""
from __future__ import annotations

import argparse
import asyncio
import inspect
import os
import statistics
import sys
import time
from datetime import datetime, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.database import Base
from app.models import (
    Campaign,
    CampaignInbox,
    CampaignLead,
    EmailClick,
    EmailLog,
    EmailOpen,
    Inbox,
    Lead,
    LeadReply,
    QueueSlot,
    Sequence,
)

DEFAULT_URL = "postgresql+asyncpg://postgres:postgres@localhost:5434/quickly_perf"

BACKLOG_CAMPAIGN = "perf-backlog"
PAUSED_CAMPAIGN = "perf-paused"
PAUSED_INBOX = "perf-paused@example.com"

BACKLOG_OVERDUE = 20_000
BACKLOG_TODAY = 300
BACKLOG_PAUSED_CAMPAIGN = 100
BACKLOG_PAUSED_INBOX = 100
BACKLOG_TODAY_LOGS = 2_000
BACKLOG_OPENS = 60_000
BACKLOG_CLICKS = 20_000

BATCH = 5_000


def _session_factory(url: str) -> async_sessionmaker:
    engine = create_async_engine(url, pool_size=5, max_overflow=5)
    return async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)


def _today_anchor(now: datetime) -> datetime:
    """A timestamp inside today that is at or before *now* when possible."""
    day_start = now.replace(hour=0, minute=0, second=0, microsecond=0)
    return max(day_start + timedelta(minutes=1), now - timedelta(hours=2))


async def _add_leads_with_slots(
    session,
    campaign_id: int,
    emails: list[str],
    inbox_ids: list[int],
    scheduled_dates: list[datetime],
) -> list[int]:
    """Insert leads, campaign leads and one slot each; return slot ids."""
    slot_ids: list[int] = []
    for start in range(0, len(emails), BATCH):
        chunk = emails[start : start + BATCH]
        result = await session.execute(
            Lead.__table__.insert().returning(Lead.id),
            [{"email": email, "name": email.split("@")[0]} for email in chunk],
        )
        lead_ids = [row[0] for row in result.all()]
        result = await session.execute(
            CampaignLead.__table__.insert().returning(CampaignLead.id),
            [
                {
                    "campaign_id": campaign_id,
                    "lead_id": lead_id,
                    "enrolled_at": datetime.utcnow(),
                    "enrollment_status": "active",
                }
                for lead_id in lead_ids
            ],
        )
        cl_ids = [row[0] for row in result.all()]
        rows = []
        for offset, cl_id in enumerate(cl_ids):
            index = start + offset
            rows.append(
                {
                    "campaign_lead_id": cl_id,
                    "inbox_id": inbox_ids[index % len(inbox_ids)],
                    "sequence_index": 0,
                    "scheduled_date": scheduled_dates[index],
                    "position_in_day": (index % 100) + 1,
                }
            )
        result = await session.execute(
            QueueSlot.__table__.insert().returning(QueueSlot.id), rows
        )
        slot_ids.extend(row[0] for row in result.all())
    return slot_ids


async def ensure_backlog(session) -> dict[str, int]:
    """Create the controlled backlog once; safe to call on every seed run."""
    now = datetime.utcnow()
    anchor = _today_anchor(now)

    existing = await session.scalar(
        select(func.count(QueueSlot.id))
        .join(CampaignLead, QueueSlot.campaign_lead_id == CampaignLead.id)
        .join(Campaign, CampaignLead.campaign_id == Campaign.id)
        .where(Campaign.name == BACKLOG_CAMPAIGN)
    )
    if existing:
        print(f"controlled backlog already present ({existing} slots)")
        await ensure_status_mix(session)
        return {}

    inbox_ids = [
        r[0]
        for r in (
            await session.execute(
                select(Inbox.id).where(Inbox.paused.isnot(True)).order_by(Inbox.id)
            )
        ).all()
    ]
    paused_inbox = Inbox(
        email=PAUSED_INBOX,
        max_emails_per_day=100,
        wait_minutes_between=5,
        paused=True,
    )
    session.add(paused_inbox)
    backlog_campaign = Campaign(
        name=BACKLOG_CAMPAIGN,
        sending_days=[0, 1, 2, 3, 4, 5, 6],
        sending_hours_start="00:00",
        sending_hours_end="23:59",
        paused=False,
    )
    paused_campaign = Campaign(
        name=PAUSED_CAMPAIGN,
        sending_days=[0, 1, 2, 3, 4, 5, 6],
        sending_hours_start="00:00",
        sending_hours_end="23:59",
        paused=True,
    )
    session.add_all([backlog_campaign, paused_campaign])
    await session.flush()
    for campaign in (backlog_campaign, paused_campaign):
        session.add(
            Sequence(
                campaign_id=campaign.id,
                position=0,
                subject="perf step 0",
                body="body",
                wait_days_after_previous=0,
            )
        )
        for inbox_id in inbox_ids:
            session.add(CampaignInbox(campaign_id=campaign.id, inbox_id=inbox_id))
    await session.flush()

    # Bulk overdue work: the scan must bound this instead of loading it all.
    overdue_dates = [
        anchor - timedelta(days=1, seconds=i) for i in range(BACKLOG_OVERDUE)
    ]
    await _add_leads_with_slots(
        session,
        backlog_campaign.id,
        [f"perf-backlog-{i}@example.com" for i in range(BACKLOG_OVERDUE)],
        inbox_ids,
        overdue_dates,
    )

    # Work due today for the per-inbox send-job query.
    await _add_leads_with_slots(
        session,
        backlog_campaign.id,
        [f"perf-today-{i}@example.com" for i in range(BACKLOG_TODAY)],
        inbox_ids[:1],
        [anchor + timedelta(seconds=i) for i in range(BACKLOG_TODAY)],
    )

    # Work the scan must filter out (paused campaign / paused inbox).
    await _add_leads_with_slots(
        session,
        paused_campaign.id,
        [f"perf-paused-campaign-{i}@example.com" for i in range(BACKLOG_PAUSED_CAMPAIGN)],
        inbox_ids[:1],
        [anchor - timedelta(hours=1, seconds=i) for i in range(BACKLOG_PAUSED_CAMPAIGN)],
    )
    await _add_leads_with_slots(
        session,
        backlog_campaign.id,
        [f"perf-paused-inbox-{i}@example.com" for i in range(BACKLOG_PAUSED_INBOX)],
        [paused_inbox.id],
        [anchor - timedelta(hours=1, seconds=i) for i in range(BACKLOG_PAUSED_INBOX)],
    )
    await session.commit()

    # Sent-today logs for the daily-quota count.
    first_campaign_id = await session.scalar(select(Campaign.id).order_by(Campaign.id).limit(1))
    lead_ids = [
        r[0]
        for r in (
            await session.execute(
                select(CampaignLead.lead_id)
                .where(CampaignLead.campaign_id == first_campaign_id)
                .order_by(CampaignLead.id)
                .limit(BACKLOG_TODAY_LOGS)
            )
        ).all()
    ]
    for start in range(0, len(lead_ids), BATCH):
        chunk = lead_ids[start : start + BATCH]
        await session.execute(
            EmailLog.__table__.insert(),
            [
                {
                    "lead_id": lead_id,
                    "campaign_id": first_campaign_id,
                    "inbox_id": inbox_ids[0],
                    "sequence_index": 0,
                    "sent_at": anchor + timedelta(seconds=start + offset),
                    "subject": "perf today log",
                }
                for offset, lead_id in enumerate(chunk)
            ],
        )
    await session.commit()

    # Open/click detail for the daily analytics joins.
    log_rows = (
        await session.execute(
            select(EmailLog.id, EmailLog.sent_at)
            .where(EmailLog.campaign_id == first_campaign_id)
            .order_by(EmailLog.id)
        )
    ).all()
    opens = []
    clicks = []
    stride = max(1, len(log_rows) // (BACKLOG_CLICKS or 1))
    click_rows = log_rows[::stride][:BACKLOG_CLICKS]
    for i, (log_id, sent_at) in enumerate(click_rows):
        opened_at = (sent_at or now) + timedelta(minutes=5)
        clicks.append(
            {"email_log_id": log_id, "ip_address": f"10.0.{i % 250}.1", "clicked_at": opened_at}
        )
        for j in range(3):
            opens.append(
                {
                    "email_log_id": log_id,
                    "ip_address": f"10.1.{i % 250}.{j}",
                    "opened_at": opened_at + timedelta(minutes=j),
                }
            )
    for start in range(0, len(clicks), BATCH):
        await session.execute(EmailClick.__table__.insert(), clicks[start : start + BATCH])
    for start in range(0, len(opens), BATCH):
        await session.execute(EmailOpen.__table__.insert(), opens[start : start + BATCH])
    await session.commit()

    await ensure_status_mix(session)

    counts = await dataset_counts(session, first_campaign_id)
    print(
        "controlled backlog: "
        + ", ".join(f"{key}={value}" for key, value in counts.items()),
        flush=True,
    )
    return counts


async def ensure_status_mix(session) -> None:
    """Give the campaign's sent history opened/clicked/replied/status rows.

    Ids are correlated with campaign assignment in the synthetic seed (campaign
    is chosen by lead index), so the moduli are chosen to keep every campaign's
    rows represented.
    """
    anchor = _today_anchor(datetime.utcnow())
    first_campaign_id = await session.scalar(select(Campaign.id).order_by(Campaign.id).limit(1))
    await session.execute(
        Inbox.__table__.update()
        .where(Inbox.email == PAUSED_INBOX)
        .values(paused=True)
    )
    await session.execute(
        EmailLog.__table__.update()
        .where(EmailLog.campaign_id == first_campaign_id, EmailLog.id % 7 == 0)
        .values(opened=True)
    )
    await session.execute(
        EmailLog.__table__.update()
        .where(EmailLog.campaign_id == first_campaign_id, EmailLog.id % 13 == 0)
        .values(clicked=True)
    )
    await session.execute(
        CampaignLead.__table__.update()
        .where(CampaignLead.campaign_id == first_campaign_id, CampaignLead.id % 97 == 0)
        .values(interest_status="interested")
    )
    await session.execute(
        CampaignLead.__table__.update()
        .where(CampaignLead.campaign_id == first_campaign_id, CampaignLead.id % 199 == 0)
        .values(enrollment_status="bounced")
    )
    await session.execute(
        CampaignLead.__table__.update()
        .where(CampaignLead.campaign_id == first_campaign_id, CampaignLead.id % 211 == 0)
        .values(enrollment_status="unsubscribed")
    )
    reply_lead_ids = [
        r[0]
        for r in (
            await session.execute(
                select(CampaignLead.lead_id)
                .where(CampaignLead.campaign_id == first_campaign_id, CampaignLead.id % 101 == 0)
                .order_by(CampaignLead.id)
            )
        ).all()
    ]
    if reply_lead_ids:
        existing_replies = set(
            r[0]
            for r in (
                await session.execute(
                    select(LeadReply.lead_id).where(
                        LeadReply.campaign_id == first_campaign_id,
                        LeadReply.lead_id.in_(reply_lead_ids),
                    )
                )
            ).all()
        )
        rows = [
            {
                "lead_id": lead_id,
                "campaign_id": first_campaign_id,
                "replied_at": anchor - timedelta(hours=index % 24),
            }
            for index, lead_id in enumerate(reply_lead_ids)
            if lead_id not in existing_replies
        ]
        if rows:
            await session.execute(LeadReply.__table__.insert(), rows)
    await session.commit()
    await session.execute(text("ANALYZE"))


async def dataset_counts(session, campaign_id: int | None = None, now: datetime | None = None) -> dict[str, int]:
    """Row counts that make a benchmark run reproducible."""
    now = now or datetime.utcnow()
    day_start = now.replace(hour=0, minute=0, second=0, microsecond=0)
    if campaign_id is None:
        campaign_id = await session.scalar(select(Campaign.id).order_by(Campaign.id).limit(1))
    excluded = (
        select(func.count(QueueSlot.id))
        .join(CampaignLead, QueueSlot.campaign_lead_id == CampaignLead.id)
        .join(Campaign, CampaignLead.campaign_id == Campaign.id)
        .join(Inbox, QueueSlot.inbox_id == Inbox.id)
        .where(
            QueueSlot.scheduled_date <= now,
            (Campaign.paused.is_(True)) | (Inbox.paused.is_(True)),
        )
    )
    return {
        "leads": await session.scalar(select(func.count(Lead.id))) or 0,
        "campaigns": await session.scalar(select(func.count(Campaign.id))) or 0,
        "slots": await session.scalar(select(func.count(QueueSlot.id))) or 0,
        "logs": await session.scalar(select(func.count(EmailLog.id))) or 0,
        "inboxes": await session.scalar(select(func.count(Inbox.id))) or 0,
        "slots_overdue": await session.scalar(
            select(func.count(QueueSlot.id)).where(QueueSlot.scheduled_date <= now)
        )
        or 0,
        "slots_due_60s": await session.scalar(
            select(func.count(QueueSlot.id)).where(
                QueueSlot.scheduled_date <= now + timedelta(seconds=60)
            )
        )
        or 0,
        "slots_due_excluded": await session.scalar(excluded) or 0,
        "logs_sent_today": await session.scalar(
            select(func.count(EmailLog.id)).where(
                EmailLog.sent_at >= day_start,
                EmailLog.sent_at < day_start + timedelta(days=1),
            )
        )
        or 0,
        "campaign_logs": await session.scalar(
            select(func.count(EmailLog.id)).where(EmailLog.campaign_id == campaign_id)
        )
        or 0,
        "campaign_replies": await session.scalar(
            select(func.count(LeadReply.id)).where(LeadReply.campaign_id == campaign_id)
        )
        or 0,
        "campaign_opened": await session.scalar(
            select(func.count(EmailLog.id)).where(
                EmailLog.campaign_id == campaign_id, EmailLog.opened.is_(True)
            )
        )
        or 0,
        "campaign_clicked": await session.scalar(
            select(func.count(EmailLog.id)).where(
                EmailLog.campaign_id == campaign_id, EmailLog.clicked.is_(True)
            )
        )
        or 0,
    }


async def seed(url: str, leads: int, campaigns: int, steps: int, logs: int, inboxes: int) -> None:
    session_maker = _session_factory(url)
    async with session_maker() as session:
        async with session.bind.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)

        existing = await session.scalar(select(func.count(Lead.id)))
        if existing:
            print(f"database already holds {existing} leads; skipping seed")
            await ensure_backlog(session)
            return

        inbox_ids = []
        for i in range(inboxes):
            inbox = Inbox(
                email=f"perf{i}@example.com",
                max_emails_per_day=100,
                wait_minutes_between=5,
                provider="gmail",
            )
            session.add(inbox)
            await session.flush()
            inbox_ids.append(inbox.id)

        campaign_ids = []
        for c in range(campaigns):
            campaign = Campaign(
                name=f"perf-campaign-{c}",
                sending_days=[0, 1, 2, 3, 4],
                sending_hours_start="09:00",
                sending_hours_end="17:00",
            )
            session.add(campaign)
            await session.flush()
            campaign_ids.append(campaign.id)
            for inbox_id in inbox_ids:
                session.add(CampaignInbox(campaign_id=campaign.id, inbox_id=inbox_id))
            for s in range(steps):
                session.add(
                    Sequence(
                        campaign_id=campaign.id,
                        position=s,
                        subject=f"step {s}",
                        body="body",
                        wait_days_after_previous=0 if s == 0 else 7,
                    )
                )
        await session.commit()
        print(f"campaigns={campaign_ids} inboxes={inbox_ids}")

        slot_base = datetime.utcnow()
        lead_rows: list[dict] = []
        started = time.perf_counter()
        for start in range(0, leads, BATCH):
            batch = [
                {"email": f"lead{i}@example.com", "name": f"Lead {i}"}
                for i in range(start, min(start + BATCH, leads))
            ]
            result = await session.execute(
                Lead.__table__.insert().returning(Lead.id), batch
            )
            ids = [r[0] for r in result.all()]
            cl_rows = [
                {
                    "campaign_id": campaign_ids[i % campaigns],
                    "lead_id": lid,
                    "enrolled_at": datetime.utcnow(),
                    "enrollment_status": "active",
                }
                for i, lid in enumerate(ids, start=start)
            ]
            result = await session.execute(
                CampaignLead.__table__.insert().returning(CampaignLead.id), cl_rows
            )
            cl_ids = [r[0] for r in result.all()]
            slots = []
            for offset, cl_id in enumerate(cl_ids):
                lead_index = start + offset
                day = (lead_index // len(inbox_ids)) % 45
                inbox_id = inbox_ids[lead_index % len(inbox_ids)]
                for s in range(steps):
                    slots.append(
                        {
                            "campaign_lead_id": cl_id,
                            "inbox_id": inbox_id,
                            "sequence_index": s,
                            "scheduled_date": slot_base
                            + timedelta(days=day + 7 * s, minutes=lead_index % 480),
                            "position_in_day": (lead_index % 100) + 1,
                        }
                    )
            for s in range(0, len(slots), BATCH):
                await session.execute(QueueSlot.__table__.insert(), slots[s : s + BATCH])
            await session.commit()
            done = min(start + BATCH, leads)
            print(
                f"leads {done}/{leads} ({done / leads:.0%}) elapsed={time.perf_counter() - started:.1f}s",
                flush=True,
            )

        for start in range(0, logs, BATCH):
            rows = []
            for i in range(start, min(start + BATCH, logs)):
                campaign_idx = i % campaigns
                rows.append(
                    {
                        "lead_id": (i % leads) + 1,
                        "campaign_id": campaign_ids[campaign_idx],
                        "inbox_id": inbox_ids[i % len(inbox_ids)],
                        "sequence_index": i % steps,
                        "sent_at": slot_base - timedelta(days=i % 90, minutes=i % 1440),
                        "subject": "perf log",
                    }
                )
            await session.execute(EmailLog.__table__.insert(), rows)
            await session.commit()
            if start % (BATCH * 10) == 0:
                print(f"logs {start}/{logs}", flush=True)

        await ensure_backlog(session)
        # Fresh bulk loads leave stale planner statistics; without this the
        # bounded scans pick a bitmap+sort plan and look far slower than they are.
        if session.bind.dialect.name == "postgresql":
            await session.execute(text("ANALYZE queue_slot"))
            await session.execute(text("ANALYZE campaign_lead"))
            await session.execute(text("ANALYZE email_log"))
            await session.execute(text("ANALYZE campaign"))
            await session.execute(text("ANALYZE inbox"))
            await session.execute(text("ANALYZE lead"))
            await session.commit()
        print(f"seed done in {time.perf_counter() - started:.1f}s")


async def bench(url: str) -> None:
    from app.routers.analytics import daily_analytics
    from app.routers.campaigns import (
        list_campaign_leads_page,
        list_queue,
        list_sent_emails,
        list_sent_emails_page,
        queue_summary,
    )

    session_maker = _session_factory(url)
    async with session_maker() as session:
        campaign_id = await session.scalar(select(Campaign.id).order_by(Campaign.id).limit(1))
        inbox_id = await session.scalar(select(Inbox.id).order_by(Inbox.id).limit(1))
        now = datetime.utcnow()
        day_start = now.replace(hour=0, minute=0, second=0, microsecond=0)
        day_end = day_start + timedelta(days=1)
        counts = await dataset_counts(session, campaign_id, now)

        timings = []

        async def measure(label, coro_factory, repeats=3):
            samples = []
            last = None
            for _ in range(repeats):
                started = time.perf_counter()
                last = await coro_factory()
                samples.append((time.perf_counter() - started) * 1000)
            timings.append((label, statistics.median(samples), last))

        await measure(
            "queue page (100 rows)",
            lambda: list_queue(campaign_id, page=1, page_size=100, lead_email="", db=session),
        )
        campaign_slots = await session.scalar(
            select(func.count(QueueSlot.id))
            .join(CampaignLead, QueueSlot.campaign_lead_id == CampaignLead.id)
            .where(CampaignLead.campaign_id == campaign_id)
        )
        last_page = max(1, -(-(campaign_slots or 0) // 100))
        await measure(
            "queue page (last page)",
            lambda: list_queue(
                campaign_id, page=last_page, page_size=100, lead_email="", db=session
            ),
        )
        await measure("queue summary", lambda: queue_summary(campaign_id, db=session))
        await measure(
            "campaign leads page",
            lambda: list_campaign_leads_page(
                campaign_id, page=1, page_size=100, search="", db=session
            ),
        )
        await measure(
            "analytics daily (30d)",
            lambda: daily_analytics(
                start_date=(now - timedelta(days=30)).date().isoformat(),
                end_date=now.date().isoformat(),
                campaign_id=[campaign_id],
                db=session,
            ),
        )

        try:
            from app.routers.analytics import distinct_lead_count

            await measure(
                "analytics distinct leads (30d)",
                lambda: distinct_lead_count(
                    start_date=(now - timedelta(days=30)).date().isoformat(),
                    end_date=now.date().isoformat(),
                    campaign_id=[campaign_id],
                    db=session,
                ),
            )
        except ImportError:
            timings.append(("analytics distinct leads (30d)", None, "not available"))

        sent_page_filters = "filter" in inspect.signature(list_sent_emails_page).parameters

        def _sent_page(filter_value):
            kwargs = dict(page=1, page_size=100, lead_email="", db=session)
            if sent_page_filters:
                kwargs["filter"] = filter_value
            return list_sent_emails_page(campaign_id, **kwargs)

        await measure("sent page (100 rows, all)", lambda: _sent_page("all"))
        for sent_filter in ("opened", "replied", "bounced"):
            if not sent_page_filters:
                timings.append((f"sent page (100 rows, {sent_filter})", None, "not available"))
                continue
            await measure(
                f"sent page (100 rows, {sent_filter})",
                lambda f=sent_filter: _sent_page(f),
            )

        # What the analytics panel used to download on open.
        await measure(
            "sent history (unpaginated)",
            lambda: list_sent_emails(campaign_id, db=session),
            repeats=1,
        )

        # The daily-quota count, old and new predicate.
        async def sent_today_func_date():
            return await session.scalar(
                select(func.count(EmailLog.id)).where(
                    EmailLog.inbox_id == inbox_id,
                    func.date(EmailLog.sent_at) == now.date(),
                )
            )

        await measure("inbox sent-today count (func.date)", sent_today_func_date)

        async def sent_today_range():
            return await session.scalar(
                select(func.count(EmailLog.id)).where(
                    EmailLog.inbox_id == inbox_id,
                    EmailLog.sent_at >= day_start,
                    EmailLog.sent_at < day_end,
                )
            )

        await measure("inbox sent-today count (half-open)", sent_today_range)

        # Per-inbox due slots, old and new predicate.
        async def due_slots_func_date():
            res = await session.execute(
                select(QueueSlot.id)
                .where(
                    QueueSlot.inbox_id == inbox_id,
                    func.date(QueueSlot.scheduled_date) == now.date(),
                    QueueSlot.scheduled_date <= now,
                )
                .order_by(QueueSlot.scheduled_date, QueueSlot.position_in_day)
            )
            return len(res.all())

        await measure("send-job due slots (func.date)", due_slots_func_date)

        async def due_slots_range():
            res = await session.execute(
                select(QueueSlot.id)
                .where(
                    QueueSlot.inbox_id == inbox_id,
                    QueueSlot.scheduled_date >= day_start,
                    QueueSlot.scheduled_date < day_end,
                    QueueSlot.scheduled_date <= now,
                )
                .order_by(QueueSlot.scheduled_date, QueueSlot.position_in_day)
            )
            return len(res.all())

        await measure("send-job due slots (half-open)", due_slots_range)

        # Slot scan: legacy (all due rows) vs production helper once present.
        legacy_window_end = now + timedelta(seconds=60)

        async def slot_scan_legacy():
            res = await session.execute(
                select(QueueSlot.id, QueueSlot.scheduled_date)
                .where(QueueSlot.scheduled_date <= legacy_window_end)
                .order_by(QueueSlot.scheduled_date, QueueSlot.position_in_day)
            )
            return len(res.all())

        await measure("slot scan (legacy, unbounded)", slot_scan_legacy, repeats=2)

        try:
            from app.jobs import SLOT_SCAN_BATCH, _slot_scan_stmt
        except ImportError:
            timings.append(("slot scan (bounded, active)", None, "not available"))
        else:
            async def slot_scan_bounded():
                stmt = _slot_scan_stmt(now, limit=SLOT_SCAN_BATCH, exclude_ids=set())
                res = await session.execute(stmt)
                return len(res.all())

            await measure(
                f"slot scan (bounded {SLOT_SCAN_BATCH}, active)",
                slot_scan_bounded,
            )

        print(f"\nBENCH against {url}\n{'-' * 68}")
        print("dataset: " + ", ".join(f"{key}={value}" for key, value in counts.items()))
        print("-" * 68)
        for label, ms, last in timings:
            if ms is None:
                print(f"{'n/a':>11}  {label} ({last})")
            else:
                extra = ""
                if isinstance(last, dict) and "total" in last:
                    extra = f"  [total={last['total']}]"
                elif isinstance(last, int):
                    extra = f"  [rows={last}]"
                elif isinstance(last, list):
                    extra = f"  [rows={len(last)}]"
                print(f"{ms:9.1f} ms  {label}{extra}")
        print("-" * 68)


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("command", choices=["seed", "backlog", "bench", "counts"])
    parser.add_argument("--url", default=os.getenv("PERF_DATABASE_URL", DEFAULT_URL))
    parser.add_argument("--leads", type=int, default=100_000)
    parser.add_argument("--campaigns", type=int, default=5)
    parser.add_argument("--steps", type=int, default=3)
    parser.add_argument("--logs", type=int, default=300_000)
    parser.add_argument("--inboxes", type=int, default=10)
    args = parser.parse_args()
    if args.command == "seed":
        asyncio.run(
            seed(args.url, args.leads, args.campaigns, args.steps, args.logs, args.inboxes)
        )
    elif args.command == "backlog":
        asyncio.run(_backlog_command(args.url))
    elif args.command == "counts":
        asyncio.run(_counts_command(args.url))
    else:
        asyncio.run(bench(args.url))


async def _backlog_command(url: str) -> None:
    session_maker = _session_factory(url)
    async with session_maker() as session:
        counts = await ensure_backlog(session)
        if not counts:
            counts = await dataset_counts(session)
        print("dataset: " + ", ".join(f"{key}={value}" for key, value in counts.items()))


async def _counts_command(url: str) -> None:
    session_maker = _session_factory(url)
    async with session_maker() as session:
        counts = await dataset_counts(session)
    print("dataset: " + ", ".join(f"{key}={value}" for key, value in counts.items()))


if __name__ == "__main__":
    main()
