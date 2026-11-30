"""Leads API routes."""
import asyncio
import csv
import io
import json
import logging
import re
from datetime import datetime
from typing import Literal

from fastapi import APIRouter, BackgroundTasks, Depends, File, HTTPException, Query, UploadFile
from fastapi.responses import StreamingResponse
from sqlalchemy import delete, exists, func, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.campaign_lead_status import LEAD_INTERESTS, normalize_enrollment_status
from app.database import get_db
from app.lead_inbox_resolution import from_inbox_email_by_lead_campaign
from app.models import (
    Campaign,
    CampaignLead,
    EmailLog,
    GmailMessage,
    Inbox,
    Lead,
    LeadReply,
    LeadUnsubscribeToken,
    Notification,
    Office365Message,
    QueueSlot,
)
from app.schemas import (
    LeadBulkDeleteRequest,
    LeadBulkRecoverItem,
    LeadBulkRecoverRequest,
    LeadBulkStatusRequest,
    LeadSelectionRequest,
    LeadCreate,
    LeadRecoverRequest,
    LeadResponse,
    LeadListItem,
    LeadUpdate,
    LeadCampaignInfo,
    MarkReplied,
)

log = logging.getLogger("quickly.routes")

router = APIRouter(prefix="/api/leads", tags=["leads"])


async def _engagement_pair_sets(
    db: AsyncSession, lead_ids: list[int]
) -> tuple[set[tuple[int, int]], set[tuple[int, int]], set[tuple[int, int]]]:
    """(lead_id, campaign_id) sets for opened, clicked, replied."""
    if not lead_ids:
        return set(), set(), set()
    o_res = await db.execute(
        select(EmailLog.lead_id, EmailLog.campaign_id)
        .where(EmailLog.lead_id.in_(lead_ids), EmailLog.opened == True)  # noqa: E712
        .distinct()
    )
    opened = {(r[0], r[1]) for r in o_res.all()}
    c_res = await db.execute(
        select(EmailLog.lead_id, EmailLog.campaign_id)
        .where(EmailLog.lead_id.in_(lead_ids), EmailLog.clicked == True)  # noqa: E712
        .distinct()
    )
    clicked = {(r[0], r[1]) for r in c_res.all()}
    r_res = await db.execute(
        select(LeadReply.lead_id, LeadReply.campaign_id)
        .where(LeadReply.lead_id.in_(lead_ids))
        .distinct()
    )
    replied = {(r[0], r[1]) for r in r_res.all()}
    return opened, clicked, replied


def _lead_to_response(
    lead: Lead,
    opened: set[tuple[int, int]],
    clicked: set[tuple[int, int]],
    replied: set[tuple[int, int]],
    *,
    interactions: list[dict] | None = None,
    inbox_by_pair: dict[tuple[int, int], str] | None = None,
) -> LeadResponse:
    camps = []
    ib = inbox_by_pair or {}
    for cl in lead.campaign_leads:
        c = cl.campaign
        pair = (lead.id, cl.campaign_id)
        camps.append(
            LeadCampaignInfo(
                campaign_id=cl.campaign_id,
                campaign_public_id=c.public_id if c else "",
                campaign_name=c.name if c else "",
                enrolled_at=cl.enrolled_at,
                status=getattr(cl, "enrollment_status", None) or "active",
                interest=cl.interest_status,
                opened=pair in opened,
                clicked=pair in clicked,
                replied=pair in replied,
                sending_paused=cl.sending_paused,
                from_inbox_email=ib.get(pair),
            )
        )
    return LeadResponse(
        id=lead.id,
        email=lead.email,
        name=lead.name or "",
        custom_data=lead.custom_data if isinstance(lead.custom_data, dict) else {},
        provider=lead.provider,
        email_verification_status=lead.email_verification_status,
        created_at=lead.created_at,
        campaigns=camps,
        interactions=interactions or [],
    )


def _lead_to_list_item(
    lead: Lead,
    opened: set[tuple[int, int]],
    clicked: set[tuple[int, int]],
    replied: set[tuple[int, int]],
    *,
    inbox_by_pair: dict[tuple[int, int], str] | None = None,
) -> LeadListItem:
    """List row without custom_data or the interaction timeline."""
    ib = inbox_by_pair or {}
    camps = [
        LeadCampaignInfo(
            campaign_id=cl.campaign_id,
            campaign_public_id=cl.campaign.public_id if cl.campaign else "",
            campaign_name=cl.campaign.name if cl.campaign else "",
            enrolled_at=cl.enrolled_at,
            status=getattr(cl, "enrollment_status", None) or "active",
            interest=cl.interest_status,
            opened=(lead.id, cl.campaign_id) in opened,
            clicked=(lead.id, cl.campaign_id) in clicked,
            replied=(lead.id, cl.campaign_id) in replied,
            sending_paused=cl.sending_paused,
            from_inbox_email=ib.get((lead.id, cl.campaign_id)),
        )
        for cl in lead.campaign_leads
    ]
    return LeadListItem(
        id=lead.id,
        email=lead.email,
        name=lead.name or "",
        provider=lead.provider,
        email_verification_status=lead.email_verification_status,
        created_at=lead.created_at,
        campaigns=camps,
    )


def _lead_query_with_campaigns():
    return select(Lead).options(
        selectinload(Lead.campaign_leads).selectinload(CampaignLead.campaign),
    )


# Parsed interest query: None = no filter; "__unset__" = interest_status IS NULL; else a value in LEAD_INTERESTS.
_INTEREST_FILTER_UNSET = "__unset__"


