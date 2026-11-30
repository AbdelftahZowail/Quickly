"""Classic (v2.7.0) rebuild: chunked IN-lists, atomic clear, oracle parity."""
import os

import asyncpg
import pytest
import pytest_asyncio
from sqlalchemy import delete, func, insert, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.database import Base
from app.models import (
    Campaign,
    CampaignInbox,
    CampaignLead,
    Inbox,
    Lead,
    QueueSlot,
    Sequence,
)

CLASSIC_URL = (os.getenv("QUICKLY_CLASSIC_TEST_URL") or "").strip()


@pytest_asyncio.fixture
async def db(monkeypatch):
    if not CLASSIC_URL.startswith("postgresql"):
        pytest.skip("set QUICKLY_CLASSIC_TEST_URL to a disposable Postgres")
    # The dump writes one line per enrollment; keep the big fixture quiet.
    monkeypatch.setenv("QUICKLY_TEST_LOGS_DIR", "")
    engine = create_async_engine(CLASSIC_URL)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.drop_all)
        await conn.run_sync(Base.metadata.create_all)
    maker = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    try:
        async with maker() as session:
            yield session
    finally:
        await engine.dispose()


async def seed(session, *, leads: int, steps: int = 1, campaigns: int = 1):
    inbox = Inbox(
        email="classic@test.local",
        max_emails_per_day=50000,
        wait_minutes_between=1,
        provider="gmail",
    )
    session.add(inbox)
    await session.flush()

    camp = Campaign(
        name="Classic",
        sending_days=[0, 1, 2, 3, 4, 5, 6],
        sending_hours_start="00:00",
        sending_hours_end="23:59",
        wait_minutes_between=1,
        stop_on_reply=False,
    )
    session.add(camp)
    await session.flush()
    session.add(CampaignInbox(campaign_id=camp.id, inbox_id=inbox.id, position=0))
    for position in range(steps):
        session.add(
            Sequence(
                campaign_id=camp.id,
                position=position,
                subject=f"s{position}",
                body=f"b{position}",
                wait_days_after_previous=0,
            )
        )
    await session.flush()

    await session.execute(
        insert(Lead),
        [{"email": f"lead{i}@test.local", "name": f"Lead {i}"} for i in range(leads)],
    )
    lead_ids = list((await session.execute(select(Lead.id).order_by(Lead.id))).scalars())
    await session.execute(
        insert(CampaignLead),
        [{"campaign_id": camp.id, "lead_id": lid} for lid in lead_ids],
    )
    await session.commit()
    return camp


async def slot_keys(session):
    rows = await session.execute(
        select(QueueSlot.campaign_lead_id, QueueSlot.sequence_index)
    )
    return set(rows.all())


async def test_rebuild_35000_enrollments(db):
    from app.queue_classic import rebuild_classic

    camp = await seed(db, leads=35000, steps=1)
    try:
        stats = await rebuild_classic(db)
    except asyncpg.InterfaceError as exc:  # pragma: no cover - regression guard
        pytest.fail(f"bind-parameter limit hit: {exc}")

    assert stats["ok"] is True
    assert stats["campaigns_processed"] == 1
    assert stats["total_slots"] > 0
    count = (
        await db.execute(
            select(func.count(QueueSlot.id)).where(
                QueueSlot.campaign_lead_id.in_(
                    select(CampaignLead.id).where(CampaignLead.campaign_id == camp.id)
                )
            )
        )
    ).scalar()
    assert count == stats["total_slots"] == 35000


async def test_failed_rebuild_keeps_previous_queue(db, monkeypatch):
    import app.queue_classic as classic

    await seed(db, leads=5, steps=3)
    await classic.rebuild_classic(db)
    before = await slot_keys(db)
    assert len(before) == 15

    async def boom(_db):
        raise RuntimeError("placement exploded")

    monkeypatch.setattr(classic, "_assign_variants_to_slots", boom)
    with pytest.raises(RuntimeError):
        await classic.rebuild_classic(db)

    assert await slot_keys(db) == before


