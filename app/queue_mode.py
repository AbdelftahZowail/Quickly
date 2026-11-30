"""Scheduler mode switch: v2 scheduler or legacy correctness mode.

Legacy mode is a temporary safety net: it runs the shipped engine
(the v2.7.0 release) with chunked queries and an atomic swap, see ``app.queue_classic``.
It is removed once the v2 engine has field evidence.
"""
from __future__ import annotations

import os

from sqlalchemy.ext.asyncio import AsyncSession

from app.app_settings import get_setting, put_setting

MODE_V2 = "v2"
MODE_LEGACY = "legacy"
SETTING_KEY = "scheduler_mode"

LEGACY_AVAILABLE = os.getenv("QUICKLY_LEGACY_SCHEDULER", "1").strip().lower() in (
    "1",
    "true",
    "yes",
    "on",
)


async def get_mode(db: AsyncSession) -> str:
    raw = (await get_setting(db, SETTING_KEY) or "").strip().lower()
    return MODE_LEGACY if raw == MODE_LEGACY else MODE_V2


async def set_mode(db: AsyncSession, mode: str) -> str:
    value = MODE_LEGACY if mode == MODE_LEGACY else MODE_V2
    await put_setting(db, SETTING_KEY, value)
    return value