def _parse_interest_filter_param(raw: str | None) -> str | None:
    if raw is None:
        return None
    s = raw.strip().lower()
    if not s or s in ("none", "null", "unset", "clear", "empty"):
        return _INTEREST_FILTER_UNSET
    if s in LEAD_INTERESTS:
        return s
    raise HTTPException(
        status_code=400,
        detail=f"Invalid interest filter {raw!r}; use one of: unset, {', '.join(sorted(LEAD_INTERESTS))}",
    )


def _campaign_lead_interest_predicate(parsed: str):
    if parsed == _INTEREST_FILTER_UNSET:
        return CampaignLead.interest_status.is_(None)
    return CampaignLead.interest_status == parsed


def _optional_interest_for_stmt(interest: str | None) -> str | None:
    """None = no interest filter. Empty string after strip = no filter."""
    if interest is None:
        return None
    s = interest.strip()
    if not s:
        return None
    return _parse_interest_filter_param(s)


def _lead_filter_conditions(
    *,
    q: str | None,
    status: str | None,
    bad_only: bool,
    interest: str | None,
) -> list:
    """Predicates for one lead-list selection, shared by reads and bulk writes."""
    conds = []
    if bad_only:
        bounced_enrollment = exists(
            select(1).select_from(CampaignLead).where(
                CampaignLead.lead_id == Lead.id,
                CampaignLead.enrollment_status == "bounced",
            )
        )
        conds.append(
            or_(
                Lead.email_verification_status.in_(("invalid", "risky")),
                Lead.status.in_(("invalid", "bounced")),
                bounced_enrollment,
            )
        )

    st = (status or "").strip().lower() or None
    intr = interest

    merged_enrollment_interest = False
    if st and st not in ("invalid", "replied") and intr is not None:
        conds.append(
            exists(
                select(1).select_from(CampaignLead).where(
                    CampaignLead.lead_id == Lead.id,
                    CampaignLead.enrollment_status == st,
                    _campaign_lead_interest_predicate(intr),
                )
            )
        )
        merged_enrollment_interest = True
    elif st == "invalid":
        conds.append(
            or_(
                Lead.email_verification_status == "invalid",
                Lead.status == "invalid",
            )
        )
    elif st == "replied":
        conds.append(
            exists(select(1).select_from(LeadReply).where(LeadReply.lead_id == Lead.id))
        )
    elif st:
        conds.append(
            exists(
                select(1).select_from(CampaignLead).where(
                    CampaignLead.lead_id == Lead.id,
                    CampaignLead.enrollment_status == st,
                )
            )
        )

    if intr is not None and not merged_enrollment_interest:
        conds.append(
            exists(
                select(1).select_from(CampaignLead).where(
                    CampaignLead.lead_id == Lead.id,
                    _campaign_lead_interest_predicate(intr),
                )
            )
        )

    if q and q.strip():
        pat = f"%{q.strip()}%"
        conds.append(or_(Lead.email.ilike(pat), Lead.name.ilike(pat)))
    return conds


def _build_leads_stmt(
    *,
    q: str | None,
    status: str | None,
    bad_only: bool,
    interest: str | None,
):
    conds = _lead_filter_conditions(q=q, status=status, bad_only=bad_only, interest=interest)
    return _lead_query_with_campaigns().where(*conds).order_by(Lead.id.desc())


async def _reset_all_enrollments_for_lead(db: AsyncSession, lead_id: int) -> None:
    res = await db.execute(select(CampaignLead).where(CampaignLead.lead_id == lead_id))
    for cl in res.scalars().all():
        cl.enrollment_status = "active"
        cl.interest_status = None
        cl.sending_paused = False


_EMAIL_RE = re.compile(r"[A-Z0-9._%+\-]+@[A-Z0-9.\-]+\.[A-Z]{2,}", re.IGNORECASE)
_EXTERNAL_MAIL_CHUNK = 40
# The unpaginated list endpoint can carry thousands of leads; address matching
# is a scan per chunk, so it is only done for small batches. The single-lead
# timeline always runs it.
_EXTERNAL_MAIL_BATCH_LIMIT = 200


def _emails_in(value: str) -> set[str]:
    return {m.group(0).strip().lower() for m in _EMAIL_RE.finditer(value or "")}


def _like_contains(value: str) -> str:
    escaped = value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return f"%{escaped}%"


def _normalise_message_id(value: str | None) -> str:
    return (value or "").strip().strip("<>").strip().lower()


def _gmail_event(msg: GmailMessage, direction: str, kind: str, subject: str) -> dict:
    at = None
    if msg.internal_date is not None:
        at = datetime.utcfromtimestamp(int(msg.internal_date) / 1000.0).isoformat() + "Z"
    return {
        "direction": direction,
        "kind": kind,
        "channel": "gmail",
        "at": at or (msg.updated_at.isoformat() if msg.updated_at else None),
        "inbox_id": msg.inbox_id,
        "message_id": msg.message_id,
        "thread_id": msg.thread_id,
        "subject": subject,
        "snippet": (msg.snippet or "")[:500],
    }


def _o365_event(msg: Office365Message, direction: str, kind: str) -> dict:
    return {
        "direction": direction,
        "kind": kind,
        "channel": "office365",
        "at": msg.received_at.isoformat() if msg.received_at else None,
        "inbox_id": msg.inbox_id,
        "message_id": msg.message_id,
        "thread_id": msg.conversation_id,
        "subject": msg.subject or "",
        "snippet": (msg.body_plain or msg.body_html or "")[:500],
    }