async def test_classic_uses_vendored_placement(db, monkeypatch):
    import app.queue_classic as classic
    import app.queue_logic_classic as vendored

    assert (
        classic.recalculate_queue_after_sequence_change_for_leads
        is vendored.recalculate_queue_after_sequence_change_for_leads
    )
    assert (
        classic.recalculate_queue_round_robin
        is vendored.recalculate_queue_round_robin
    )

    calls = []
    original = vendored.recalculate_queue_after_sequence_change_for_leads

    async def spy(session, campaign_lead_ids):
        calls.append(len(campaign_lead_ids))
        return await original(session, campaign_lead_ids)

    # The rewritten engine must not be reachable from the classic rebuild.
    import app.queue_logic as rewritten

    async def forbidden(*_args, **_kwargs):
        raise AssertionError("rewritten engine used by classic rebuild")

    monkeypatch.setattr(classic, "recalculate_queue_after_sequence_change_for_leads", spy)
    monkeypatch.setattr(
        rewritten, "recalculate_queue_after_sequence_change_for_leads", forbidden
    )

    await seed(db, leads=4, steps=2)
    stats = await classic.rebuild_classic(db)

    assert calls == [4]
    assert stats["total_slots"] == 8


async def test_parity_with_v2_full_rebuild(db):
    import app.queue_classic as classic
    from app.routers.schedule import recalculate_all_campaigns as v2_rebuild

    await seed(db, leads=20, steps=3)

    classic_stats = await classic.rebuild_classic(db)
    classic_keys = await slot_keys(db)

    await db.execute(delete(QueueSlot))
    await db.commit()

    v2_stats = await v2_rebuild(db)
    v2_keys = await slot_keys(db)

    assert classic_keys == v2_keys
    assert len(classic_keys) == len(v2_keys) == 60
    assert classic_stats["total_slots"] == v2_stats["total_slots"] == 60


async def test_scoped_campaign_recalc_keeps_other_campaign_variants(db, monkeypatch):
    """A campaign-scoped classic rebuild must not re-draw another campaign's variants."""
    import random as random_module

    import app.queue_classic as classic
    from app.models import SequenceVariant

    inbox = Inbox(
        email="scope@test.local",
        max_emails_per_day=1000,
        wait_minutes_between=1,
        provider="gmail",
    )
    db.add(inbox)
    await db.flush()

    variant_by_campaign = {}
    campaigns = []
    for index in range(2):
        camp = Campaign(
            name=f"Scope {index}",
            sending_days=[0, 1, 2, 3, 4, 5, 6],
            sending_hours_start="00:00",
            sending_hours_end="23:59",
            wait_minutes_between=1,
            stop_on_reply=False,
            priority=index,
        )
        db.add(camp)
        await db.flush()
        campaigns.append(camp)
        db.add(CampaignInbox(campaign_id=camp.id, inbox_id=inbox.id, position=0))
        seq = Sequence(
            campaign_id=camp.id,
            position=0,
            subject="s",
            body="b",
            wait_days_after_previous=0,
        )
        db.add(seq)
        await db.flush()
        variant = SequenceVariant(sequence_id=seq.id, label="A", body="va", enabled=True)
        db.add(variant)
        await db.flush()
        variant_by_campaign[camp.id] = variant.id
        for lead_index in range(4):
            lead = Lead(email=f"scope{index}-{lead_index}@test.local", name="x")
            db.add(lead)
            await db.flush()
            db.add(CampaignLead(campaign_id=camp.id, lead_id=lead.id))
    await db.commit()

    monkeypatch.setattr(random_module, "choice", lambda options: options[1])
    await classic.rebuild_classic(db)

    rows = (
        await db.execute(
            select(QueueSlot.campaign_lead_id, QueueSlot.variant_id).join(
                CampaignLead, QueueSlot.campaign_lead_id == CampaignLead.id
            )
        )
    ).all()
    assert len(rows) == 8
    assert all(variant_id is not None for _clid, variant_id in rows)

    target, other = campaigns
    monkeypatch.setattr(random_module, "choice", lambda options: None)
    await classic.recalculate_campaign_classic(db, target.id)

    target_ids = set(
        (
            await db.execute(
                select(CampaignLead.id).where(CampaignLead.campaign_id == target.id)
            )
        ).scalars()
    )
    other_ids = set(
        (
            await db.execute(
                select(CampaignLead.id).where(CampaignLead.campaign_id == other.id)
            )
        ).scalars()
    )
    rows = (
        await db.execute(select(QueueSlot.campaign_lead_id, QueueSlot.variant_id))
    ).all()
    target_variants = {v for clid, v in rows if clid in target_ids}
    other_variants = {v for clid, v in rows if clid in other_ids}
    assert target_variants == {None}
    assert other_variants == {variant_by_campaign[other.id]}

