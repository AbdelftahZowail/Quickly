"""Wrap pg_dump output using persisted backup encryption settings."""
from __future__ import annotations

import logging
from pathlib import Path

from app.backup_package import pack_backup_to_file

log = logging.getLogger("quickly.backup_delivery")


def wrap_pg_dump_path_for_backup_config(
    manifest: dict, dump_path: str | Path, cfg: dict, out_path: str | Path
) -> None:
    """Stream *dump_path* into the packaged backup at *out_path* using *cfg*."""
    hint = (cfg.get("backup_encryption_hint") or "").strip()
    want = bool(cfg.get("encrypt_backups"))
    pwd = (cfg.get("backup_encryption_password") or "").strip()
    encrypted = want and bool(pwd)
    if want and not pwd:
        log.warning(
            "Backup encryption is enabled but no password is configured; writing unencrypted .qbk"
        )
    pack_backup_to_file(
        manifest,
        dump_path,
        out_path,
        encrypt=encrypted,
        password=pwd if encrypted else None,
        password_hint=hint,
    )