async def _external_mail_events(
    db: AsyncSession,
    email_to_leads: dict[str, list[int]],
    sent_message_ids: dict[int, set[str]],
) -> dict[int, list[dict]]:
    """Synced mailbox messages whose From/To/Cc mentions a lead.

    Matches by address rather than by thread, so mail sent or received outside
    Quickly's own sequences still appears. Messages already represented by an
    ``EmailLog`` row are skipped by Message-Id.
    """
    events: dict[int, list[dict]] = {}
    emails = [e for e in email_to_leads if e]
    if not emails:
        return events

    from app.unibox import _header_value

    inbox_rows = await db.execute(
        select(Inbox.email)
    )
    inbox_emails = {(row[0] or "").strip().lower() for row in inbox_rows.all() if row[0]}

    def classify(email: str, senders: set[str], recipients: set[str]) -> tuple[str, str] | None:
        if email in senders:
            return "inbound", "received"
        if email in recipients:
            # A connected inbox sending to the lead is a manual send; a third
            # party sending with the lead in To/Cc is inbound mail for the lead.
            if senders & inbox_emails:
                return "outbound", "sent_external"
            return "inbound", "received"
        return None

    seen: set[tuple[int, str, str]] = set()

    def add(lead_id: int, msg_id: str, channel: str, event: dict) -> None:
        if msg_id and msg_id in sent_message_ids.get(lead_id, ()):
            return
        key = (lead_id, channel, msg_id or f"{event.get('thread_id')}|{event.get('at')}")
        if key in seen:
            return
        seen.add(key)
        events.setdefault(lead_id, []).append(event)

    for start in range(0, len(emails), _EXTERNAL_MAIL_CHUNK):
        chunk = emails[start : start + _EXTERNAL_MAIL_CHUNK]

        gm_rows = await db.execute(
            select(GmailMessage).where(
                or_(
                    *[
                        GmailMessage.headers_json.ilike(_like_contains(e), escape="\\")
                        for e in chunk
                    ]
                )
            )
        )
        for msg in gm_rows.scalars().all():
            headers = msg.headers_json or "[]"
            senders = _emails_in(_header_value(headers, "From"))
            recipients = _emails_in(_header_value(headers, "To")) | _emails_in(
                _header_value(headers, "Cc")
            )
            subject = _header_value(headers, "Subject") or ""
            msg_id = _normalise_message_id(_header_value(headers, "Message-Id"))
            for email in chunk:
                classified = classify(email, senders, recipients)
                if classified is None:
                    continue
                direction, kind = classified
                event = _gmail_event(msg, direction, kind, subject)
                for lead_id in email_to_leads[email]:
                    add(lead_id, msg_id, "gmail", event)

        o365_rows = await db.execute(
            select(Office365Message).where(
                or_(
                    func.lower(Office365Message.from_address).in_(chunk),
                    *[
                        Office365Message.to_addresses.ilike(_like_contains(e), escape="\\")
                        for e in chunk
                    ],
                )
            )
        )
        for msg in o365_rows.scalars().all():
            senders = _emails_in(msg.from_address or "")
            try:
                raw = json.loads(msg.to_addresses or "[]")
            except (TypeError, ValueError):
                raw = []
            recipients: set[str] = set()
            for item in raw if isinstance(raw, list) else []:
                if isinstance(item, dict):
                    item = item.get("address") or item.get("email") or ""
                recipients |= _emails_in(str(item))
            msg_id = _normalise_message_id(msg.internet_message_id) or _normalise_message_id(msg.message_id)
            for email in chunk:
                classified = classify(email, senders, recipients)
                if classified is None:
                    continue
                direction, kind = classified
                event = _o365_event(msg, direction, kind)
                for lead_id in email_to_leads[email]:
                    add(lead_id, msg_id, "office365", event)

    return events


async def _fetch_lead_interactions(db: AsyncSession, lead_id: int) -> list[dict]:
    """Merge outbound EmailLog rows with mailbox messages that mention the lead."""
    res = await db.execute(select(Lead).where(Lead.id == lead_id))
    lead = res.scalar_one_or_none()
    if not lead:
        return []

    events: list[dict] = []
    sent_ids: set[str] = set()

    log_rows = await db.execute(
        select(EmailLog, Campaign.name, Campaign.public_id)
        .join(Campaign, EmailLog.campaign_id == Campaign.id)
        .where(EmailLog.lead_id == lead_id)
        .order_by(EmailLog.sent_at.asc())
    )
    for el, cname, pub in log_rows.all():
        if el.message_id:
            sent_ids.add(_normalise_message_id(el.message_id))
        events.append(
            {
                "direction": "outbound",
                "kind": "sent",
                "channel": "quickly",
                "at": el.sent_at.isoformat(),
                "campaign_id": el.campaign_id,
                "campaign_name": cname,
                "campaign_public_id": pub,
                "subject": el.subject or "",
                "sequence_index": el.sequence_index,
                "inbox_id": el.inbox_id,
                "message_id": el.message_id,
                "thread_id": el.thread_id,
            }
        )

    lead_em = (lead.email or "").strip().lower()
    if lead_em:
        external = await _external_mail_events(
            db, {lead_em: [lead.id]}, {lead.id: sent_ids}
        )
        events.extend(external.get(lead.id, []))

    lr_rows = await db.execute(
        select(LeadReply, Campaign.name, Campaign.public_id)
        .join(Campaign, LeadReply.campaign_id == Campaign.id)
        .where(LeadReply.lead_id == lead_id)
        .order_by(LeadReply.replied_at.asc())
    )
    for lr, cname, pub in lr_rows.all():
        events.append(
            {
                "direction": "inbound",
                "kind": "reply_marker",
                "at": lr.replied_at.isoformat(),
                "campaign_id": lr.campaign_id,
                "campaign_name": cname,
                "campaign_public_id": pub,
            }
        )

    events.sort(key=lambda e: (e.get("at") or "", e.get("direction", "")))
    return events


