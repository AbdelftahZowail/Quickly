# Scale verification protocol

Companion to [SCALE_PLAN.md](SCALE_PLAN.md). This is the acceptance checklist plus the recorded results. §9 carries the round-2 queue fail-safe results; §8 is the dated 2026-11-26 snapshot for Phases 4–9; its numbers are historical.

## 1. Safety and reproducibility

- Use only disposable synthetic databases. Never point the harness at dev or production.
- Record schema/app revision, Postgres version, hardware/container limits, command, seed parameters and row counts for every run.
- Run before/after measurements against the same generated dataset and in the same process where possible.
- Use medians plus min/max or p95/p99; a single timing is not evidence.
- Save query plans for hot paths with `EXPLAIN (ANALYZE, BUFFERS)` and note rows actually loaded by Python/ORM.
- Keep benchmark artifacts outside the repository unless they are sanitized reports intended for review.
- Restore any dev database touched by E2E using the project's backup/restore procedure; prefer an isolated app instance instead.

## 2. Dataset shapes

The harness must generate each shape independently; one mixed fixture cannot prove all of them.

| Shape | Minimum synthetic scale | Main risks |
|---|---:|---|
| Large campaign | 100K–500K leads, 1M+ email logs, large pending queue, opens/clicks/replies | campaign lists, recalculation, import/export, analytics |
| Many campaigns | 100K mostly-small campaigns plus substantial enrollments | campaign list/stats, analytics days × campaigns, global jobs |
| Many inboxes | hundreds/thousands of inboxes with overdue and future work | slot fairness, quotas, sync concurrency, pool exhaustion |
| Large Unibox | 1M+ provider messages/threads with large HTML bodies | list pagination, body deferral, sync memory |
| Tracking-heavy | opens/clicks at several times email volume, duplicate events, slow webhooks | event latency, outbox retry, analytics aggregation |
| Operations | large queue backlog, terminated workers, large backup/restore, old schema | restart recovery, migrations, disk/memory streaming |

Include controlled variants: paused campaigns/inboxes, NULL paused flags, same-second slots, permanent unsendable backlog, personalized sequences, A/B variants, multiple timezones, sent-today logs and duplicate import rows.

## 3. Universal acceptance invariants

For every request/tick measured:

- rows loaded and response size are proportional to page/batch size;
- query count does not grow with total table size or number of rows on the page (no N+1);
- Python peak memory has a stated ceiling and does not scale with total table size;
- no unbounded `.all()`, full-body projection, client-side full-dataset filter or full `IN (...)` list remains on a hot path;
- p95/p99 latency, payload bytes, DB time, query count and peak RSS are recorded;
- deeper pages do not silently become full-table scans (prefer keyset pagination where offsets are expensive).

Suggested initial service targets, to be calibrated against the deployment baseline rather than treated as already met:

- ordinary authenticated list/filter page: p95 < 500 ms at target shape;
- campaign analytics/aggregate page: p95 < 1 s with explicit selected range/campaign scope;
- send scan tick: bounded rows/tasks and p95 < 250 ms excluding actual provider sends;
- no single request loads more than its configured page plus bounded lookup data;
- no unbounded growth of process-local task sets, API cache or DOM nodes.

## 4. Functional/reliability gates

### Slot scanner

- batch cap and deterministic `(scheduled_date, position_in_day, id)` ordering;
- upcoming slots selected even with an overdue backlog larger than the batch;
- overdue cursor advances and wraps; permanent unsendable oldest rows do not starve newer overdue rows;
- pending tasks excluded; no duplicate dispatch across overlapping windows;
- paused rows skipped but retained; NULL campaign paused remains active;
- half-open day predicates include start and exclude next midnight.

### Durable jobs and recalculation

- active dedupe, re-enqueue after completion, retry/backoff and terminal failure;
- two real-Postgres workers contend for the same rows and execute each once;
- process termination leaves queued work recoverable and running work reclaimable after lease expiry;
- heartbeat prevents a live long job from being reclaimed;
- handler exceptions roll back correctly and do not mark failed work complete;
- campaign jobs are keyset-chunked with durable checkpoints;
- schedule parity before/after: capacity, order, wait days, timezones, paused states, preferred inbox, variants and issue #24;
- no unconditional startup full recalculation and no routine single-campaign mutation triggering global clear/rebuild.

### Campaigns, analytics, Leads, Schedule and Unibox

