"""CSV lead import: parsing, preview, and batched campaign enrollment.

The same processor backs the synchronous upload endpoint and the durable
``csv_import`` job. A durable run checkpoints after every batch, so a process
restart resumes from the last committed batch instead of re-reading the whole
file; re-processing a row is safe because enrollment is checked per campaign.
"""
from __future__ import annotations

import asyncio
import csv
import io
import os
import logging
from collections import defaultdict
from pathlib import Path
from typing import Any, Awaitable, Callable, Iterator

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.campaign_lead_status import normalize_enrollment_status, normalize_interest
from app.models import Campaign, CampaignLead, Lead, LeadReply, Sequence
from app.queue_ops import reserve_new_leads
from app.schemas import CampaignLeadAdd

log = logging.getLogger("quickly.csv_import")

# Committing every batch keeps memory flat and bounds the work a restart must
# replay; a deployment can tune it without a code change.
def _int_env(name: str, default: int, *, minimum: int = 0) -> int:
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default
    try:
        return max(minimum, int(raw.strip()))
    except ValueError:
        log.warning("invalid %s=%r; using default %s", name, raw, default)
        return default


IMPORT_BATCH = _int_env("QUICKLY_IMPORT_BATCH", 500, minimum=1)
IMPORT_MAX_BYTES = 25 * 1024 * 1024
# ``Lead.email`` is String(255); a longer value aborts a Postgres batch.
EMAIL_MAX_LEN = 255
# Postgres text rejects NUL bytes; one such cell would abort the whole batch.
NUL = "\x00"

_RESERVED_LOWER = frozenset(
    {"email", "name", "status", "interest", "email_verification_status"}
)

Checkpoint = Callable[[int, dict[str, Any]], Awaitable[None]]


class CsvImportError(ValueError):
    """CSV is empty or lacks the required email column."""


def apply_campaign_lead_add_options(
    cl: CampaignLead, lead: Lead, entry: CampaignLeadAdd
) -> None:
    if entry.status:
        cl.enrollment_status = normalize_enrollment_status(entry.status)
    if entry.interest is not None:
        cl.interest_status = normalize_interest(entry.interest)
    if entry.email_verification_status is not None:
        raw = (entry.email_verification_status or "").strip().lower()
        if raw in ("", "null", "none"):
            lead.email_verification_status = None
        elif raw in ("valid", "invalid", "pending"):
            lead.email_verification_status = raw


class CsvLeadReader:
    """Dialect-sniffing CSV reader yielding normalized lead rows."""

    def __init__(self, text_stream: io.TextIOBase) -> None:
        sample = text_stream.read(4096)
        text_stream.seek(0)
        try:
            dialect = csv.Sniffer().sniff(sample)
        except csv.Error:
            dialect = csv.excel
        self.reader = csv.DictReader(text_stream, dialect=dialect)
        if not self.reader.fieldnames:
            raise CsvImportError("CSV file appears to be empty or has no headers")
        self.raw_headers = [(f or "").strip() for f in self.reader.fieldnames]
        if not any(h.lower() == "email" for h in self.raw_headers if h):
            raise CsvImportError("CSV must have an 'email' column")

    def _row_payload(self, row: dict) -> tuple[str, str, dict, dict]:
        by_header: dict[str, str] = {}
        for fk in self.reader.fieldnames or []:
            h = (fk or "").strip()
            if not h:
                continue
            raw_val = row.get(fk)
            by_header[h] = raw_val.strip() if raw_val else ""
        email = next(
            (by_header[h] for h in self.raw_headers if h.lower() == "email"), ""
        ).strip().lower()
        # The lead table stores names in a 255-char column; a longer cell would
        # fail the whole batch on Postgres.
        name = next(
            (by_header[h] for h in self.raw_headers if h.lower() == "name"), ""
        )[:255]
        custom_data = {
            h: by_header[h]
            for h in self.raw_headers
            if h and h.lower() not in _RESERVED_LOWER and by_header.get(h)
        }
        return email, name, custom_data, by_header

    def rows(self) -> Iterator[tuple[int, str, str, dict, dict]]:
        """Yield ``(row_num, email, name, custom_data, cells)``; header is row 1.

        A parse error (for example a field past the interpreter's limit) stops
        the import with a message instead of escaping as a 500.
        """
        row_num = 1
        try:
            for row_num, row in enumerate(self.reader, start=2):
                email, name, custom_data, cells = self._row_payload(row)
                yield row_num, email, name, custom_data, cells
        except csv.Error as exc:
            raise CsvImportError(f"CSV could not be read at row {row_num}: {exc}") from exc