async def _fetch_lead_interactions_batch(
    db: AsyncSession, lead_ids: list[int]
) -> dict[int, list[dict]]:
    """Batch equivalent of _fetch_lead_interactions; returns dict[lead_id, events]."""
    if not lead_ids:
        return {}

    res = await db.execute(select(Lead).where(Lead.id.in_(lead_ids)))
    leads = {l.id: l for l in res.scalars().all()}
    email_map = {lid: (lead.email or "").strip().lower() for lid, lead in leads.items()}

    events_map: dict[int, list[dict]] = {lid: [] for lid in lead_ids}
    sent_ids_map: dict[int, set[str]] = {}

    log_rows = await db.execute(
        select(EmailLog, Campaign.name, Campaign.public_id)
        .join(Campaign, EmailLog.campaign_id == Campaign.id)
        .where(EmailLog.lead_id.in_(lead_ids))
        .order_by(EmailLog.sent_at.asc())
    )
    for el, cname, pub in log_rows.all():
        if el.message_id:
            sent_ids_map.setdefault(el.lead_id, set()).add(_normalise_message_id(el.message_id))
        events_map[el.lead_id].append(
            {
                "direction": "outbound",
                "kind": "sent",
                "channel": "quickly",
                "at": el.sent_at.isoformat(),
                "campaign_id": el.campaign_id,
                "campaign_name": cname,
                "campaign_public_id": pub,
                "subject": el.subject or "",
                "sequence_index": el.sequence_index,
                "inbox_id": el.inbox_id,
                "message_id": el.message_id,
                "thread_id": el.thread_id,
            }
        )

    if len(lead_ids) <= _EXTERNAL_MAIL_BATCH_LIMIT:
        email_to_leads: dict[str, list[int]] = {}
        for lid, email in email_map.items():
            if email:
                email_to_leads.setdefault(email, []).append(lid)
        external = await _external_mail_events(db, email_to_leads, sent_ids_map)
        for lid, rows in external.items():
            events_map.setdefault(lid, []).extend(rows)

    lr_rows = await db.execute(
        select(LeadReply, Campaign.name, Campaign.public_id)
        .join(Campaign, LeadReply.campaign_id == Campaign.id)
        .where(LeadReply.lead_id.in_(lead_ids))
        .order_by(LeadReply.replied_at.asc())
    )
    for lr, cname, pub in lr_rows.all():
        events_map[lr.lead_id].append(
            {
                "direction": "inbound",
                "kind": "reply_marker",
                "at": lr.replied_at.isoformat(),
                "campaign_id": lr.campaign_id,
                "campaign_name": cname,
                "campaign_public_id": pub,
            }
        )

    for lid in lead_ids:
        events_map[lid].sort(key=lambda e: (e.get("at") or "", e.get("direction", "")))

    return events_map


def _enrolled_earliest_iso(lead: Lead) -> str:
    if not lead.campaign_leads:
        return ""
    dates = [cl.enrolled_at for cl in lead.campaign_leads if cl.enrolled_at]
    if not dates:
        return ""
    earliest = min(dates)
    if isinstance(earliest, datetime):
        return earliest.date().isoformat()
    return str(earliest)


async def _mutate_lead_recover(lead: Lead, norm: str, verify: bool) -> None:
    from app.email_verification import PENDING

    lead.email = norm
    lead.status = "active"
    lead.provider = None
    if verify:
        lead.email_verification_status = PENDING
    else:
        lead.email_verification_status = None


async def _after_lead_recovered(db: AsyncSession, lead_id: int) -> None:
    await _reset_all_enrollments_for_lead(db, lead_id)


async def _finalize_lead_recovery(
    db: AsyncSession,
    lead_ids: list[int],
    verify: bool,
    background_tasks: BackgroundTasks,
) -> None:
    if not lead_ids:
        return
    if verify:
        from app.routers.campaigns import _run_background_verification

        asyncio.create_task(_run_background_verification(lead_ids))
    else:
        await db.commit()
        from app.routers.schedule import enqueue_global_recalculate

        await enqueue_global_recalculate(background_tasks)


MAX_UNPAGED_LEADS = 1000


@router.get("", response_model=None)
async def list_leads(
    limit: int | None = None,
    fields: Literal["full", "lean"] = "full",
    status: str | None = Query(None),
    bad_only: bool = Query(
        False,
        description="If true, narrow to bounced/invalid-style leads; stacks with status and interest when those are set.",
    ),
    interest: str | None = Query(
        None,
        description="Filter by per-enrollment interest: interested, not_interested, out_of_office, auto_reply, or unset (cleared / null). Stacks with status and bad_only.",
    ),
    q: str | None = Query(None, description="Search email or name (substring)"),
    db: AsyncSession = Depends(get_db),
):
    """Leads matching the filters.

    Default (``fields=full``, no ``limit``): every lead as a 2.7 ``LeadResponse``
    with ``custom_data`` and interactions. ``fields=lean`` or an explicit
    ``limit``: bounded list rows without those fields.
    """
    intr = _optional_interest_for_stmt(interest)
    stmt = _build_leads_stmt(q=q, status=status, bad_only=bad_only, interest=intr)
    lean = fields == "lean" or limit is not None
    if lean:
        stmt = stmt.limit(MAX_UNPAGED_LEADS if limit is None else min(max(1, limit), MAX_UNPAGED_LEADS))
    result = await db.execute(stmt)
    leads = result.scalars().all()
    ids = [x.id for x in leads]
    opened, clicked, replied = await _engagement_pair_sets(db, ids)
    pairs: set[tuple[int, int]] = {(x.id, cl.campaign_id) for x in leads for cl in x.campaign_leads}
    inbox_by_pair = await from_inbox_email_by_lead_campaign(db, pairs)
    if lean:
        return [
            _lead_to_list_item(x, opened, clicked, replied, inbox_by_pair=inbox_by_pair)
            for x in leads
        ]
    interactions_map = await _fetch_lead_interactions_batch(db, ids) if ids else {}
    return [
        _lead_to_response(
            x,
            opened,
            clicked,
            replied,
            interactions=interactions_map.get(x.id, []),
            inbox_by_pair=inbox_by_pair,
        )
        for x in leads
    ]