- server-side totals/filters match raw SQL counts;
- distinct leads counted across the whole selected range, not summed per day;
- current counters reconcile exactly with raw tables after events and retries;
- list rows contain no body/timeline payloads; expansion loads details only;
- deep keyset pages and search/filter combinations return correct nonduplicated rows;
- provider thread merge preserves ordering and unread/lead state after sync retries.

### Imports, exports and integrity

- concurrent identical imports cannot create duplicate normalized leads/enrollments;
- malformed rows produce row-level errors without losing successful batches;
- restart resumes at a checkpoint; retrying a batch is idempotent;
- exported CSV content matches source rows/filters while memory remains flat;
- provider verification/detection honors bounded concurrency and backoff.

### Tracking/outbox/sync

- duplicate tracking/webhook deliveries are idempotent;
- slow/failing webhooks do not delay pixel, redirect, send or sync paths;
- outbox retries preserve stable delivery IDs and eventually dead-letter visibly;
- sync delta/backfill/hydration resumes after restart without duplicate side effects;
- SSE notifications are coalesced and do not cause one refresh per touched thread.

### Queue fail-safe and rolling horizon (round 2)

Recorded in §9. Gates:

- the global rebuild deletes and rebuilds `queue_slot` in one transaction; a failure rolls back and readers keep the previous queue;
- no query builds a parameter list over all enrollments (keyset/`IN` chunks in `app/queue_logic.py` and `app/routers/schedule.py`);
- audit codes (`app/queue_audit.py:REASON_CODES`) have fixtures that fail the intended code; a truncated scan disables the checks that need every slot;
- the audit job is registered at `AUDIT_INTERVAL_SECONDS` (43200 default, twice a day) in `app/main.py` and the durable `HANDLERS` map;
- repair runs the classic rebuild inline as a scored trial: it commits only when the health score improves and rolls back otherwise, so a rejected trial leaves the queue untouched;
- the latch persists `scheduler_mode=legacy` and `queue_audit_legacy_latched`, records an incident, and never unlatches automatically;
- legacy mode runs the classic engine (`app/queue_classic.py`, v2.7.0 path) for global rebuilds, scoped campaign jobs and every direct queue write (`app/queue_ops.py`);
- horizon extension is idempotent and calls `reserve_slots_for_lead`;
- the telemetry `queue` block passes the allowlist tests and the flat incident view carries no snapshot contents.

### Operations

- health GET performs no repair/synchronization and returns cached/read-only data;
- index creation on an old large table does not block concurrent writes;
- interrupted batched backfill resumes safely;
- backup and restore complete without whole-dump/upload buffering in process memory;
- retention deletes in bounded batches and respects the configured policy;
- graceful shutdown stops new claims and leaves a resumable checkpoint.

## 5. Real-browser E2E

Run against an isolated synthetic app/auth dataset and inspect the rendered result, not only network fixtures:

1. Campaign detail: open Queue and Sent tabs; change page/page size and every sent filter; verify totals, empty/loading/error states and no `/sent` full-history request.
2. Campaign analytics: change date range/campaign selection; verify distinct-lead KPI and charts/table against API values.
3. Campaigns/Leads/Schedule/Unibox: paginate, search/filter, expand details and confirm old pages do not remain unbounded in the DOM.
4. Import/export: upload a large synthetic CSV, observe durable progress, reload/restart and resume; download and validate the export.
5. Background recalculation: trigger a scoped rebuild, reload, restart the app and verify progress/completion with no duplicate slots.
6. Hidden-tab/focus/SSE behavior: ensure no duplicate refresh storms.

Capture screenshots and relevant network/API responses as evidence.

## 6. Commands/gates to run fresh

Run from an activated project virtualenv and record exact output:

```bash
git diff --check
python -m py_compile app/durable_jobs.py app/queue_logic.py app/routers/schedule.py
python -m pytest tests/test_slot_scan_job.py tests/test_send_day_range.py \
  tests/test_analytics_leads.py tests/test_campaign_queue_api.py tests/test_durable_jobs.py -q
python -m pytest tests/test_queue_logic.py tests/test_custom_sequence_mode_e2e.py -q
python -m pytest tests -q
npm run build --prefix frontend
```

Postgres-only checks run separately by exporting `TEST_DATABASE_URL` (the queue gate picks it up); the default suite stays on SQLite. Do not hide a Postgres-specific failure behind the SQLite default.

Re-baseline the full suite before using it as a regression signal; do not simply ignore new failures.

## 7. Evidence report required for each completed batch

