# Queue contract

Queue and send-path changes are isolated and must pass every queue check before they are accepted. If a queue change fails, skip that change; do not reshape the scheduling algorithm to make the test pass.

## Non-negotiable rules

1. **Correct day.** A slot is only on a campaign sending day in the campaign's timezone. It is never sent early.
2. **Correct window.** A slot never falls outside the campaign's sending hours.
3. **Correct order.** Steps go out in sequence order. Each follow-up respects its business-day wait. Issue #24 stays intact: when a step cannot be placed within 365 business days, skip that lead's remaining steps. In "Send ASAP" campaigns, an unsent personalized step whose email is not written holds back every step after it.
4. **One inbox per lead.** A lead in a campaign keeps the same inbox across sent and future steps. Only an active inbox assigned to that campaign is eligible; provider matching still applies.
5. **No capacity abuse.** Never exceed the inbox's effective daily limit (including ramp-up) or its minimum wait between sends.
6. **No wasted capacity.** If the ideal day has room, don't push the lead later. Only the next unsent step decides the start day; later steps find their own day. When capacity is full, move to the next valid day.
7. **Valid variants only.** A slot either uses default content or an enabled variant for that exact sequence step.
8. **Paused and terminal states.** Paused campaigns/inboxes and ineligible enrollments do not send. Their existing slots are either cleared or left safely retryable according to the existing behavior.
9. **No duplicates.** One enrollment has at most one pending slot per sequence step, and one step is not sent twice.
10. **Sensitive changes stay separate.** Queue-logic edits are reported separately from durable-job, UI or analytics work so they can be skipped without losing unrelated fixes.

## Fail-safe rules

The audit, repair and fallback layer in [QUEUE_FAILSAFE.md](QUEUE_FAILSAFE.md) is subordinate to rules 1–10. It may restore a violated invariant; it may not choose a different placement.

11. **Audit never reschedules.** An audit reports counts and may run the classic rebuild as a scored trial; the rebuild must produce the same slots a normal rebuild would. Audit code must not contain its own date, window, order, inbox or variant logic.
12. **Repair is a scored trial.** A repair runs the classic rebuild in one transaction and keeps it only when the queue health score improves (`app/queue_audit.py:_trial_legacy_rebuild`); a rejected trial rolls back, so the audit never leaves a worse queue behind.
13. **Legacy mode is the shipped engine.** `app/queue_mode.py` selects the mode; `legacy` runs `app/queue_classic.rebuild_classic` (the v2.7.0 code with chunked queries and an atomic swap) instead of the v2 scheduler. It is a temporary fallback with its own removal checklist.
14. **Rolling horizon is a storage bound, not a placement change.** v2 writes only slots inside `[today, today + app/queue_logic.py:queue_horizon_days()]` (default 45) and `extend_queue_horizon` tops up that window through `reserve_slots_for_lead`. Horizon bounds stored rows; the 365-business-day placement limit in `app/queue_logic.py` is unchanged.
15. **A latch must be visible.** An automatic switch to legacy writes `scheduler_mode` and `queue_audit_legacy_latched`, and records a `QueueIncident` with `mode_switched_to_legacy`; an operator switch records the same incident without setting the latch flag. Neither path silently disables sends or drops pending slots.

Status: rules 11–15 are implemented in `app/queue_audit.py`, `app/queue_mode.py` and `app/queue_logic.py`; the round-2 gates and the remaining open items are recorded in [SCALE_VERIFICATION.md](SCALE_VERIFICATION.md) §9.

## Required checks after any queue change

Run the queue gate:

```bash
smoke_test/run_queue_checks.sh
```

It runs the queue-focused pytest set. On an isolated test database, enable the full flow:

```bash
TEST_DATABASE_URL=postgresql+asyncpg://user:pass@host:port/db \
  QUICKLY_ALLOW_DESTRUCTIVE_QUEUE_SMOKE=1 smoke_test/run_queue_checks.sh
```

The full flow deletes test data and moves the persisted time offset. Never run it against dev or production unless the database is backed up and restoration is planned. On Postgres the same gate also runs `tests/test_queue_recalc_contention.py` (advisory-lock serialization, concurrent claim, lease reclaim); those tests skip on SQLite.

`tests/test_schedule_api.py` is excluded because its two unauthenticated `TestClient` cases fail on clean `HEAD` from the existing auth/lifespan harness, not from queue behavior.

Known baseline: the smoke flow reports `Schedule Validation` for `[TEST] Campaign ASAP`. The fixture's zero-day-wait placeholder step lands after a day the validator counts as full, and the same count reproduces on clean `HEAD`, so the flow prints it as `baseline` and fails only on any other error.

## Smoke validation authority

`smoke_test/validate_scheduled_emails.py` is the source of truth for:

- sending-day/spacing violations;
- unnecessary delays when the ideal inbox-day had capacity;
- inbox consistency per lead;
- daily inbox limits and send-rate gaps;
- jitter distribution.

Any new queue rule belongs in that validator or a focused pytest that reproduces the same invariant. A queue change is not complete until both the focused pytest list and the non-destructive validation pass.