def _csv_cell(cells: dict, field_lower: str):
    for h, v in cells.items():
        if h.lower() == field_lower:
            return v if v else None
    return None


async def preview_csv_import(reader: CsvLeadReader) -> dict[str, Any]:
    """Validate rows and count providers without writing anything."""
    from app.email_provider import detect_provider_for_email

    total_valid = 0
    invalid_format: list[str] = []
    invalid_format_count = 0
    dup_count = 0
    seen: set[str] = set()
    domain_cache: dict[str, str] = {}
    provider_counts: dict[str, int] = defaultdict(int)

    for _row_num, email, _name, _custom, _cells in reader.rows():
        if (
            not email
            or "@" not in email
            or len(email) > EMAIL_MAX_LEN
            or NUL in email
        ):
            invalid_format_count += 1
            if len(invalid_format) < 100:
                invalid_format.append(email or "(empty)")
            continue
        if email in seen:
            dup_count += 1
            continue
        seen.add(email)
        total_valid += 1
        domain = email.split("@")[-1].lower()
        if domain not in domain_cache:
            provider = await detect_provider_for_email(email)
            domain_cache[domain] = provider or "Unknown"
        provider_counts[domain_cache[domain]] += 1

    return {
        "preview": True,
        "total_valid": total_valid,
        "providers": dict(sorted(provider_counts.items(), key=lambda x: -x[1])),
        "total_flagged": invalid_format_count + dup_count,
        "flagged": {
            "invalid_format": invalid_format,
            "invalid_format_count": invalid_format_count,
            "duplicates_in_batch": dup_count,
        },
    }