def _selection_subquery(body: LeadSelectionRequest):
    """``SELECT lead.id`` for a bulk selection, without materialising it in Python."""
    if body.all_selected:
        f = body.filters
        stmt = select(Lead.id).where(
            *_lead_filter_conditions(
                q=f.q,
                status=f.status,
                bad_only=f.bad_only,
                interest=_optional_interest_for_stmt(f.interest),
            )
        )
        if body.excluded_ids:
            stmt = stmt.where(~Lead.id.in_(body.excluded_ids))
        return stmt



DELETE_BATCH = 1000


async def _iter_selected_lead_batches(db: AsyncSession, body: LeadSelectionRequest):
    """Yield the selection in keyset batches so deletes stay bounded.

    Deleting campaign leads can change a filter that reads them (for example
    ``status=active``).  Each batch deletes only its own rows, so the filter
    still matches unprocessed leads and never re-reads a partially mutated
    selection.
    """
    if not body.all_selected:
        ids = list(dict.fromkeys(body.lead_ids))
        for start in range(0, len(ids), DELETE_BATCH):
            yield ids[start : start + DELETE_BATCH]
        return

    f = body.filters
    conds = _lead_filter_conditions(
        q=f.q,
        status=f.status,
        bad_only=f.bad_only,
        interest=_optional_interest_for_stmt(f.interest),
    )
    cursor: int | None = None
    while True:
        stmt = select(Lead.id).where(*conds)
        if body.excluded_ids:
            stmt = stmt.where(~Lead.id.in_(body.excluded_ids))
        if cursor is not None:
            stmt = stmt.where(Lead.id < cursor)
        batch = (
            await db.execute(stmt.order_by(Lead.id.desc()).limit(DELETE_BATCH))
        ).scalars().all()
        if not batch:
            return
        cursor = batch[-1]
        yield [int(x) for x in batch]


@router.get("/page")
async def list_leads_page(
    status: str | None = Query(None),
    bad_only: bool = Query(False),
    interest: str | None = Query(None),
    q: str | None = Query(None),
    page: int = Query(1, ge=1),
    page_size: int = Query(100, ge=1, le=500),
    db: AsyncSession = Depends(get_db),
):
    intr = _optional_interest_for_stmt(interest)
    base_stmt = _build_leads_stmt(q=q, status=status, bad_only=bad_only, interest=intr)

    count_stmt = select(func.count()).select_from(
        base_stmt.order_by(None).subquery()
    )
    total = int((await db.execute(count_stmt)).scalar_one())

    offset = (page - 1) * page_size
    stmt = base_stmt.offset(offset).limit(page_size)
    result = await db.execute(stmt)
    leads = result.scalars().all()

    ids = [x.id for x in leads]
    opened, clicked, replied = await _engagement_pair_sets(db, ids)
    pairs: set[tuple[int, int]] = set()
    for x in leads:
        for cl in x.campaign_leads:
            pairs.add((x.id, cl.campaign_id))
    inbox_by_pair = await from_inbox_email_by_lead_campaign(db, pairs)

    items = [
        _lead_to_list_item(x, opened, clicked, replied, inbox_by_pair=inbox_by_pair)
        for x in leads
    ]

    return {
        "items": items,
        "total": total,
        "page": page,
        "page_size": page_size,
        "has_more": offset + len(items) < total,
    }


EXPORT_BATCH = 500


def _csv_chunk(buf: io.StringIO) -> str:
    value = buf.getvalue()
    buf.seek(0)
    buf.truncate(0)
    return value


async def _collect_custom_keys(db: AsyncSession, conds: list) -> list[str]:
    """Union of custom_data keys over the export selection, batched by lead id."""
    keys: set[str] = set()
    cursor = None
    while True:
        stmt = select(Lead.id, Lead.custom_data).where(*conds)
        if cursor is not None:
            stmt = stmt.where(Lead.id < cursor)
        batch = (await db.execute(stmt.order_by(Lead.id.desc()).limit(EXPORT_BATCH))).all()
        if not batch:
            break
        cursor = batch[-1].id
        for _lid, cd in batch:
            if isinstance(cd, dict):
                keys.update(cd.keys())
    return sorted(keys)


