#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")/.."

PYTHON="${PYTHON:-.venv/bin/python}"

"$PYTHON" -m pytest \
  tests/test_queue_logic.py \
  tests/test_queue_contract.py \
  tests/test_campaign_recalc.py \
  tests/test_durable_jobs.py \
  tests/test_queue_recalc_contention.py \
  tests/test_bulk_reservation.py \
  tests/test_slot_scan_job.py \
  tests/test_send_day_range.py \
  tests/test_send_auth_failure.py \
  tests/test_custom_sequence_mode_e2e.py \
  -q

if [[ "${QUICKLY_ALLOW_DESTRUCTIVE_QUEUE_SMOKE:-0}" != "1" ]]; then
  echo "Queue pytest passed."
  echo "Destructive smoke skipped; set QUICKLY_ALLOW_DESTRUCTIVE_QUEUE_SMOKE=1 on an isolated database to run it."
  exit 0
fi

# The smoke flow assumes a live backend already created the schema.  On a
# throwaway database, create the tables first; create_all is idempotent.
"$PYTHON" - <<'PY'
import asyncio

from app.database import Base, engine
import app.models  # noqa: F401  (register tables)


async def main() -> None:
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    await engine.dispose()


asyncio.run(main())
PY

"$PYTHON" smoke_test/run_full_test_flow.py