async def process_csv_import(
    db: AsyncSession,
    *,
    campaign: Campaign,
    reader: CsvLeadReader,
    skip_duplicates: bool,
    verify_emails: bool,
    start_row: int = 0,
    checkpoint: Checkpoint | None = None,
) -> dict[str, Any]:
    """Enroll rows from *reader* into *campaign*.

    *start_row* is the number of data rows already committed by a prior run.
    *checkpoint(rows_done, stats)* runs after each batch's flush and is where a
    durable caller commits the batch and records its progress. It must commit
    the same session, so the progress row and the batch are durable together.
    """
    campaign_id = campaign.id
    campaign_mode = getattr(campaign, "custom_sequence_mode", "wait_for_all")
    match_provider = getattr(campaign, "match_provider", False)
    has_personalized = (
        (
            await db.execute(
                select(func.count(Sequence.id))
                .where(
                    Sequence.campaign_id == campaign_id,
                    Sequence.sequence_type == "personalized",
                )
                .limit(1)
            )
        ).scalar()
        or 0
    ) > 0

    added = 0
    already_enrolled = 0
    errors = 0
    duplicates_in_batch = 0
    duplicate_leads: list[str] = []
    seen_emails: set[str] = set()
    needs_bg: list[tuple[int, str]] = []
    verification_lead_ids: list[int] = []
    pending: list[tuple[int, str, str, dict, dict]] = []
    rows_done = start_row

    async def _flush_pending() -> None:
        nonlocal added, already_enrolled
        if not pending:
            return

        emails = [p[1] for p in pending]
        existing = (
            await db.execute(select(Lead).where(Lead.email.in_(emails)))
        ).scalars().all()
        by_email = {lead.email: lead for lead in existing}
        existing_ids = [lead.id for lead in existing]

        enrolled: set[int] = set()
        if existing_ids:
            if skip_duplicates:
                enrolled = set(
                    (
                        await db.execute(
                            select(CampaignLead.lead_id).where(
                                CampaignLead.lead_id.in_(existing_ids)
                            )
                        )
                    ).scalars().all()
                )
            else:
                enrolled = set(
                    (
                        await db.execute(
                            select(CampaignLead.lead_id).where(
                                CampaignLead.campaign_id == campaign_id,
                                CampaignLead.lead_id.in_(existing_ids),
                            )
                        )
                    ).scalars().all()
                )

        created = []
        for _row_num, email, name, custom_data, _cells in pending:
            lead = by_email.get(email)
            if lead is None:
                lead = Lead(email=email, name=name, custom_data=custom_data)
                db.add(lead)
                by_email[email] = lead
                created.append(lead)
            else:
                if name and not lead.name:
                    lead.name = name
                if custom_data:
                    merged = {**(lead.custom_data or {}), **custom_data}
                    if merged != lead.custom_data:
                        lead.custom_data = merged
        if created:
            await db.flush()

        new_rows = []
        for row_num, email, name, custom_data, cells in pending:
            lead = by_email[email]
            if lead.id in enrolled:
                already_enrolled += 1
                if skip_duplicates and len(duplicate_leads) < 100:
                    duplicate_leads.append(email)
                continue
            cl = CampaignLead(campaign_id=campaign_id, lead_id=lead.id)
            db.add(cl)
            new_rows.append((cl, lead, name, custom_data, cells, email))
        if new_rows:
            await db.flush()

        for cl, lead, name, custom_data, cells, email in new_rows:
            opts = CampaignLeadAdd(
                email=email,
                name=name,
                custom_data=custom_data,
                status=_csv_cell(cells, "status"),
                interest=_csv_cell(cells, "interest"),
                email_verification_status=_csv_cell(cells, "email_verification_status"),
            )
            apply_campaign_lead_add_options(cl, lead, opts)
            if (
                has_personalized
                and (cl.enrollment_status or "active") == "active"
                and campaign_mode != "asap"
            ):
                cl.enrollment_status = "needs_custom_email"
        await db.flush()

        if match_provider:
            missing = [
                (lead, email)
                for _cl, lead, _n, _c, _cells, email in new_rows
                if not lead.provider
            ]
            if missing:
                from app.email_provider import detect_provider_for_email

                sem = asyncio.Semaphore(10)

                async def _detect(lead, email):
                    async with sem:
                        try:
                            return lead, await detect_provider_for_email(email)
                        except Exception:
                            return lead, None

                for lead, provider in await asyncio.gather(
                    *[_detect(l, e) for l, e in missing]
                ):
                    if provider and lead.provider != provider:
                        lead.provider = provider
                await db.flush()
        else:
            needs_bg.extend(
                (lead.id, email)
                for _cl, lead, _n, _c, _cells, email in new_rows
                if not lead.provider
            )

        if verify_emails:
            from app.email_verification import PENDING as _VER_PENDING_CSV

            for _cl, lead, _n, _c, _cells, _email in new_rows:
                lead.email_verification_status = _VER_PENDING_CSV
                verification_lead_ids.append(lead.id)
            await db.flush()
        else:
            replied: set[int] = set()
            if getattr(campaign, "stop_on_reply", False) and new_rows:
                lead_ids = [lead.id for _cl, lead, _n, _c, _cells, _e in new_rows]
                replied = set(
                    (
                        await db.execute(
                            select(LeadReply.lead_id).where(
                                LeadReply.campaign_id == campaign_id,
                                LeadReply.lead_id.in_(lead_ids),
                            )
                        )
                    ).scalars().all()
                )
            to_schedule = [
                cl.id
                for cl, lead, _n, _c, _cells, _e in new_rows
                if lead.id not in replied
            ]
            if to_schedule:
                await reserve_new_leads(db, to_schedule, campaign_id)

        added += len(new_rows)
        pending.clear()

    for row_num, email, name, custom_data, cells in reader.rows():
        data_index = row_num - 1
        if data_index <= start_row:
            continue
        rows_done = data_index
        if (
            not email
            or len(email) > EMAIL_MAX_LEN
            or NUL in email
            or NUL in name
            or any(NUL in key or NUL in value for key, value in custom_data.items())
        ):
            errors += 1
        elif email in seen_emails:
            duplicates_in_batch += 1
        else:
            seen_emails.add(email)
            pending.append((row_num, email, name, custom_data, cells))
            if len(pending) >= IMPORT_BATCH:
                await _flush_pending()
                if checkpoint is not None:
                    await checkpoint(
                        rows_done,
                        {
                            "added": added,
                            "already_enrolled": already_enrolled,
                            "duplicates_in_batch": duplicates_in_batch,
                            "errors": errors,
                            "duplicate_leads": list(duplicate_leads),
                        },
                    )
    await _flush_pending()
    if checkpoint is not None and pending == [] and rows_done > start_row:
        await checkpoint(
            rows_done,
            {
                "added": added,
                "already_enrolled": already_enrolled,
                "duplicates_in_batch": duplicates_in_batch,
                "errors": errors,
                "duplicate_leads": list(duplicate_leads),
            },
        )

    # A resumed run skips the committed prefix, whose leads were set PENDING by
    # the crashed run but whose verification task was never launched.  Queue the
    # campaign's still-pending leads so they cannot stay pending forever.
    if verify_emails and start_row > 0:
        resume_ids = await pending_verification_lead_ids(db, campaign_id)
        verification_lead_ids = list(
            dict.fromkeys([*verification_lead_ids, *resume_ids])
        )

    return {
        "added": added,
        "already_enrolled": already_enrolled,
        "duplicate_leads": duplicate_leads,
        "duplicates_in_batch": duplicates_in_batch,
        "errors": errors,
        "total_rows": added + already_enrolled + duplicates_in_batch + errors,
        "verification_lead_ids": verification_lead_ids,
        "needs_bg": needs_bg,
        "rows_done": rows_done,
    }