@router.get("/export")
async def export_leads_csv(
    status: str | None = Query(None),
    bad_only: bool = Query(False),
    interest: str | None = Query(
        None,
        description="Same as GET /api/leads: per-enrollment interest filter; stacks with other query params.",
    ),
    q: str | None = Query(None),
    db: AsyncSession = Depends(get_db),
):
    """Stream a CSV of the current selection; memory stays at one batch."""
    intr = _optional_interest_for_stmt(interest)
    conds = _lead_filter_conditions(q=q, status=status, bad_only=bad_only, interest=intr)
    sorted_custom = await _collect_custom_keys(db, conds)
    header = [
        "id",
        "email",
        "name",
        "email_verification_status",
        "campaigns",
        "enrollments_json",
        "enrolled_earliest",
        *sorted_custom,
    ]

    async def rows():
        buf = io.StringIO()
        writer = csv.writer(buf)
        writer.writerow(header)
        yield _csv_chunk(buf)

        cursor = None
        while True:
            stmt = _lead_query_with_campaigns().where(*conds)
            if cursor is not None:
                stmt = stmt.where(Lead.id < cursor)
            batch = (
                await db.execute(stmt.order_by(Lead.id.desc()).limit(EXPORT_BATCH))
            ).scalars().all()
            if not batch:
                break
            cursor = batch[-1].id
            opened, clicked, replied = await _engagement_pair_sets(
                db, [lead.id for lead in batch]
            )

            for lead in batch:
                camps = "; ".join(cl.campaign.name for cl in lead.campaign_leads if cl.campaign)
                enc_payload = []
                for cl in lead.campaign_leads:
                    c = cl.campaign
                    pair = (lead.id, cl.campaign_id)
                    enc_payload.append(
                        {
                            "campaign_id": cl.campaign_id,
                            "campaign_public_id": c.public_id if c else "",
                            "campaign_name": c.name if c else "",
                            "status": getattr(cl, "enrollment_status", None) or "active",
                            "interest": cl.interest_status,
                            "opened": pair in opened,
                            "clicked": pair in clicked,
                            "replied": pair in replied,
                            "sending_paused": cl.sending_paused,
                        }
                    )
                row = [
                    lead.id,
                    lead.email or "",
                    lead.name or "",
                    lead.email_verification_status or "",
                    camps,
                    json.dumps(enc_payload, ensure_ascii=False),
                    _enrolled_earliest_iso(lead),
                ]
                cd = lead.custom_data if isinstance(lead.custom_data, dict) else {}
                for k in sorted_custom:
                    val = cd.get(k, "")
                    if val is None:
                        row.append("")
                    elif isinstance(val, (dict, list)):
                        row.append(json.dumps(val, ensure_ascii=False))
                    else:
                        row.append(str(val))
                writer.writerow(row)

            yield _csv_chunk(buf)

    suffix = "bounced_invalid" if bad_only else "export"
    return StreamingResponse(
        rows(),
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="leads_{suffix}.csv"'},
    )


@router.post("/bulk-delete-selection")
async def bulk_delete_leads_selection(
    body: LeadSelectionRequest,
    background_tasks: BackgroundTasks,
    db: AsyncSession = Depends(get_db),
):
    deleted = 0
    async for batch in _iter_selected_lead_batches(db, body):
        deleted += await _delete_lead_batch(db, batch)

    if deleted:
        await db.commit()
        log.info("bulk_delete_leads_selection: deleted %d lead(s); global recalc queued", deleted)
        from app.routers.schedule import enqueue_global_recalculate

        await enqueue_global_recalculate(background_tasks)

    return {"ok": True, "deleted": deleted}


async def _delete_lead_batch(db: AsyncSession, ids: list[int]) -> int:
    selected = select(Lead.id).where(Lead.id.in_(ids))
    await db.execute(delete(Notification).where(Notification.lead_id.in_(selected)))
    await db.execute(delete(LeadUnsubscribeToken).where(LeadUnsubscribeToken.lead_id.in_(selected)))
    await db.execute(delete(EmailLog).where(EmailLog.lead_id.in_(selected)))
    await db.execute(delete(LeadReply).where(LeadReply.lead_id.in_(selected)))
    await db.execute(
        delete(QueueSlot).where(
            QueueSlot.campaign_lead_id.in_(
                select(CampaignLead.id).where(CampaignLead.lead_id.in_(selected))
            )
        )
    )
    await db.execute(delete(CampaignLead).where(CampaignLead.lead_id.in_(selected)))
    result = await db.execute(delete(Lead).where(Lead.id.in_(ids)))
    return result.rowcount or 0


@router.post("/bulk-delete")
async def bulk_delete_leads(
    body: LeadBulkDeleteRequest,
    background_tasks: BackgroundTasks,
    db: AsyncSession = Depends(get_db),
):
    if not body.lead_ids:
        return {"ok": True, "deleted": 0}
    ids = list(dict.fromkeys(body.lead_ids))
    deleted = 0
    for start in range(0, len(ids), DELETE_BATCH):
        deleted += await _delete_lead_batch(db, ids[start : start + DELETE_BATCH])

    if deleted:
        await db.commit()
        log.info("bulk_delete_leads: deleted %d lead(s); global recalc queued", deleted)
        from app.routers.schedule import enqueue_global_recalculate

        await enqueue_global_recalculate(background_tasks)
    return {"ok": True, "deleted": deleted}


@router.post("/bulk-status")
async def bulk_update_lead_status(
    body: LeadBulkStatusRequest,
    background_tasks: BackgroundTasks,
    db: AsyncSession = Depends(get_db),
):
    target = normalize_enrollment_status(body.enrollment_status)
    updated = 0
    if body.all_selected:
        selected = _selection_subquery(
            LeadSelectionRequest(
                all_selected=True,
                excluded_ids=body.excluded_ids,
                filters=body.filters,
            )
        )
        result = await db.execute(
            update(CampaignLead)
            .where(
                CampaignLead.lead_id.in_(selected),
                CampaignLead.enrollment_status != target,
            )
            .values(enrollment_status=target)
        )
        updated = result.rowcount or 0
    else:
        ids = list(dict.fromkeys(body.lead_ids))
        for start in range(0, len(ids), DELETE_BATCH):
            chunk = ids[start : start + DELETE_BATCH]
            result = await db.execute(
                update(CampaignLead)
                .where(
                    CampaignLead.lead_id.in_(chunk),
                    CampaignLead.enrollment_status != target,
                )
                .values(enrollment_status=target)
            )
            updated += result.rowcount or 0
    if updated:
        await db.commit()
        from app.routers.schedule import enqueue_global_recalculate

        await enqueue_global_recalculate(background_tasks)
    return {"ok": True, "updated": updated}


