# Queue fail-safe: audit, repair and legacy fallback

Companion to [QUEUE_RULES.md](QUEUE_RULES.md) and [SCALE_PLAN.md](SCALE_PLAN.md). This file records the safety layer around the scheduler, the gates it passes, the work that stays open, and the exact removal steps.

**No scheduling rule changes.** Audit, repair, rolling horizon and legacy mode all preserve rules 1–10 of [QUEUE_RULES.md](QUEUE_RULES.md). An audit only restores a violated invariant; it never chooses a different day, window, order, inbox or variant than the existing oracle.

## Status

| Component | State | Implemented in |
|---|---|---|
| Mode switch (`v2` / `legacy`) | Implemented | `app/queue_mode.py:get_mode`, `set_mode`, `LEGACY_AVAILABLE`; setting key `scheduler_mode`; `POST /api/system-health/queue-mode` in `app/routers/system_health.py:set_queue_mode` |
| Audit job | Implemented | `app/queue_audit.py:run_audit`, `handle_audit_job`, `enqueue_audit_job`, `AUDIT_JOB_KIND`, `AUDIT_INTERVAL_SECONDS`; handler `app/durable_jobs.py:_handle_queue_audit` |
| Audit scheduling | Implemented | `app/main.py` job `queue_audit` at `app/durable_jobs.py:queue_audit_interval_seconds`; registration in the `HANDLERS` map |
| Repair flow | Implemented | `app/queue_audit.py:_trial_legacy_rebuild`: runs `app/queue_classic.rebuild_classic(commit=False)` in one transaction, kept only when `_health_score` improves |
| Classic engine | Implemented | `app/queue_classic.py` (v2.7.0 rebuild path) + `app/queue_logic_classic.py` (v2.7.0 placement); four fixes: chunked `IN` lists, clear inside the rebuild transaction, min-gap-0 grid guard, first-step start-day capacity (rule 6) |
| Latch | Implemented | `app/queue_audit.py:_maybe_fallback`, `_repair_pending`, `_repair_failed`, `recent_legacy_wins`, `record_mode_switch`; threshold `QUICKLY_QUEUE_AUDIT_FALLBACK_WINS` |
| Rolling horizon | Implemented | `app/queue_logic.py:queue_horizon_days`, `extend_queue_horizon`, `_horizon_end_for_mode`; job `queue_horizon_extend` every 24 h in `app/main.py` |
| Atomic global rebuild | Implemented | `app/routers/schedule.py:_recalculate_all_campaigns_inner` |
| Incident telemetry | Implemented | `app/models.py:QueueIncident`; `app/telemetry_rollup.py:queue_audit_stats`; `"queue"` in `app/telemetry.py:PAYLOAD_KEYS` |
| Schedule/Settings UI | Implemented | `frontend/src/pages/Schedule.jsx` engine notice; `frontend/src/pages/Settings.jsx` "Scheduling engine (temporary)" section |
| Scoped campaign recalculation | Implemented | `app/queue_logic.py:recalculate_campaign` (v2) / `app/queue_classic.py:recalculate_campaign_classic` (legacy); handler `app/durable_jobs.py:_handle_recalculate_campaign` dispatches by `app.queue_mode.get_mode` |