# ---------------------------------------------------------------------------
# Durable import staging: the uploaded CSV lives on disk while a background
# job owns it, so a restart resumes from the last committed batch.
# ---------------------------------------------------------------------------

async def pending_verification_lead_ids(db: AsyncSession, campaign_id: int) -> list[int]:
    """Leads enrolled in *campaign_id* still waiting for verification.

    A durable import sets rows PENDING per batch but launches verification only
    after the whole file; a crash can leave a committed prefix unqueued.
    """
    from app.email_verification import PENDING

    return list(
        (
            await db.execute(
                select(Lead.id)
                .join(CampaignLead, CampaignLead.lead_id == Lead.id)
                .where(
                    CampaignLead.campaign_id == campaign_id,
                    Lead.email_verification_status == PENDING,
                )
            )
        ).scalars().all()
    )


def import_staging_dir() -> Path:
    root = Path(os.getenv("QUICKLY_IMPORT_STAGING_DIR", "data/csv_imports"))
    root.mkdir(parents=True, exist_ok=True)
    return root


def stage_csv_bytes(data: bytes) -> Path:
    import secrets

    path = import_staging_dir() / f"import-{secrets.token_hex(16)}.csv"
    path.write_bytes(data)
    return path


def purge_stale_staged_imports(max_age_seconds: int = 48 * 3600) -> int:
    """Remove abandoned staged uploads; terminal jobs delete theirs directly."""
    import time

    removed = 0
    cutoff = time.time() - max_age_seconds
    for path in import_staging_dir().glob("import-*.csv"):
        try:
            if path.stat().st_mtime < cutoff:
                path.unlink()
                removed += 1
        except OSError:
            continue
    return removed


def delete_staged_import(path: str | Path | None) -> None:
    if not path:
        return
    try:
        Path(path).unlink(missing_ok=True)
    except OSError:
        log.warning("could not remove staged import %s", path, exc_info=True)