@router.post("/bulk-recover")
async def bulk_recover_leads(
    body: LeadBulkRecoverRequest,
    background_tasks: BackgroundTasks,
    db: AsyncSession = Depends(get_db),
):
    """Recover many leads: one verification batch or one queue recalculation."""
    if not body.items:
        return {"recovered": 0, "errors": [], "recovered_ids": []}

    from app.app_settings import EMAIL_VERIFICATION_ENABLED, get_setting

    enabled = (await get_setting(db, EMAIL_VERIFICATION_ENABLED) or "false").lower() in (
        "true",
        "1",
        "yes",
    )
    verify = body.verify_email and enabled

    errors: list[dict] = []
    recovered_ids: list[int] = []

    for item in body.items:
        lead_id = item.lead_id
        res = await db.execute(
            _lead_query_with_campaigns().where(Lead.id == lead_id),
        )
        lead = res.scalar_one_or_none()
        if not lead:
            errors.append({"lead_id": lead_id, "detail": "not_found"})
            continue
        norm = item.email.strip().lower()
        if not norm:
            errors.append({"lead_id": lead_id, "detail": "empty_email"})
            continue
        dup = await db.execute(
            select(Lead.id).where(Lead.email == norm, Lead.id != lead_id),
        )
        if dup.scalar_one_or_none():
            errors.append({"lead_id": lead_id, "detail": "duplicate_email"})
            continue
        await _mutate_lead_recover(lead, norm, verify)
        await _after_lead_recovered(db, lead_id)
        recovered_ids.append(lead_id)

    await db.flush()
    await _finalize_lead_recovery(db, recovered_ids, verify, background_tasks)
    return {"recovered": len(recovered_ids), "errors": errors, "recovered_ids": recovered_ids}


@router.post("/recover-import")
async def import_recover_csv(
    background_tasks: BackgroundTasks,
    file: UploadFile = File(...),
    verify_emails: bool = Query(True),
    db: AsyncSession = Depends(get_db),
):
    """CSV with id + email columns (and optional extra columns). Uses same recovery rules as bulk-recover."""
    raw = await file.read()
    text = raw.decode("utf-8-sig")
    reader = csv.reader(io.StringIO(text))
    rows = list(reader)
    if not rows:
        raise HTTPException(400, "Empty CSV")

    header = [h.strip().lower() for h in rows[0]]
    id_idx = None
    email_idx = None
    if "id" in header or "lead_id" in header:
        try:
            id_idx = header.index("id") if "id" in header else header.index("lead_id")
        except ValueError:
            id_idx = None
        try:
            email_idx = header.index("email")
        except ValueError:
            email_idx = None
        data_rows = rows[1:]
    else:
        id_idx, email_idx = 0, 1
        data_rows = rows

    if id_idx is None or email_idx is None:
        raise HTTPException(400, "CSV must include id and email columns (header row or first two columns)")

    items: list[LeadBulkRecoverItem] = []
    for parts in data_rows:
        if len(parts) <= max(id_idx, email_idx):
            continue
        try:
            lid = int(str(parts[id_idx]).strip())
        except ValueError:
            continue
        em = str(parts[email_idx]).strip().strip('"')
        if lid and em:
            items.append(LeadBulkRecoverItem(lead_id=lid, email=em))

    if not items:
        raise HTTPException(400, "No valid id,email rows found")

    bulk_body = LeadBulkRecoverRequest(items=items, verify_email=verify_emails)
    return await bulk_recover_leads(bulk_body, background_tasks, db)


@router.post("", response_model=LeadResponse)
async def create_lead(data: LeadCreate, db: AsyncSession = Depends(get_db)):
    raise HTTPException(
        405,
        "Creating leads without a campaign is not allowed; use POST /api/campaigns/{campaign_id}/leads",
    )


@router.post("/mark-replied")
async def mark_lead_replied(
    body: MarkReplied,
    db: AsyncSession = Depends(get_db),
):
    lead_id = body.lead_id
    campaign_id = body.campaign_id
    existing = await db.execute(
        select(LeadReply).where(
            LeadReply.lead_id == lead_id,
            LeadReply.campaign_id == campaign_id,
        )
    )
    if existing.scalar_one_or_none():
        return {"ok": True}
    db.add(LeadReply(lead_id=lead_id, campaign_id=campaign_id))
    return {"ok": True}


@router.get("/{lead_id}", response_model=LeadResponse)
async def get_lead(lead_id: int, db: AsyncSession = Depends(get_db)):
    result = await db.execute(
        _lead_query_with_campaigns().where(Lead.id == lead_id),
    )
    lead = result.scalar_one_or_none()
    if not lead:
        raise HTTPException(404, "Lead not found")
    opened, clicked, replied = await _engagement_pair_sets(db, [lead_id])
    interactions = await _fetch_lead_interactions(db, lead_id)
    pairs = {(lead.id, cl.campaign_id) for cl in lead.campaign_leads}
    inbox_by_pair = await from_inbox_email_by_lead_campaign(db, pairs)
    return _lead_to_response(
        lead,
        opened,
        clicked,
        replied,
        interactions=interactions,
        inbox_by_pair=inbox_by_pair,
    )