Open items are listed under [Open work](#open-work).

### Environment variables read by code

| Variable | Default | Read in |
|---|---|---|
| `QUICKLY_QUEUE_HORIZON_DAYS` | 45 | `app/queue_logic.py:queue_horizon_days` |
| `QUICKLY_QUEUE_AUDIT_MODE` | `shadow` | `app/queue_audit.py:audit_mode` |
| `QUICKLY_QUEUE_AUDIT_INTERVAL_SECONDS` | 43200 (twice a day, clamped 60–604800) | `app/queue_audit.py:_interval_seconds` |
| `QUICKLY_QUEUE_AUDIT_HORIZON_DAYS` | 0 (derive from scheduler mode) | `app/queue_audit.py:_horizon_days` |
| `QUICKLY_QUEUE_AUDIT_HALF_INBOX_DAYS` | 3 | `app/queue_audit.py:_half_inbox_days` |
| `QUICKLY_QUEUE_AUDIT_STALE_REBUILD_HOURS` | 48 | `app/queue_audit.py:_stale_rebuild_hours` |
| `QUICKLY_QUEUE_AUDIT_PAST_GRACE_MINUTES` | 30 | `app/queue_audit.py:_past_grace_minutes` |
| `QUICKLY_QUEUE_AUDIT_EMERGENCY_COOLDOWN_MINUTES` | 30 | `app/queue_audit.py:_repair_cooldown_minutes` |
| `QUICKLY_QUEUE_AUDIT_REPAIR_GRACE_MINUTES` | 15 | `app/queue_audit.py:_repair_grace_minutes` |
| `QUICKLY_QUEUE_AUDIT_FALLBACK_WINS` | 3 | `app/queue_audit.py:_fallback_wins` |
| `QUICKLY_QUEUE_AUDIT_FALLBACK_WINDOW_DAYS` | 7 | `app/queue_audit.py:_fallback_window_days` |
| `QUICKLY_QUEUE_AUDIT_EFFICIENCY_MIN_ENROLLMENTS` | 1000 | `app/queue_audit.py:_efficiency_min_enrollments` |
| `QUICKLY_QUEUE_AUDIT_EFFICIENCY_MIN_UTILIZATION` | 50 | `app/queue_audit.py:_efficiency_min_utilization` |
| `QUICKLY_QUEUE_AUDIT_EFFICIENCY_WINDOW_DAYS` | 7 | `app/queue_audit.py:_efficiency_window_days` |
| `QUICKLY_LEGACY_SCHEDULER` | 1 | `app/queue_mode.py:LEGACY_AVAILABLE` |
| `QUICKLY_MAX_CONCURRENT_SENDS` | 8 | `app/jobs.py:SEND_DISPATCH_CONCURRENCY` |

## Global rebuild

`app/routers/schedule.py:_recalculate_all_campaigns_inner` deletes and rebuilds inside one transaction:

1. `DELETE FROM queue_slot` and the placement writes share the transaction; the commit follows placement, and `recalculate_all_campaigns` rolls back on any exception. Readers keep seeing the previous queue until that commit.
2. Enrollment and slot reads use keyset/`IN` chunks (`app/queue_logic.py:IN_CLAUSE_CHUNK_SIZE` = 1000, `RECALC_CHUNK_SIZE` = 500), so no parameter list spans all enrollments.
3. Placement runs through the same functions as scoped recalculation (`recalculate_queue_after_sequence_change_for_leads`, `recalculate_queue_round_robin`); there is no second oracle.
4. A retry starts from the rolled-back state; the `recalculate_global` job in `app/durable_jobs.py` owns retry and lease handling.

Verification:

- `tests/test_queue_scale_guard.py` on PostgreSQL: **3 passed** — rebuild over 35,000 enrollments (past the 32,767 bind-parameter limit), a 0.5 s sampler never sees an empty queue, and an injected placement failure keeps the previous slots.
- The full 120,000-enrollment case is gated by `QUICKLY_RUN_120K=1` and run **on demand, not routinely**: **3 passed in 242 s** — 120,000 enrollments rebuilt, 0.5 s sampler never saw an empty queue, injected failure kept the prior slots.

## Rolling horizon

v2 materializes slots only inside `[today, today + QUICKLY_QUEUE_HORIZON_DAYS]`. Legacy mode does not use this engine at all: it runs `app/queue_classic.rebuild_classic`, the shipped v2.7.0 rebuild, which materializes every step and keeps the old per-lead loop.

- `app/queue_logic.py:queue_horizon_days` reads the window size (default 45); values below 1 clamp to 1 and there is no upper clamp.
- `app/queue_logic.py:_horizon_end_for_mode` supplies the persistence bound to every placement call; `_preseed_window_end` bounds slot reads to the same window.
- `app/queue_logic.py:extend_queue_horizon` tops up enrollments whose next step falls inside the window: keyset chunks, idempotent (steps already materialized are untouched), and it calls `reserve_slots_for_lead`, so extension uses the placement oracle rather than a second engine.
- The durable `queue_horizon_extend` job runs every 24 h (`app/main.py`); handler `app/durable_jobs.py:_handle_queue_horizon_extend`.
- Horizon is a storage bound. Rule 3 (issue #24, 365 business days) and the placement search are unchanged; `MAX_PLACEMENT_BUSINESS_DAYS` in `app/queue_logic.py` still decides when a step is skipped.
- `tests/test_queue_logic.py:test_extend_queue_horizon_topup_and_idempotent` pins the top-up; `tests/test_queue_classic.py` pins the classic engine (chunked, atomic, parity).

## Audit checks

`app/queue_audit.py:run_audit` compares stored slots against the rules without loading lead content. Each check adds a count to the report; a violated audit also captures a bounded structural snapshot. Codes are the `REASON_CODES` tuple; `CRITICAL_CODES` select the ones reported at `critical` severity.

| Code | Check | Rule |
|---|---|---|
| `slot_non_sending_day` | Slot date is not a campaign sending day | 1 |
| `slot_outside_hours` | Slot time outside campaign sending hours | 2 |
| `slot_in_past` | Slot date older than the current time − `QUICKLY_QUEUE_AUDIT_PAST_GRACE_MINUTES` | — |
| `slot_inbox_unassigned` | Slot inbox is not linked to the campaign | 4 |
| `slot_inbox_paused` | Slot inbox is paused | 8 |
| `slot_campaign_paused` | Slot campaign is paused | 8 |
| `over_capacity` | Inbox-day count above `compute_effective_daily_limit` | 5 |
| `min_gap_violation` | Consecutive inbox slots closer than `wait_minutes_between` | 5 |
| `duplicate_slot` | One enrollment/step key holds more than one slot | 9 |
| `missing_next_step` | Eligible enrollment has no slot for its next step while campaign capacity exists inside the window | 3, 6 |
| `half_inbox_underuse` | Assigned inbox has zero load for `QUICKLY_QUEUE_AUDIT_HALF_INBOX_DAYS` while its campaign has waiting demand and another inbox is saturated | 6 |
| `slot_beyond_horizon` | Slot date beyond the engine horizon | — |
| `idle_capacity_with_demand` | Next-window capacity utilization below `QUICKLY_QUEUE_AUDIT_EFFICIENCY_MIN_UTILIZATION` while enrollments wait, and only when eligible volume is at least `QUICKLY_QUEUE_AUDIT_EFFICIENCY_MIN_ENROLLMENTS` | 6 (efficiency) |
| `global_rebuild_stale` | No successful global rebuild finish within `QUICKLY_QUEUE_AUDIT_STALE_REBUILD_HOURS` | — |
| `global_rebuild_failed` | A `recalculate_global` job failed within 24 h | — |
| `queue_audit_error` | The audit raised; recorded with `severity=critical` | — |
| `mode_switched_to_legacy` | Info event from `record_mode_switch`, not a violation | — |

Bounded queries: `MAX_SLOT_SCAN`, `MAX_ELIGIBLE`, `MAX_CAMPAIGNS`, `MAX_INBOXES`, `MAX_LINKS`, `MAX_SAMPLE` and the snapshot limits cap every scan. A truncated slot scan disables the checks that need every slot (`missing_next_step`, `half_inbox_underuse`), so a partial view cannot invent a violation. The audit does not call `smoke_test/validate_scheduled_emails.py`; that validator is fixture-oriented and not incremental.

### Audit result shape

Structural only. No email, name, domain, campaign name, inbox address, subject, body or free-text error.

```json
{
  "ok": false,
  "violated": true,
  "severity": "critical",
  "total": 2,
  "violations": {"missing_next_step": 2},
  "codes": ["missing_next_step"],
  "truncated": false,
  "generated_at": "2026-11-29T21:40:00Z"
}
```

`run_audit` writes counters to the `queue_audit_state` setting (`last_run_at`, `last_result`, a bounded day ring of runs/violations/repairs/`by_code`) through `_record_audit_state`. Snapshots come from `build_snapshot`: install-salted hashes of campaign/lead/inbox ids, day buckets, sequence index, position, counts and a 5-row sample. They land in `QueueIncident.before_snapshot` / `after_snapshot`.

## Repair flow

1. `app/main.py` schedules the durable `queue_audit` job at `app/queue_audit.py:AUDIT_INTERVAL_SECONDS`; `enqueue_audit_job` fails open, so a scheduler tick never raises.
2. `handle_audit_job` runs the audit and records state. A violated audit upserts one open `QueueIncident` per violation-code set (`_upsert_incident`), then prunes (`_prune_incidents`: 30-day retention, at most 500 rows).
3. `audit_mode()` is `repair` only when `QUICKLY_QUEUE_AUDIT_MODE=repair`; the default is `shadow`, which records and reports but never acts.
4. In v2 with `repair`, and at most once per `QUICKLY_QUEUE_AUDIT_EMERGENCY_COOLDOWN_MINUTES` (default 30), `_trial_legacy_rebuild` runs the **classic** rebuild (`app/queue_classic.rebuild_classic(commit=False)`) inside one transaction, audits the result in that same transaction, and keeps it only when `_health_score` improves. A rejected trial rolls back; readers never see it.
5. The health score is lexicographic and lower is better: `(rule violations, unscheduled due demand, -slots placed in the window)`. A tie is not an improvement, so a healthy queue is never rebuilt.
6. Every accepted trial appends a timestamp to `queue_audit_legacy_wins` (bounded, windowed by `QUICKLY_QUEUE_AUDIT_FALLBACK_WINDOW_DAYS`).
7. In `shadow`, no trial runs; the incident is still recorded.
8. In `legacy`, the audit reports but never trials and never latches (`mode != MODE_V2`).
9. The first clean audit resolves every open incident (`_resolve_open_incidents`) and stores the after-snapshot.

Constraints:

- The trial is synchronous and atomic: no queued rebuild, no clear-then-rebuild window, no second rebuild when the result is rejected.
- The audit never mutates queue rows outside that trial transaction.
- Trials are skipped while any `recalculate_global` or `recalculate_campaign` job is queued or running, and for `QUICKLY_QUEUE_AUDIT_REPAIR_GRACE_MINUTES` after the last finished rebuild (`_repair_pending`): the queue is legitimately mid-change.

## Latch and thresholds

A latch is persisted state: `queue_audit_legacy_latched=1` plus the mode setting.

| Trigger | Threshold | Source |
|---|---|---|
| Legacy trials that beat the current score | `QUICKLY_QUEUE_AUDIT_FALLBACK_WINS` (default 3) within `..._FALLBACK_WINDOW_DAYS` (default 7) | `app/queue_audit.py:recent_legacy_wins`, `_maybe_fallback` |
| Failed `recalculate_global` in the last 24 h with no later success (and after the last manual clear) | 1 | `app/queue_audit.py:_repair_failed` |

Incidents alone never latch. The window is rolling: wins older than `QUICKLY_QUEUE_AUDIT_FALLBACK_WINDOW_DAYS` drop out, so a month-old win cannot trigger a switch. The latch applies only in v2 and only when `LEGACY_AVAILABLE` is true.

Latch behaviour:

- `set_mode(session, MODE_LEGACY)` writes `scheduler_mode=legacy`; `queue_audit_legacy_latched=1` records the latch.
- `record_mode_switch` writes an info `QueueIncident` with `reason_codes=["mode_switched_to_legacy"]` and `details.trigger` (`legacy_better` or `repair_failed`), `details.legacy_wins`, the winning `trial` scores and the incident's reason codes.
- No code path unlatches automatically. An operator clears it with `POST /api/system-health/queue-mode {"mode": "v2"}` (`set_queue_mode` clears `queue_audit_legacy_latched` and writes `queue_audit_latch_cleared_at`).
- When `LEGACY_AVAILABLE` is false, the latch is skipped and `/api/system-health` reports `legacy_available: false`; the misconfiguration stays operator-visible.

## Telemetry

Incidents travel in the existing anonymous telemetry payload (`app/telemetry.py:build_payload`, allowed by `PAYLOAD_KEYS`). Telemetry stays opt-out and fail-open; with telemetry off nothing is sent.

`app/telemetry_rollup.py:queue_audit_stats` fills the `queue` block:

```json
{
  "mode": "v2",
  "audit": {
    "runs": 144,
    "violations": 2,
    "repairs": 1,
    "last_audit_at": "2026-11-29T21:40:00Z",
    "last_result": "violations",
    "by_code": {"over_capacity": 2}
  },
  "unresolved_incidents": 1,
  "incidents": [
    {
      "created_at": "2026-11-29T21:45:00Z",
      "severity": "critical",
      "reason_codes": ["over_capacity"],
      "resolved": false,
      "mode": "v2",
      "before": {
        "generated_at": "2026-11-29T21:45:00Z",
        "counts": {"campaigns": 3, "inboxes": 2, "slots": 41230, "campaign_leads": 32011},
        "campaigns": [{"campaign_hash": "9f2c1a7b3e50", "sending_days": [0,1,2,3,4], "sending_hours_start": "09:00", "sending_hours_end": "17:00", "timezone": "Africa/Cairo", "priority": 0, "paused": false, "wait_minutes_between": 5, "custom_sequence_mode": "wait_for_all", "stop_on_reply": true, "match_lead_provider": false, "add_unsubscribe_header": true, "step_waits": [0,3,10], "status_counts": {"active": 28000, "replied": 1000}, "interest_counts": {"interested": 400}, "sending_paused_count": 0, "inbox_count": 2}],
        "inboxes": [{"inbox_hash": "51ab0cd9e7f2", "provider": "gmail", "paused": false, "capacity": 50, "effective_capacity_today": 50, "min_gap_minutes": 5, "max_jitter_seconds": 0, "ramp_up_enabled": false, "ramp_up_start": 0, "ramp_up_step_size": 0, "ramp_up_period_days": 0, "ramp_up_age_days": null, "used_by_day_bucket": {"today": 12, "d1": 50}}],
        "slots": {"total": 41230, "scanned": 5000, "by_day_bucket": {"today": 120, "d1": 800}, "by_sequence_index": {"0": 300, "1": 120}, "duplicates": 0, "missing_next_step": 0},
        "queue": {"mode": "v2", "horizon_days": 45, "audit_truncated": false, "repair_pending": false, "global_recalc_age_hours": 3.4, "durable_backlog": 2, "eligible_enrollments": 28000, "lead_providers": {"google": 21000, "outlook": 7000}},
        "sample": [{"lead_hash": "7d1e...", "campaign_hash": "9f2c...", "sequence_index": 1, "inbox_hash": "51ab...", "day_offset": 1, "position": 12, "status": "active", "interest": "interested"}]
      },
      "after": null
    }
  ],
  "mode_switched": [{"at": "2026-11-29T22:10:00Z", "from": "v2", "to": "legacy"}]
}
```

Failed background jobs travel in the same payload as `errors` (`app/telemetry_rollup.py:error_counts`), which the hub stores in `instance_error`:

```json
"errors": [{"type": "InterfaceError", "count": 1, "last_seen": "2026-11-29T22:41:06Z"}]
```

Only the exception class name is sent, matched by `^[A-Z][A-Za-z0-9_.]{0,120}: `; the message is dropped because it can contain SQL and lead data. `app/durable_jobs.py:_execute_job` prefixes the class name so a failure like the 32,767-parameter rebuild is countable in the field.

Bounds and allowlists:

- At most 5 incidents; the first 2 carry the compacted snapshot (`SNAPSHOT_INCIDENT_LIMIT`), truncated to 8 campaigns, 8 inboxes and 5 samples, with every field whitelisted in `app/telemetry_rollup.py:SNAPSHOT_*_FIELDS`. `mode_switched` keeps 5 entries.
- `reason_codes` are filtered against `app/queue_audit.py:REASON_CODES` and capped at 8; `by_code` is capped at 16.
- The daily heartbeat carries `queue_mode` and `queue_incidents` (`app/telemetry_rollup.py:heartbeat_stats`).
- `tests/test_telemetry.py` asserts the payload key set, the queue key set, the reason-code allowlist and the absence of snapshot contents in the flat incident view; `tests/test_queue_failsafe_guard.py:test_telemetry_queue_section_allowlist_and_privacy` covers the structural sample.

Forbidden fields: lead or user identifiers, emails, names, domains, campaign or inbox names, subjects, bodies, error strings, SQL, hostnames, IPs, file paths, free text.

## Rollout plan

The rollout is the open part of this work: no cohort/canary run is recorded here.

| Stage | Configuration | Exit gate |
|---|---|---|
| 0 — dark (default) | `QUICKLY_QUEUE_AUDIT_MODE=shadow`, v2 scheduler, classic fallback available | Audit runs at the configured interval with zero repair actions |
| 1 — shadow | Same, one release cycle | 7 days of shadow audits; false-positive rate known |
| 2 — canary/cohort | Selected installs set `QUICKLY_QUEUE_AUDIT_MODE=repair` and `QUICKLY_QUEUE_HORIZON_DAYS=45` | Two weeks without a latch; queue gate green on each install |
| 3 — default | `repair` and the 45-day horizon for new installs, then existing installs | Same gates on the default cohort; no empty-queue incident |
| 4 — remove legacy | Execute the removal checklist | Two releases with zero latches; v2-only rebuild verified past 32,767 enrollments |

Cohort selection is by explicit environment value per install; there is no central cohort service.

## Open work

- **Canary rollout** — stages 1–4 above; no field data recorded.
- **Field tuning** — the defaults (`FALLBACK_WINS` 3, `EFFICIENCY_MIN_ENROLLMENTS` 1000, `EFFICIENCY_MIN_UTILIZATION` 50, `EMERGENCY_COOLDOWN_MINUTES` 30, `HALF_INBOX_DAYS` 3, `STALE_REBUILD_HOURS` 48, horizon 45) are untuned against production traffic. Healthy-state simulations live in `tests/test_queue_audit_false_positives.py`.
- **Hub-side queue telemetry** — the receiver's handling of the `queue` block and incident dedupe is outside this tree.
- **Slot-for-slot parity record** — classic vs v2 on one fixture is asserted by key sets in `tests/test_queue_classic.py`, not stored as an artifact.
- **Legacy removal** — checklist below.

## Removal checklist

Legacy mode and the latch are temporary. Remove every item below together; leaving one creates a hidden branch.

- [ ] Flag: `QUICKLY_LEGACY_SCHEDULER` read in `app/queue_mode.py:LEGACY_AVAILABLE`.
- [ ] Env vars in `.env.example`: `QUICKLY_LEGACY_SCHEDULER`, `QUICKLY_QUEUE_AUDIT_MODE`, `QUICKLY_QUEUE_AUDIT_INTERVAL_SECONDS`, `QUICKLY_QUEUE_HORIZON_DAYS` (delete each only when its replacement is permanent; keep the audit interval if the audit stays).
- [ ] Setting keys: `scheduler_mode` (`app/queue_mode.py:SETTING_KEY`), `queue_audit_legacy_latched`, `queue_audit_latch_cleared_at`, `queue_audit_last_repair_at` (`app/app_settings.py`).
- [ ] Code: `app/queue_mode.py`; legacy branch of `app/routers/schedule.py:recalculate_all_campaigns`; the `MODE_V2`/`MODE_LEGACY` branches in `app/queue_audit.py:handle_audit_job`, `_maybe_fallback`, `_horizon_days`; `_scheduler_mode`/`_mode_is_legacy` in `app/queue_logic.py`.
- [ ] UI: `POST /api/system-health/queue-mode` (`app/routers/system_health.py:set_queue_mode`) and the engine controls in `frontend/src/pages/Settings.jsx` and `frontend/src/pages/Schedule.jsx`.
- [ ] Model/table: `QueueIncident` in `app/models.py` and its `queue_incident` table, once incidents are not needed.
- [ ] Telemetry: the `queue` key in `app/telemetry.py:PAYLOAD_KEYS`, `queue_mode`/`queue_incidents` in the heartbeat, `app/telemetry_rollup.py:queue_audit_stats` and `_compact_snapshot`, and the allowlist assertions in `tests/test_telemetry.py`.
- [ ] Tests: delete `tests/test_queue_classic.py` with the classic modules; keep the horizon and audit cases in `tests/test_queue_logic.py`, `tests/test_queue_audit.py`, `tests/test_queue_failsafe.py`, `tests/test_queue_failsafe_guard.py`, `tests/test_queue_scale_guard.py`.
- [ ] Docs: this file's legacy and rollout sections, the fail-safe section of `QUEUE_RULES.md`, the round-2 section of `SCALE_PLAN.md`, `.env.example`. Delete rather than tombstone.

## Operator runbook

### An incident means

- `critical` severity (`duplicate_slot`, `over_capacity`, `missing_next_step`, `slot_inbox_unassigned`, `global_rebuild_failed`, `queue_audit_error`): sends are at risk or the audit itself failed.
- `warning`: a rule violation the rebuild repairs (`slot_non_sending_day`, `slot_outside_hours`, `slot_in_past`, `slot_inbox_paused`, `slot_campaign_paused`, `min_gap_violation`, `half_inbox_underuse`, `slot_beyond_horizon`, `global_rebuild_stale`).
- `mode_switched_to_legacy`: an info event from the latch.

### Inspect

1. `GET /api/system-health` — the `queue` block (`mode`, `last_audit_at`, `unresolved_incidents`, `last_incident`, `legacy_available`) and the `durable_jobs` block (`app/routers/system_health.py`).
2. `GET /api/system-health?refresh=true` bypasses the 15 s cache.
3. Audit counters: the `queue_audit_state` setting; incidents: `SELECT id, created_at, severity, reason_codes, mode, resolved FROM queue_incident ORDER BY id DESC LIMIT 20;`.
4. Slot counts: `SELECT count(*) FROM queue_slot;` and eligible enrollments via `app/campaign_lead_status.py:campaign_lead_schedule_eligibility_clause`.

### Switch to legacy

```bash
curl -s -X POST "$BASE_URL/api/system-health/queue-mode" \
  -H "Authorization: Bearer $TOKEN" -H "Content-Type: application/json" \
  -d '{"mode": "legacy"}'
```

The route requires admin, rejects `legacy` with HTTP 409 when `QUICKLY_LEGACY_SCHEDULER` is off, and records the switch through `record_mode_switch`.

Then enqueue one rebuild (`POST /api/schedule/recalculate-all`) and watch `/api/system-health` until the job completes and the slot count is non-zero.

### Recover from a latch

1. Keep legacy mode.
2. Confirm the failed codes are clear: `unresolved_incidents` is 0 and the latest audit reports no violations.
3. Switch back with `{"mode": "v2"}`; the route clears `queue_audit_legacy_latched` and writes `queue_audit_latch_cleared_at`.
4. Keep `QUICKLY_QUEUE_AUDIT_MODE=shadow` for one cycle before restoring `repair`.

### Switch modes safely

- `shadow` → `repair`: after a clean shadow period; repairs are deduplicated and cooled down.
- `repair` → `shadow`: during an investigation; audits keep recording and incidents keep accumulating toward the latch.
- Any mode → legacy: the latch path or the operator route. Keep `QUICKLY_LEGACY_SCHEDULER` enabled while the queue is empty.
- Horizon: changing `QUICKLY_QUEUE_HORIZON_DAYS` never deletes existing slots; the next extension or rebuild materializes the new tail. Legacy mode ignores it.
