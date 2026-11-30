# Large-setup scaling plan

**Status:** Phases 0–9 implemented. Remaining gaps are listed under [Still open](#still-open): async-import browser progress, 100K+ `EXPLAIN` review, provider-message retention/SSE coalescing, normalized-email uniqueness and persisted export artifacts. Round 2 (queue fail-safe, rolling horizon, latch) is implemented and verified; see [Round-2 queue fail-safe](#round-2-queue-fail-safe--implemented-and-verified) and [QUEUE_FAILSAFE.md](QUEUE_FAILSAFE.md). All work is uncommitted; the recorded gates are green apart from the five documented baseline failures.
**Goal:** make Quickly reliable for hundreds of thousands of leads, emails and campaigns without changing scheduling decisions or requiring Kafka/Kubernetes.
**Verification companion:** [SCALE_VERIFICATION.md](SCALE_VERIFICATION.md).

## 1. Invariants

These rules gate every change:

1. **Bounded request/tick cost.** Memory, query count, rows loaded and response size must depend on page/batch size, not total leads, campaigns, emails or events.
2. **Whole-dataset jobs are resumable.** Imports, exports, recalculation, sync, backups and retention use durable progress, bounded batches and checkpoints. They may touch all data, but not load it all at once.
3. **No duplicate sends or enrollments.** Claiming, retries, overlapping workers and restarts must be safe. Uniqueness and idempotency belong in the database.
4. **Scheduling semantics stay intact.** Do not rewrite the placement decision logic. Change orchestration, caching, predicates, indexes, batching and persistence around it. Preserve the issue #24 rule: if a lead cannot place a step within 365 business days, skip that lead's remaining steps. Queue edits are isolated and must satisfy [QUEUE_RULES.md](QUEUE_RULES.md).
5. **Postgres primitives first.** Use durable tables, partial unique indexes, `FOR UPDATE SKIP LOCKED`, advisory locks and `NOTIFY` only where useful. Do not introduce a new queue infrastructure by default.
6. **No production data in benchmarks.** Use disposable synthetic databases only. Never benchmark against the dev or production database.
7. **No release or history mutation without explicit approval.** Do not commit, tag, push, reset or rebase.
8. **Measure every optimization.** Record dataset shape, row counts, query plans, timings, payload size and memory before accepting a performance claim.

## 2. Current state — read before resuming

### Completed and previously verified

- **Issue #23:** inbox card layout fix was checked in Chromium.
- **Issue #24:** failed placement stops the current lead's remaining-step loop; regression coverage exists.
- **Version reporting:** bug report/sidebar now use the real app version.
- **Campaign queue/sent first slice:** paginated campaign leads, queue and sent history; server-side filters; lazy sent-history loading; `POST /campaigns/{id}/recalculate-queue` restored.
- **First send-scanner slice:** bounded `SLOT_SCAN_BATCH = 500`; paused campaign/inbox predicates; half-open send-day ranges; campaign analytics distinct-leads endpoint; scale indexes; synthetic harness; focused tests and frontend build passed before durable-job work started.
- **Overdue scanner fairness:** upcoming sends are queried before overdue work; overdue scans rotate using a `(scheduled_date, position_in_day, id)` cursor and wrap; regression tests were added and passed in the focused run.
- `git diff --check` was clean after the scanner work.

### Round-2 queue fail-safe — implemented and verified

**State:** implemented, gates green. Evidence is recorded in [SCALE_VERIFICATION.md](SCALE_VERIFICATION.md) §9.

- **Atomic global rebuild.** `app/routers/schedule.py:_recalculate_all_campaigns_inner` deletes and rebuilds `queue_slot` in one transaction; the commit follows placement and an exception rolls back, so the previous queue stays readable. `app/durable_jobs.py:_handle_recalculate_global` keeps the durable retry.
- **Chunked reads.** Enrollment and slot reads use `IN`/keyset chunks (`app/queue_logic.py:IN_CLAUSE_CHUNK_SIZE` = 1000, `RECALC_CHUNK_SIZE` = 500); no list of all enrollments is built for a query.
- **Rolling horizon.** `app/queue_logic.py:queue_horizon_days` (default 45) bounds v2 persistence; `extend_queue_horizon` tops up the window daily through the `queue_horizon_extend` durable job; legacy mode runs the classic engine instead (no horizon bound).
- **Audit, repair, latch.** `app/queue_audit.py` runs the code-based checks on the durable `queue_audit` job, records `QueueIncident` rows, runs a classic rebuild inline in `repair` mode and keeps it only when it beats the current health score, and latches to legacy after `QUICKLY_QUEUE_AUDIT_FALLBACK_WINS` accepted trials (or a failed rebuild with no later success).
- **Mode switch and visibility.** `app/queue_mode.py` holds `scheduler_mode` and `LEGACY_AVAILABLE`; `POST /api/system-health/queue-mode`, the health `queue` block, the Settings engine section and the Schedule notice expose it.

Evidence:

- `tests/test_queue_scale_guard.py` on PostgreSQL: **3 passed** — 35,000-enrollment rebuild past the 32,767 bind limit, 0.5 s sampler never sees an empty queue, injected failure keeps the previous slots.
- Full 120k case (`QUICKLY_RUN_120K=1`) is **on demand, not routine** (about 4 minutes): **3 passed**, 0.5 s sampler never saw an empty queue, injected failure kept the prior slots.
- `smoke_test/run_queue_checks.sh`: **185 passed, 4 skipped**. Destructive queue gate on isolated Postgres: **`All validations passed`**.
- `tests/test_queue_dispatch_capacity.py`: concurrent dispatch honours the effective daily limit and the 60-minute min-gap; the daily quota and min-gap compare against UTC `sent_at`, and the dispatch semaphore and per-inbox lock are per-event-loop (`app/jobs.py:_send_dispatch_semaphore`, `_inbox_send_lock`).
- Full suite: **947 passed, 34 skipped** plus the five documented baseline failures; `frontend` build green. The skips are the Postgres-only queue harnesses, which require explicit `QUICKLY_R2_TEST_URL` / `QUICKLY_CLASSIC_TEST_URL`.

### Queue and durable-job slice — verified

- **Durable jobs:** `BackgroundJob` table, partial unique dedupe index, `FOR UPDATE SKIP LOCKED` claim, leases + heartbeat, exponential retry, terminal failure, retention, and `rerun_requested` so a mutation arriving mid-run causes exactly one follow-up run. Startup no longer performs a global recalculation.
- **Recalculation serialization:** one session-scoped Postgres advisory lock covers every queue rebuild (global and campaign), so workers cannot rewrite shared inbox capacity concurrently. SQLite keeps a no-op path for deterministic tests.
- **Scoped recalculation:** keyset-chunked eligible enrollments, partials-first ordering, shared bounded capacity cache, paused handling, variant assignment in bounded `QueueSlot.id` chunks, idempotent retries, delete-safe.
- **Routing policy:** automatic queue-shaping mutations enqueue a durable *global* rebuild (no idle capacity left behind); reply classification repairs only the affected enrollments; only explicit `POST /campaigns/{id}/recalculate-queue` uses the scoped campaign rebuild.
- **Contracts:** `docs/QUEUE_RULES.md` lists the non-negotiable rules; `tests/test_queue_contract.py` pins weekday/window/order/no-early/no-waste and uses the smoke validator as authority.

Evidence:

- Queue gate, destructive smoke and the scale guard are recorded under [Round-2 queue fail-safe](#round-2-queue-fail-safe--implemented-and-verified) and in [SCALE_VERIFICATION.md](SCALE_VERIFICATION.md) §9.
- `frontend` build passes; `git diff --check` clean.

### Still open

1. Browser E2E runs on an isolated synthetic app + Postgres and covers login, campaigns paging, campaign queue/sent, analytics, schedule filters, import/export, recalculation and Unibox (17/17 checks; see `docs/SCALE_VERIFICATION.md` §8). The async-import progress UI is the one flow still uncovered.
2. `EXPLAIN (ANALYZE, BUFFERS)` review at 100K+ campaigns/leads. The 20K-campaign / 200K-log shape was reviewed: `email_log(campaign_id, sent_at)` serves the per-campaign sent group, the slot index `(scheduled_date, position_in_day, id)` gives the bounded overdue scan 4.8 ms after `ANALYZE` (the harness now analyzes after seeding), and a fresh bulk load without statistics can flip that plan to bitmap+sort (187 ms) — worth remembering when diagnosing a slow first tick.
3. Phase 7 open items: provider-message retention and SSE revision coalescing. Phase 8 open item: retention/backfill cursors for provider messages and slow-query/bloat observability.
4. Phase 6 deferred items: normalized-email unique indexes (product decision + backfill) and persisted async export artifacts. The cross-request import race is not covered by a unique constraint.

The five pre-existing full-suite baseline failures are listed in `SCALE_VERIFICATION.md` §8; they reproduce on clean `HEAD` and are not evidence that the new code is correct.

## 3. Implementation order

Each phase has a gate. Do not start dependent refactors on top of a red gate.

### Phase 0 — checkpoint the intermediate tree

- Inspect the complete diff and list which edits came from issues #22/#23/#24, the first performance slice and durable jobs.
- Run `git diff --check`, Python compilation, focused tests and frontend build.
- Add `tests/test_durable_jobs.py` before expanding the worker.
- Preserve all existing user changes; do not revert broad files to get a green run.

**Gate:** deterministic focused tests; no syntax errors; known baseline failures documented separately.

### Phase 1 — finish and review the current hot-path slice

Files: `app/jobs.py`, `app/routers/campaigns.py`, `app/routers/analytics.py`, `app/models.py`, `app/database.py`, `frontend/src/pages/CampaignDetail.jsx`, `scripts/perf/harness.py`, focused tests.

- Verify upcoming slots cannot starve behind overdue work.
- Verify overdue work rotates without unbounded scans or duplicate dispatch while `_pending_slot_ids` contains a task.
- Test pending IDs, paused rows, NULL-as-active campaign flags, same-time ordering and cursor wraparound.
- Rerun sent filters, distinct-lead totals, half-open day boundaries and issue #24 regression tests.
- Review all new indexes against actual `EXPLAIN (ANALYZE, BUFFERS)` plans.
- Run real-browser queue/sent/filter/analytics checks on isolated synthetic data.

**Gate:** focused tests + frontend build + browser E2E; benchmark proves bounded rows/tasks and no new query-plan regression.

### Phase 2 — make durable jobs correct and observable

Files: `app/durable_jobs.py`, `app/models.py`, `app/database.py`, `app/main.py`, `app/routers/schedule.py`, `tests/test_durable_jobs.py`.

Required behavior:

- Enqueue after the route's data commit so the worker cannot observe pre-commit state.
- Coalesce identical active work with a partial unique index; use advisory locking on Postgres to close concurrent enqueue races.
- Claim with `FOR UPDATE SKIP LOCKED`; execute one bounded worker pool per process/workload.
- Persist attempts, `run_at`, lease expiry, last error and completion/failure time.
- Heartbeat long jobs; reclaim expired leases after a crash; exponential backoff and terminal failed state.
- Ensure handler commit/rollback and final status updates cannot strand a successful job as running.
- Add retention for old completed/failed jobs and a small operator status endpoint or health summary.
- Keep startup free of an unconditional full recalculation.

Tests:

- dedupe while queued/running, enqueue again after completion;
- two workers cannot claim the same row on real Postgres;
- expired lease is reclaimed, live lease is not;
- retry/backoff and failed terminal state;
- exception rollback leaves data and job state consistent;
- a queued row survives closing and recreating the app session/engine;
- a completed row is not executed twice.

**Gate:** SQLite unit/integration tests and real-Postgres concurrency/restart tests pass.

### Phase 3 — scoped, chunked queue recalculation

Files: `app/queue_logic.py`, `app/routers/schedule.py`, `app/routers/campaigns.py`, `app/routers/leads.py`, `app/routers/inbox.py`, queue/recalculation tests.

- Add a `recalculate_campaign` durable job keyed by campaign ID.
- Process eligible enrollments in keyset batches, ordered by the existing partials-first rule. Do not build one all-campaign/all-enrollment Python list.
- Fetch campaign scheduling data once per campaign; reuse a bounded capacity cache across chunks.
- Keep the existing per-lead placement function and its 365-business-day behavior unchanged.
- Preserve inbox assignment and variant assignment semantics; assign variants in the same scoped flow, not a second all-queue pass.
- Commit progress/checkpoints between chunks. A retry must safely redo only unfinished work.
- Convert campaign/sequence/custom-content/enrollment mutations to campaign-scoped jobs.
- Reserve global jobs for changes that genuinely alter cross-campaign capacity/order (for example global strategy, priority or inbox capacity), and make those jobs internally campaign-chunked too.
- Deleting a campaign or lead must cancel/ignore stale scoped jobs safely.
- Compare old vs new results on identical synthetic fixtures before/after each orchestration change.

**Gate:** parity tests for schedule placement, quotas, windows, timezones, variants, paused states and issue #24; bounded memory at 100K+ enrollments; restart resumes without duplicate/lost slots.

### Phase 4 — campaigns and analytics read models

Files: `app/routers/campaigns.py`, `app/routers/analytics.py`, `frontend/src/pages/Campaigns.jsx`, `frontend/src/pages/Analytics.jsx`, `app/sql_search.py`.

Delivered:

- `GET /api/campaigns` is paged (`page`, `page_size` ≤ 200, `search`, `sort`) and returns `{items, total, page, page_size}`. Stats are grouped only for the page's ids.
- `GET /api/campaigns/options` is the bounded picker endpoint (`search`, `limit` ≤ 1000, id/name/paused/priority only).
- `GET /api/analytics/summary` aggregates the chart per day in SQL; payload is bounded by the date range, not campaigns.
- `GET /api/analytics/campaigns` is a paginated leaderboard with SQL-side sent/opens/clicks/replies/distinct-leads and page-scoped all-time sent/pending.
- `GET /api/analytics/daily` requires an explicit `campaign_id` selection (1–50) so the days × campaigns breakdown cannot be requested accidentally.
- Campaigns page: server-side search/sort/pagination; drag reorder stays enabled only when one page holds every campaign, because the reorder API renumbers the full list.
- Analytics page: server-side search picker, paginated table, SQL chart; no `days × campaigns` payload and no all-campaign download.

Deliberate deviation: no maintained `campaign_stats`/rollup tables. The list/leaderboard aggregates are grouped over a page of ids and stay bounded, while denormalized counters would add write-path drift on the queue/send paths that are intentionally frozen. Revisit only if a sort/filter over unlisted campaigns needs a global aggregate.

Measured on disposable Postgres 16 (20,000 campaigns / 5,000 leads / 200,000 logs / 60 days):

| Request | Time | Rows |
|---|---:|---:|
| campaigns page 1 | 145 ms | 50 |
| campaigns page 400 (offset 19,950) | 119 ms | 50 |
| campaigns search | 133 ms | 50 |
| campaigns/options | 7 ms | 20 |
| analytics/summary 60d | 88 ms | 60 |
| analytics/campaigns 60d page 1 | 401 ms | 50 |
| analytics/campaigns 60d page 200 | 388 ms | 50 |

**Gate:** no unbounded campaign response or DOM list; campaign pagination/filter browser E2E passed on an isolated synthetic app (see `SCALE_VERIFICATION.md` §8).

### Phase 5 — global Leads and Schedule

Files: `app/routers/leads.py`, `app/routers/schedule.py`, `app/lead_inbox_resolution.py`, `frontend/src/pages/Leads.jsx`, `frontend/src/pages/Schedule.jsx`, `frontend/src/pages/LeadDetail.jsx`, `app/mcp_leads.py`.

Delivered:

- `GET /api/leads/page` returns lean `LeadListItem` rows: no `custom_data`, no interaction timeline; detail views (`GET /api/leads/{id}`) still return both.
- `GET /api/leads` is lean and capped (`limit` ≤ 1000); the MCP `list_leads` tool uses the paged endpoint.
- Bulk status/delete use SQL selection subqueries (`_selection_subquery`) instead of materialising ids; explicit selections are capped at 5000 per request.
- `GET /api/leads/export` streams 500-row keyset batches (one key-discovery pass + one stream pass), so memory is bounded regardless of selection size.
- `/api/schedule/sent` and `/api/schedule/scheduled` accept `campaign_id` and `q`, default to 200 rows (max 1000), and keep bodies/events opt-in. The Schedule page filters server-side, loads bodies on row expansion, and pages with "Load more".

Measured on disposable Postgres (50,000 leads / 150,000 logs / 60 campaigns):

| Request | Time | SQL statements | Rows | Payload |
|---|---:|---:|---:|---:|
| leads page 1 | 199 ms | 9 | 100 | 74.5 KB |
| leads page 50 (offset 4,950) | 149 ms | 9 | 100 | 74.6 KB |
| leads page 500 (offset 49,950) | 214 ms | 9 | 100 | 73.6 KB |
| leads search | 159 ms | 9 | 11 | — |

Deferred: keyset cursors (offset on the `lead.id` index is stable at these depths), trigram indexes for substring search (ILIKE plans were acceptable at 50k).

#### Before/after on the same dataset

Same process, same row counts: disposable Postgres 16, 20,002 campaigns / 25,500 leads / 200,001 logs / 60-day range, old code (`HEAD` worktree) and current tree in sequence. "Before" rows/payload are what the old endpoint returned for the same UI action; "after" is the page the UI now requests.

| Request | Before | After |
|---|---|---|
| Campaign list page 1 | 4,882 ms · 20,002 rows · 12.7 MB | 36.7 ms · 50 rows · 31.7 KB |
| Campaign picker | endpoint absent | 6.8 ms · 200 rows · 14.2 KB |
| Analytics chart (60d) | 1,730 ms · 119,250 rows · 22.3 MB (`/daily`, no selection) | 34.2 ms · 60 rows · 7.9 KB (`/summary`) |
| Analytics leaderboard page 1 | computed client-side from the 22 MB daily payload | 292 ms · 50 rows · 10.1 KB |
| Analytics daily, 5 campaigns | 14.3 ms · 30 rows | 8.9 ms · 30 rows |
| Leads list | 13,821 ms · 25,500 rows · 57.2 MB (`/api/leads`) | 27.4 ms · 100 rows · 49.6 KB |
| Leads page 100 | 255.7 ms · 56.9 KB | 31.3 ms · 49.7 KB |
| Schedule sent page (200) | 618.6 ms | 294.4 ms |
| Schedule scheduled page (200) | 89.6 ms | 82.4 ms |

Queue scan on the same database (20,510 overdue slots): unbounded scan **136.9 ms / 20,510 rows** dispatched; bounded fair scan **4.6 ms / 500 rows** after `ANALYZE`. With the deliberately stale statistics a fresh bulk seed leaves behind, the bounded scan measured 165.5 ms — which is why the harness now runs `ANALYZE` at the end of `seed`.

**Gate:** flat memory/query count per page; no N+1 personalized rendering; deep-page and browser responsiveness verified.

### Phase 6 — imports, exports, verification and provider detection

Files: `app/routers/campaigns.py`, `app/routers/leads.py`, `app/email_verification.py`, `app/email_provider.py`, frontend import/export paths.

Delivered:

- The synchronous CSV import streams the `UploadFile` through a `TextIOWrapper` (no full-file `read()` for real uploads) and processes 500-row batches with set-based lead/enrollment lookups. Both import paths reject files over 25 MB; the async path first reads that bounded upload once to stage it on disk. Provider detection runs per batch with a 10-way semaphore; slot reservation runs per batch.
- Import preview (`confirm_only`) streams the upload and returns counts plus the `invalid_format` email list. That list is not capped, so a preview of a file with many malformed rows still grows with the input; only the full import caps `duplicate_leads` at 100.
- Global and campaign CSV exports stream keyset batches instead of building the whole file in memory (campaign headers come from `_CAMPAIGN_LEADS_CSV_BUILTIN`).
- Provider detection caches per domain (bounded 4096 entries), so a shared domain is resolved once per process.
- `verify_batch` chunks its task list instead of creating one task per email.
- `duplicate_leads` in the import response is capped at 100; `already_enrolled` carries the full count.

- **Durable, resumable import.** `POST /api/campaigns/{id}/leads/import/async` stages the upload under `QUICKLY_IMPORT_STAGING_DIR` and enqueues a `csv_import` durable job. The shared processor in `app/csv_import.py` commits each batch and writes the job's `row_offset` (plus cumulative counts) in the same transaction, so a crash resumes at the last committed batch. `GET /api/campaigns/{id}/leads/import/{job_id}` reports status, offset and counts. `QUICKLY_IMPORT_BATCH` tunes the batch size. Replayed rows are safe because lead lookup and per-campaign enrollment are checked before insert; `tests/test_csv_import_durable.py` covers completion, resume from a prefix, replay from offset 0, and the queue/status endpoints.

Deferred with reasons:

- Unique indexes on normalized lead email / `(campaign_id, lead_id)`: needs a product decision on which duplicate wins (merge vs skip) and a data backfill; adding the constraint without that would break existing imports.
- Persisted async export artifacts: the streamed CSV covers current sizes; very large exports still depend on the client staying connected.

Not re-verified in this pass: two imports racing the duplicate check. The restart path is tested, but a cross-request race still relies on the per-campaign enrollment check rather than a unique constraint.

**Gate:** concurrent import cannot duplicate enrollments; restart resumes; memory stays flat on 100K-row import/export; errors remain attributable to rows.

### Phase 7 — Unibox, sync, tracking, webhooks and notifications

Files: `app/unibox.py`, `app/routers/unibox.py`, provider sync modules, `app/tracking_events.py`, `app/webhooks.py`, `app/notifications.py`.

Delivered (Unibox read/sync slice):

- **Thread list** is page-bounded: Gmail/O365/SMTP thread metadata is filtered, ordered and limited in SQL (`offset + page_size` per provider), then the page's lead badge and latest snippet/headers are resolved with three `IN` lookups. No `row_number()` window runs over `gmail_message` / `office365_message` / `smtp_message`, and no body column is selected for the list.
- **Thread detail** returns the newest 200 messages (`UNIBOX_THREAD_MESSAGE_LIMIT`, min 20) with an additive `has_more` flag for Gmail, O365 and SMTP, so one giant thread cannot decide payload size.
- **Sync/backfill** runs through a per-loop semaphore (4 concurrent inboxes, 25-inbox batches), records per-inbox failures instead of aborting the run, and guards bulk sync/backfill against overlapping runs. Initial-sync history anchors advance only after the whole window is mirrored, and a restarted backfill skips messages already mirrored.
- **Outbound webhooks and notifications are a durable outbox.** `fire_webhook_event` no longer POSTs or dispatches in the request/tracking path; it enqueues one `webhook_delivery` row per subscribed endpoint (stable `delivery_id`) and one `notification_dispatch` row per event. The durable worker delivers webhooks with retry/backoff (5 attempts, exponential), sends `X-Quickly-Delivery` and `delivery_id`, and records terminal failures; notification fan-out (in-app rows + opt-in email) runs in its own job transaction. A slow endpoint or a restart can no longer delay sends/tracking or drop the event. Tests: `tests/test_webhooks.py` (21 passed), `tests/test_notifications.py`.
- Existing API shape and ordering (unread replies first, then newest) are unchanged; `has_more` is the only added key.

Measured on disposable Postgres, 4,000 Gmail threads × 8 messages (32,000 messages, bodies present):

| Request | Before | After |
|---|---|---|
| list page 1, size 100 | 161.8 ms · 3 statements · 31.4 KB | 30.0 ms · 6 statements · 31.4 KB |
| list page 40, size 50 | 162.4 ms · 3 statements · 15.7 KB | 48.2 ms · 6 statements · 15.7 KB |

Both statement counts are constant per page; the old three statements each windowed the full message table, so their cost grows with total messages, while the new six touch only the requested page.

- **Tracking retries are de-duplicated.** A pixel hit or click redirect that repeats for the same email log and IP within `QUICKLY_TRACKING_DEDUPE_SECONDS` (default 5) records one event and fires one webhook, so mail-client prefetch and link scanners no longer inflate opens/clicks. A different IP is still a real second event. Tests: `tests/test_tracking_dedupe.py`.
- **Bounded retention.** `app/retention.py` deletes tracking events older than `QUICKLY_TRACKING_RETENTION_DAYS` (default 365) and notifications older than `QUICKLY_NOTIFICATION_RETENTION_DAYS` (default 90) in `QUICKLY_RETENTION_BATCH` (default 5,000) batches, each in its own commit. It runs daily at 03:15 as a durable `retention_sweep` job, so a restart during the sweep reruns it. Tests: `tests/test_retention.py`.

Still open in Phase 7: provider-message retention and SSE revision coalescing were not changed; no claims are made for them.

**Gate:** million-message synthetic list stays page-bounded; provider throttle tests; duplicate webhook/tracking retries do not duplicate side effects; sync restart resumes.

### Phase 8 — health, backups, migrations and operations

Files: `app/routers/system_health.py`, `app/backup_pg.py`, `app/backup_schedule.py`, `app/routers/backup.py`, `app/database.py`, `scripts/db/`, settings/frontend health views.

Delivered in this pass:

- **Health snapshot cache:** `GET /api/system-health` probes provider APIs and tracking domains over the network. The response is now cached for 15 s (`?refresh=true` bypasses it), so a burst of page loads no longer repeats the probes. `tests/test_system_health_cache.py` asserts a cached read issues no SQL and `refresh=true` re-queries.
- **Configurable pool bounds:** `QUICKLY_DB_POOL_SIZE`, `QUICKLY_DB_MAX_OVERFLOW`, `QUICKLY_DB_POOL_TIMEOUT`, `QUICKLY_DB_POOL_RECYCLE` and `QUICKLY_DB_POOL_PRE_PING` configure the async engine. Defaults match the previous engine except `pool_recycle=1800` (SQLAlchemy's default is no recycle), so connections now refresh after 30 minutes.
- **Online index script:** `scripts/db/create_indexes_concurrently.sql` builds the scale indexes with `CREATE INDEX CONCURRENTLY`, including invalid-index recovery notes and the queue index swap. Startup migrations still use plain `CREATE INDEX`, so large upgrades should run the script first. The script was executed with `psql -v ON_ERROR_STOP=1` against a fresh schema under concurrent `email_log` inserts: all expected indexes present and zero invalid indexes. Build duration under a multi-million-row load was not measured.
- **Operator visibility:** `/api/system-health` now reports durable-job backlog (`queued`/`running`/`failed`, oldest queued timestamp, active work by kind) and connection-pool size/checked-out/overflow alongside the existing service probes.

- **Streaming backups and restores.** `pg_dump -Fc` writes straight to a temp file (`pg_dump_custom_to_path`); the `.qbk` packer streams the dump through AES-GCM chunk by chunk and appends the GCM tag (`pack_backup_to_file`). Scheduled/manual backups deliver from that file (local copy or streamed multipart webhook), and downloads return the temp file through `FileResponse` instead of buffering it. Both restore entry points (admin Settings and the first-user setup flow) spool the upload to disk chunk by chunk, read metadata from the header only (`read_backup_metadata_file`), and stream-decrypt into the staging dump (`unpack_backup_file`). The byte format is unchanged: `tests/test_backup_streaming.py`, `tests/test_backup_package.py` and `tests/test_setup_restore_streaming.py` prove file and byte readers accept each other's output for plain and encrypted backups.

Measured packaging peak RSS for a 200 MB `pg_dump` payload (encrypted, same manifest):

| Path | Time | Peak RSS above baseline |
|---|---|---|
| Buffered `pack_backup` (old) | 0.64 s | ~1,002 MB |
| Streaming `pack_backup_to_file` | 0.77 s | ~5 MB |

The streaming path writes a byte-identical format; the extra time is file I/O.

Still open:

- Retention/backfill cursors for provider messages and slow-query/bloat observability were not reworked.

These remaining items are real operational risks, not silently accepted. They need their own failure-mode tests (large dump/restore under load, provider-message policy) that were not run here.

**Gate:** large backup/restore test; online migration test under concurrent writes; health response performs no external repair; operational dashboards expose backlog/age/failure.

### Phase 9 — frontend resource bounds and final system verification

Delivered:

- **Bounded API cache:** the stale-while-revalidate `Map` is now an LRU with a 40-entry / 4 MB budget, with byte accounting; a long-lived tab no longer retains every list it ever opened.
- **Route-level code splitting:** every page is `React.lazy` with a splash fallback. The main bundle dropped from **1,485 KB (425.7 KB gzip)** to **461.6 KB (152.6 KB gzip)**, with per-page chunks (`CampaignDetail` 352 KB, `Settings` 89 KB, `Inboxes` 73 KB, `Schedule` 21 KB, `Leads` 17 KB, …).
- **Polling respects visibility:** Schedule, notifications, Unibox notifications and system health stop their intervals while the tab is hidden and refresh once when it becomes visible again.
- **Duplicate GETs collapse:** identical concurrent GETs share one in-flight promise, so focus + timer + SSE refreshes no longer issue the same request twice.
- **Stale requests abort on filter changes:** Campaigns, Analytics, Leads and Schedule abort the previous request when the page/search/filter changes (`api.get(path, { signal })`), so a slow old response cannot overwrite a newer one and the server stops rendering work nobody will read.

Still open: DOM virtualization for lists (lists are paginated server-side) and bundle tuning below the 500 KB warning threshold.

**Gate:** run the full verification matrix in [SCALE_VERIFICATION.md](SCALE_VERIFICATION.md).

## 4. Suggested implementation batches

Keep each batch reviewable and independently testable:

1. `scanner-fairness` — current scanner review/tests/browser evidence.
2. `durable-core` — model, migration, worker, contention/restart tests.
3. `campaign-recalc` — chunked scoped handler, call-site conversion, parity/restart tests.
4. `campaign-read-models` — paginated campaigns, counters, analytics rollups.
5. `global-read-paths` — Leads, Schedule and Unibox list/read models.
6. `resumable-pipelines` — imports, exports, verification, sync, outbox.
7. `operations` — streaming backups, online migrations, retention and health.
8. `scale-gate` — full synthetic matrix, real-browser E2E, memory/query/payload report.

Do not mix unrelated frontend/backend phases in one unreviewable diff.

## 5. Explicit non-goals for the first scaling pass

- Rewriting the scheduling decision algorithm.
- Kafka, Kubernetes, a separate job service or mandatory read replicas.
- Partitioning tables without query/bloat evidence.
- Claiming support from one large-campaign benchmark only.
- Dropping legacy indexes without checking all query plans.
- Silently changing analytics metric definitions or scheduling semantics.

## 6. Done definition

The scaling effort is complete only when all of these are evidenced:

- Every hot list endpoint is bounded and server-filtered.
- Every whole-dataset job is durable, chunked, resumable and observable.
- No routine startup or single-lead/single-campaign mutation causes a full clear-and-rebuild.
- Concurrent workers and restarts do not duplicate sends/enrollments or lose jobs.
- Synthetic large-campaign, many-campaign, many-inbox, large-Unibox and tracking-heavy scenarios meet the recorded latency/memory/backlog targets.
- Real-browser flows pass on isolated synthetic data.
- Focused tests, full suite (excluding only documented pre-existing baseline failures), frontend build, migration/backup/restore and restart checks have fresh results.
- Remaining risks and unsupported scale are stated explicitly rather than calling the system "flawless" without evidence.
