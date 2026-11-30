"""Post-restore steps: schema/migrations and queue reconciliation."""
from __future__ import annotations

from pathlib import Path

from fastapi import BackgroundTasks

from app.backup_pg import restore_from_path_to_thread
from app.database import AsyncSessionLocal, engine, init_db, db_url
from app.settings_manager import reload_settings


async def reinitialize_after_restore(background_tasks: BackgroundTasks) -> None:
    """Run migrations and reload settings; schedule global queue recalculation."""
    await init_db()
    async with AsyncSessionLocal() as db:
        await reload_settings(db)

    from app.routers.schedule import enqueue_global_recalculate

    await enqueue_global_recalculate(background_tasks)


async def restore_database_from_path(dump_path: Path, background_tasks: BackgroundTasks) -> None:
    """Close the pool, pg_restore from a decrypted custom-format file, then migrate."""
    await engine.dispose()
    await restore_from_path_to_thread(db_url, dump_path)
    await reinitialize_after_restore(background_tasks)