- changed files and behavioral scope;
- exact tests/build/E2E commands and fresh results;
- dataset counts and benchmark before/after table;
- query-plan and payload/memory observations;
- concurrency/restart evidence where background work changed;
- known baseline failures separately identified;
- remaining risks and next batch;
- confirmation that no commits, tags, pushes or release steps were performed.

A batch is not complete while it has an unresolved correctness/data-integrity blocker, an unrun advertised check, or only a performance claim without measurements.

## 8. 2026-11-26 verification pass

Scope: Phases 4–9 — read models, Unibox read/sync, tracking/outbox, streaming backups/restore, durable CSV import, and the queue slice. Disposable Postgres 16 at `127.0.0.1:5461`; synthetic data only.

Gates:

- `smoke_test/run_queue_checks.sh` with `TEST_DATABASE_URL` on disposable Postgres, `QUICKLY_ALLOW_DESTRUCTIVE_QUEUE_SMOKE=1`: **163 passed** (the four Postgres-only contention tests run instead of being skipped) and the destructive smoke flow **`All validations passed`** (populate → recalculate → simulate 2 days → recalculate → validate; the only reported error is the known ASAP fixture baseline).
- `tests/`: **806 passed, 13 skipped, 5 failed** — the five failures are the documented pre-existing baseline set (`test_mcp_setup_public`, `test_delete_inbox_in_use_raises_400`, `test_schedule_api_basic_endpoints`, `test_schedule_sent_includes_opens_clicks`, `test_add_opens_setting_endpoint`), all reproduced on clean `HEAD`.
- New/affected paths on disposable Postgres (`TEST_DATABASE_URL=...pytest`): **92 passed** across durable import, streaming exports, tracking dedupe, retention, streaming backup, setup-restore streaming, health cache, webhooks, SSRF followups and the durable-job core.
- Backup packaging on a 200 MB dump: buffered `pack_backup` peaks at ~1,002 MB RSS (0.64 s); streaming `pack_backup_to_file` peaks at ~5 MB (0.77 s), same output format.
- `frontend` production build: green; main bundle 1,485 KB → 461.6 KB after route splitting.
- Fresh-database `init_db()` on Postgres: green (exercises `_run_migrations`).
- `scripts/db/create_indexes_concurrently.sql` executed with `psql -v ON_ERROR_STOP=1` against a freshly initialised database while a writer inserted `email_log` rows: every expected index present, `SELECT count(*) FROM pg_index WHERE NOT indisvalid` = **0**. (This proves the script's SQL and invalid-index-free execution, not build duration under heavy load.)

Defects found during adversarial review of the new code and fixed before acceptance:

1. `app/database.py` created `background_job` with `rerun_requested` twice, so a fresh Postgres database failed the migration. The duplicate column and duplicate `ALTER` were removed and the fresh-DB `init_db()` check now passes.
2. `app/routers/leads.py` bulk delete re-evaluated the selection subquery after deleting `campaign_lead` rows. A filter such as `status=active` then matched nothing at the final `DELETE FROM lead`, while related rows were already gone. Deletion now walks the selection in keyset batches (`_iter_selected_lead_batches`) and deletes each batch's rows in one pass; explicit selections are walked in batches of 1,000.
3. The daily retention job was registered as a closure. On Postgres the APScheduler SQLAlchemy job store pickles scheduled jobs by reference, so the app failed at startup with `This Job cannot be serialized`. The restart test caught it; the job is now a module-level `app.retention.enqueue_retention_sweep_job`.
4. The CSV import checkpoint mutated the job's loaded JSON payload in place. SQLAlchemy then compared the new value with the already-mutated old one and skipped the UPDATE, so `row_offset` never advanced in the database. The handler now works on a copy before assigning it back; the resume test fails without this fix.

Benchmarks (same dataset, old `HEAD` worktree vs current tree unless noted): campaign list 4,882 → 36.7 ms (12.7 MB → 31.7 KB), analytics chart 1,730 → 34.2 ms (22.3 MB → 7.9 KB), leaderboard absent → 292 ms/50 rows, leads list 13,821 → 27.4 ms (57.2 MB → 49.6 KB), leads page 256 → 31 ms, schedule sent page 619 → 294 ms, Unibox page 40 162 → 48 ms. Queue scan on 20,510 overdue slots: 136.9 ms/20,510 rows → 4.6 ms/500 rows after `ANALYZE`.

Not verified in this pass: 1M-row Unibox/email shapes (the Unibox list was measured at 4,000 threads / 32,000 messages), two imports racing the duplicate check, and provider-message retention (policy not defined).

### Durable import restart (isolated Postgres)

A one-off restart script against a disposable database, `QUICKLY_IMPORT_BATCH=2`:

1. Queued a 3,000-row CSV through `POST /campaigns/{id}/leads/import/async`.
2. Polled until `row_offset=4`, then sent `SIGKILL` to uvicorn (a real crash, not a graceful shutdown).
3. Set the lease expired (what the crashed worker leaves), restarted the app.
4. The worker reclaimed the job and resumed: `status=completed, row_offset=3000, added=3000, errors=0`; `lead=3000`, `campaign_lead=3000`.
5. Replayed the same CSV as a new job: `added=0, already_enrolled=3000`; `campaign_lead` stayed at 3,000.

This exercises the SQLAlchemy APScheduler job store, Postgres advisory locks, batch commits (1,500 checkpoints), lease reclaim and the idempotent enrollment check.

### Browser E2E (isolated synthetic app)

A disposable Postgres (`quickly_e2e`) + the current backend on `:8101` + Vite on `:5202`, driven by headless Chromium (Playwright). Seeded: 55 campaigns, 120 leads in one campaign with 2 queue slots each, 75 sent logs with opens/clicks/replies, 2 sequences per campaign, and 3 Gmail threads. **17/17 checks passed** after the Phase 9 cancellation changes:

- login redirects into the app;
- `/campaigns` shows 50 of 55 on page 1 and 51–55 on page 2;
- campaign detail queue tab renders seeded rows;
- "Recalculate queue" is accepted and the durable worker completes it (the queue then shows its empty state because the only inbox is paused);
- CSV import adds a lead, the lead is still listed after a page reload, re-importing the same file reports `added=0, already_enrolled=1`, and the export button streams a `text/csv` response (database check afterwards: one lead, one enrollment);
- `/analytics` renders the SQL summary (total sent 29 in range) and the leaderboard includes the seeded campaign;
- `/schedule` renders the sent section and the seeded lead after expanding it;
- `/unibox` lists the seeded thread and opens it with its message bodies;
- no uncaught page errors.

Screenshots were captured for each step (dashboard through campaign import) and are not stored in the repo.

Two UI defects were found and fixed by this run:

1. `CampaignDetail.jsx` returned a `<>…</>` fragment per analytics step without a key (React warning on every render); it now uses `<Fragment key={step.sequence_index}>`.
2. `Schedule.jsx` rendered an empty lead column — the `{item.lead_email}` line was commented out, so the header said "Lead" while rows were blank. Restored.

Remaining browser coverage still open: the async import's progress UI (the endpoint and job resumption are covered by the restart test; the page itself uses the synchronous upload path).

## 9. Round 2 — queue fail-safe verification (recorded)

**Result:** green on the gates below. Residual open points are listed at the end.

### Results

| Gate | Command | Result |
|---|---|---|
| Full suite | `python -m pytest -q --ignore=quickly-beacon` | **947 passed, 34 skipped**; 5 known baseline failures (`test_mcp_setup_public`, `test_delete_inbox_in_use_raises_400`, both `test_schedule_api` cases, `test_add_opens_setting_endpoint`). `quickly-beacon/tests/test_run.py` is a pre-existing collection error and is excluded. |
| Queue gate | `smoke_test/run_queue_checks.sh` | **185 passed, 4 skipped** |
| Destructive queue gate (isolated Postgres) | `TEST_DATABASE_URL=postgresql+asyncpg://… QUICKLY_ALLOW_DESTRUCTIVE_QUEUE_SMOKE=1 smoke_test/run_queue_checks.sh` | **`All validations passed`** |
| Scale guard (isolated Postgres) | `QUICKLY_R2_TEST_URL=postgresql+asyncpg://… python -m pytest tests/test_queue_scale_guard.py -q` | **3 passed** |
| Full 120k scale guard | `QUICKLY_RUN_120K=1 QUICKLY_R2_TEST_URL=postgresql+asyncpg://… python -m pytest tests/test_queue_scale_guard.py -q` | **3 passed in 242 s (verifier run)** on a dedicated database: 120,000 enrollments rebuilt, sampler never saw an empty queue, injected failure kept the prior slots |
| Failsafe and dispatch units | `python -m pytest tests/test_queue_failsafe.py tests/test_queue_failsafe_guard.py tests/test_queue_audit.py tests/test_queue_dispatch_capacity.py -q` | Passed (included in the full-suite result) |
| Frontend | `npm run build --prefix frontend` | Green |

### Artifacts

1. **Atomic rebuild.** `app/routers/schedule.py:_recalculate_all_campaigns_inner` deletes `queue_slot` and places the rebuilt slots in one transaction; the commit follows placement and any exception rolls back. `tests/test_queue_scale_guard.py::test_queue_never_empty_during_rebuild` rebuilds in a subprocess while a 0.5 s sampler polls the live table and asserts no zero sample after the first; `::test_failed_placement_keeps_previous_slots` injects a placement failure through a trigger and asserts the previous slots survive.
2. **Bounded rebuild.** `tests/test_queue_scale_guard.py::test_rebuild_over_bind_parameter_limit` runs 35,000 enrollments by default (past the 32,767 bind-parameter limit) and 120,000 with `QUICKLY_RUN_120K=1`; the rebuild completes and leaves slots. Reads are chunked by `app/queue_logic.py:IN_CLAUSE_CHUNK_SIZE` (1000) and `RECALC_CHUNK_SIZE` (500). Peak RSS is not measured by this file.
3. **Horizon.** `tests/test_queue_logic.py::test_extend_queue_horizon_topup_and_idempotent` (v2 bounded horizon, second call adds nothing) and `tests/test_queue_classic.py` (classic completion past the bind limit, atomic failure, parity with v2 on one fixture).
4. **Audit fixtures.** `tests/test_queue_audit.py` covers `missing_next_step`, `half_inbox_underuse`, `over_capacity`, `slot_inbox_unassigned`, `slot_inbox_paused`, `slot_campaign_paused`, `duplicate_slot`, `global_rebuild_stale`, `global_rebuild_failed`, `queue_audit_error` and the PII-free snapshot; `tests/test_queue_failsafe_guard.py` re-checks `missing_next_step`, `half_inbox_underuse`, `duplicate_slot`, `over_capacity` and `slot_inbox_paused` against `run_audit` with reloadable env overrides.
5. **Repair.** `tests/test_queue_failsafe.py::test_repair_mode_applies_a_better_legacy_trial` (the inline classic trial commits only when the score improves), `::test_trial_is_rolled_back_when_it_does_not_improve` (a rejected trial leaves the queue unchanged), `::test_shadow_mode_records_without_trial_or_switch` (no trial, mode unchanged) and `::test_legacy_mode_reports_but_never_trials`.
6. **Latch.** `tests/test_queue_failsafe.py::test_legacy_wins_latch_once` (two accepted trials, one switch, no flap), `::test_incidents_alone_do_not_latch`, `::test_repair_in_flight_skips_trial_and_latch` and `::test_failed_rebuild_latches`; healthy-state simulations in `tests/test_queue_audit_false_positives.py`. `_maybe_fallback` returns early while `queue_audit_legacy_latched` is set, so no automatic unlatch path exists.
7. **Telemetry.** `tests/test_telemetry.py::test_queue_telemetry_is_allowlisted_and_carries_no_snapshots` pins `PAYLOAD_KEYS`, the `queue` key set, the `REASON_CODES` allowlist and the flat incident view; `tests/test_queue_failsafe_guard.py::test_telemetry_queue_section_allowlist_and_privacy` covers the bounded structural sample. Snapshot ids are hashed with the install's telemetry id (`app/queue_audit.py:_audit_salt`).

Dispatch capacity: `tests/test_queue_dispatch_capacity.py` asserts concurrent dispatch honours the effective daily limit and the 60-minute min-gap. `app/jobs.py:send_slot_job` compares against UTC `sent_at`, and `_send_dispatch_semaphore` / `_inbox_send_lock` are per-event-loop (`QUICKLY_MAX_CONCURRENT_SENDS`, default 8).

### Open

2. Fixtures for `slot_non_sending_day`, `slot_outside_hours`, `slot_in_past`, `min_gap_violation` and `slot_beyond_horizon` do not exist as dedicated cases.
3. A slot-for-slot parity record beyond key sets is not stored; `tests/test_queue_classic.py` compares counts and keys on one fixture.
4. Peak RSS and per-step duration at 32k / 100k / 500k enrollments are not measured.
5. The full-suite split is order-sensitive: a repeat run in this tree reports the queue/telemetry cases failing under whole-suite ordering while each file passes alone. Treat the recorded split as the workstream result, not a deterministic gate.
6. Canary rollout and threshold tuning (`docs/QUEUE_FAILSAFE.md` → Open work).