@router.patch("/{lead_id}", response_model=LeadResponse)
async def update_lead(
    lead_id: int,
    data: LeadUpdate,
    background_tasks: BackgroundTasks,
    db: AsyncSession = Depends(get_db),
):
    result = await db.execute(select(Lead).where(Lead.id == lead_id))
    lead = result.scalar_one_or_none()
    if not lead:
        raise HTTPException(404, "Lead not found")
    if data.name is not None:
        lead.name = data.name
    if data.custom_data is not None:
        lead.custom_data = data.custom_data
    enrollment_changed = False
    if data.enrollment_status is not None:
        target = normalize_enrollment_status(data.enrollment_status)
        cl_res = await db.execute(select(CampaignLead).where(CampaignLead.lead_id == lead_id))
        for cl in cl_res.scalars().all():
            if cl.enrollment_status != target:
                cl.enrollment_status = target
                enrollment_changed = True
    await db.flush()

    if enrollment_changed:
        log.info(
            "Lead %s enrollment_status bulk-updated; triggering global recalculation",
            lead_id,
        )
        await db.commit()
        from app.routers.schedule import enqueue_global_recalculate

        await enqueue_global_recalculate(background_tasks)

    result2 = await db.execute(
        _lead_query_with_campaigns().where(Lead.id == lead_id),
    )
    lead_loaded = result2.scalar_one()
    opened, clicked, replied = await _engagement_pair_sets(db, [lead_id])
    # End read transaction so a queued global recalc (separate session on
    # SQLite StaticPool) is not blocked waiting for this connection.
    await db.commit()
    interactions = await _fetch_lead_interactions(db, lead_id)
    pairs = {(lead_loaded.id, cl.campaign_id) for cl in lead_loaded.campaign_leads}
    inbox_by_pair = await from_inbox_email_by_lead_campaign(db, pairs)
    return _lead_to_response(
        lead_loaded,
        opened,
        clicked,
        replied,
        interactions=interactions,
        inbox_by_pair=inbox_by_pair,
    )


@router.post("/{lead_id}/recover", response_model=LeadResponse)
async def recover_lead(
    lead_id: int,
    body: LeadRecoverRequest,
    background_tasks: BackgroundTasks,
    db: AsyncSession = Depends(get_db),
):
    result = await db.execute(
        _lead_query_with_campaigns().where(Lead.id == lead_id),
    )
    lead = result.scalar_one_or_none()
    if not lead:
        raise HTTPException(404, "Lead not found")

    norm = body.email.strip().lower()
    if not norm:
        raise HTTPException(400, "Email is required")

    dup = await db.execute(
        select(Lead.id).where(Lead.email == norm, Lead.id != lead_id),
    )
    if dup.scalar_one_or_none():
        raise HTTPException(409, "Another lead already uses this email address")

    from app.app_settings import EMAIL_VERIFICATION_ENABLED, get_setting

    enabled = (await get_setting(db, EMAIL_VERIFICATION_ENABLED) or "false").lower() in (
        "true",
        "1",
        "yes",
    )
    verify = body.verify_email and enabled

    await _mutate_lead_recover(lead, norm, verify)
    await _after_lead_recovered(db, lead_id)
    await db.flush()
    await _finalize_lead_recovery(db, [lead_id], verify, background_tasks)

    result3 = await db.execute(
        _lead_query_with_campaigns().where(Lead.id == lead_id),
    )
    lead_out = result3.scalar_one()
    opened, clicked, replied = await _engagement_pair_sets(db, [lead_id])
    interactions = await _fetch_lead_interactions(db, lead_id)
    await db.commit()
    pairs = {(lead_out.id, cl.campaign_id) for cl in lead_out.campaign_leads}
    inbox_by_pair = await from_inbox_email_by_lead_campaign(db, pairs)
    return _lead_to_response(
        lead_out, opened, clicked, replied,
        interactions=interactions,
        inbox_by_pair=inbox_by_pair,
    )


@router.delete("/{lead_id}")
async def delete_lead(
    lead_id: int,
    background_tasks: BackgroundTasks,
    db: AsyncSession = Depends(get_db),
):
    result = await db.execute(select(Lead).where(Lead.id == lead_id))
    lead = result.scalar_one_or_none()
    if not lead:
        raise HTTPException(404, "Lead not found")
    cl_res = await db.execute(
        select(CampaignLead.campaign_id).where(CampaignLead.lead_id == lead_id),
    )
    campaign_ids = [r[0] for r in cl_res.all()]
    await db.execute(delete(EmailLog).where(EmailLog.lead_id == lead_id))
    await db.execute(delete(LeadReply).where(LeadReply.lead_id == lead_id))
    await db.delete(lead)

    if campaign_ids:
        log.info(
            "Lead %s deleted (campaigns=%s); triggering global recalculation",
            lead_id,
            campaign_ids,
        )
        await db.commit()
        from app.routers.schedule import enqueue_global_recalculate

        await enqueue_global_recalculate(background_tasks)
    return {"ok": True}


@router.get("/{lead_id}/history")
async def get_lead_history(lead_id: int, db: AsyncSession = Depends(get_db)):
    result = await db.execute(
        select(EmailLog, Campaign.name)
        .join(Campaign, EmailLog.campaign_id == Campaign.id)
        .where(EmailLog.lead_id == lead_id)
        .order_by(EmailLog.sent_at.desc()),
    )
    rows = result.all()
    return [
        {
            "campaign_id": log.campaign_id,
            "campaign_name": name,
            "sequence_index": log.sequence_index,
            "sent_at": log.sent_at.isoformat(),
            "subject": log.subject,
        }
        for log, name in rows
    ]


@router.get("/{lead_id}/replies")
async def get_lead_replies(lead_id: int, db: AsyncSession = Depends(get_db)):
    exists = await db.execute(select(Lead.id).where(Lead.id == lead_id))
    if not exists.scalar_one_or_none():
        raise HTTPException(404, "Lead not found")
    result = await db.execute(
        select(LeadReply, Campaign.name)
        .join(Campaign, LeadReply.campaign_id == Campaign.id)
        .where(LeadReply.lead_id == lead_id)
        .order_by(LeadReply.replied_at.desc()),
    )
    return [
        {
            "campaign_id": lr.campaign_id,
            "campaign_name": name,
            "replied_at": lr.replied_at.isoformat(),
        }
        for lr, name in result.all()
    ]
