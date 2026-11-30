"""Streaming backup paths: pg_dump to file, local copy, staging, package round-trip."""
from __future__ import annotations

import json
import os
import subprocess
import time

import pytest

from app.backup_pg import (
    BackupToolError,
    BackupUnsupportedError,
    pg_dump_custom_to_path,
    pg_restore_replace,
    validate_custom_format_dump_file,
    write_local_backup_file,
)
from app.backup_restore_staging import (
    TOKEN_TTL_SEC,
    consume_staged_dump,
    purge_expired_staging,
    stage_decrypted_dump_file,
)

POSTGRES_URL = "postgresql+asyncpg://user:pass@localhost/db"


class _Proc:
    def __init__(self, returncode: int = 0, stderr: bytes = b"") -> None:
        self.returncode = returncode
        self.stderr = stderr


def test_pg_dump_custom_to_path_streams_stdout(tmp_path, monkeypatch):
    target = tmp_path / "dump.pgdmp"
    payload = b"PGDMP" + b"\x00" * 4096

    def fake_run(cmd, stdout=None, stderr=None, timeout=None):
        assert cmd[0] == "pg_dump"
        stdout.write(payload)
        return _Proc(0)

    monkeypatch.setattr("app.backup_pg.subprocess.run", fake_run)
    pg_dump_custom_to_path(POSTGRES_URL, target)
    assert target.read_bytes() == payload


def test_pg_dump_custom_to_path_raises_on_failure(tmp_path, monkeypatch):
    target = tmp_path / "dump.pgdmp"

    def fake_run(cmd, stdout=None, stderr=None, timeout=None):
        return _Proc(2, b"connection refused")

    monkeypatch.setattr("app.backup_pg.subprocess.run", fake_run)
    with pytest.raises(BackupToolError, match="connection refused"):
        pg_dump_custom_to_path(POSTGRES_URL, target)
    assert not target.exists()


def test_pg_dump_timeout_is_typed_and_removes_partial(tmp_path, monkeypatch):
    target = tmp_path / "dump.pgdmp"

    def fake_run(cmd, stdout=None, stderr=None, timeout=None):
        stdout.write(b"PGDMPpartial")
        raise subprocess.TimeoutExpired(cmd, 1)

    monkeypatch.setattr("app.backup_pg.subprocess.run", fake_run)
    with pytest.raises(BackupToolError, match="pg_dump could not run"):
        pg_dump_custom_to_path(POSTGRES_URL, target)
    assert not target.exists()


def test_pg_dump_missing_binary_is_typed(tmp_path, monkeypatch):
    def fake_run(*args, **kwargs):
        raise FileNotFoundError("pg_dump")

    monkeypatch.setattr("app.backup_pg.subprocess.run", fake_run)
    with pytest.raises(BackupToolError, match="pg_dump could not run"):
        pg_dump_custom_to_path(POSTGRES_URL, tmp_path / "dump.pgdmp")


def test_pg_restore_failure_is_typed(tmp_path, monkeypatch):
    def fake_run(*args, **kwargs):
        raise subprocess.TimeoutExpired("pg_restore", 1)

    monkeypatch.setattr("app.backup_pg.subprocess.run", fake_run)
    with pytest.raises(BackupToolError, match="pg_restore could not run"):
        pg_restore_replace(POSTGRES_URL, tmp_path / "dump.pgdmp")


def test_validate_dump_missing_binary_is_typed(tmp_path, monkeypatch):
    def fake_run(*args, **kwargs):
        raise FileNotFoundError("pg_restore")

    monkeypatch.setattr("app.backup_pg.subprocess.run", fake_run)
    with pytest.raises(BackupToolError, match="pg_restore could not run"):
        validate_custom_format_dump_file(tmp_path / "dump.pgdmp")


def test_pg_dump_custom_to_path_rejects_non_postgres(tmp_path):
    with pytest.raises(BackupUnsupportedError):
        pg_dump_custom_to_path("sqlite+aiosqlite:///x.db", tmp_path / "d")


def test_write_local_backup_file_copies_and_prunes(tmp_path, monkeypatch):
    monkeypatch.setenv("QUICKLY_LOCAL_DISK_BACKUPS", "1")
    monkeypatch.chdir(tmp_path)
    src = tmp_path / "src.qbk"
    src.write_bytes(b"QUICKLYBK")
    out = write_local_backup_file(src, user_relative_path="backups")
    assert out is not None and out.read_bytes() == b"QUICKLYBK"
    assert out.parent == tmp_path / "backups"


def test_write_local_backup_file_disabled(tmp_path, monkeypatch):
    monkeypatch.delenv("QUICKLY_LOCAL_DISK_BACKUPS", raising=False)
    src = tmp_path / "src.qbk"
    src.write_bytes(b"x")
    assert write_local_backup_file(src, user_relative_path="backups") is None


# ---------------------------------------------------------------------------
# Restore staging: token shape, kind, expiry, cleanup
# ---------------------------------------------------------------------------


@pytest.fixture
def staging_root(tmp_path, monkeypatch):
    monkeypatch.setenv("QUICKLY_RESTORE_STAGING_DIR", str(tmp_path))
    return tmp_path / "quickly-restore-staging"


def _stage(tmp_path, kind: str = "admin"):
    src = tmp_path / "source.dump"
    src.write_bytes(b"PGDMPstaged")
    return stage_decrypted_dump_file(src, kind=kind)


def test_consume_rejects_token_path_traversal(tmp_path, staging_root):
    outside = tmp_path / "secret.json"
    outside.write_text(
        json.dumps({"kind": "admin", "created": time.time(), "path": str(tmp_path)}),
        encoding="utf-8",
    )
    assert consume_staged_dump("../secret", expected_kind="admin") is None
    assert outside.exists()


def test_staged_token_kind_mismatch_and_single_use(tmp_path, staging_root):
    token, _ttl = _stage(tmp_path, kind="admin")
    assert consume_staged_dump(token, expected_kind="restore-setup") is None
    path = consume_staged_dump(token, expected_kind="admin")
    assert path is not None and path.read_bytes() == b"PGDMPstaged"
    path.unlink()
    assert consume_staged_dump(token, expected_kind="admin") is None


def test_staged_token_is_single_use_under_concurrency(tmp_path, staging_root):
    from concurrent.futures import ThreadPoolExecutor

    token, _ttl = _stage(tmp_path)
    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(
            pool.map(
                lambda _i: consume_staged_dump(token, expected_kind="admin"),
                range(8),
            )
        )
    winners = [p for p in results if p is not None]
    assert len(winners) == 1
    winners[0].unlink()
    assert not list(staging_root.glob("*.json"))


def test_staged_token_expiry_deletes_dump(tmp_path, staging_root):
    token, _ttl = _stage(tmp_path)
    meta_path = staging_root / f"{token}.json"
    meta = json.loads(meta_path.read_text(encoding="utf-8"))
    meta["created"] = time.time() - TOKEN_TTL_SEC - 1
    meta_path.write_text(json.dumps(meta), encoding="utf-8")
    assert consume_staged_dump(token, expected_kind="admin") is None
    assert not (staging_root / f"{token}.dump").exists()
    assert not meta_path.exists()


def test_purge_removes_orphan_and_broken_meta(tmp_path, staging_root):
    staging_root.mkdir(parents=True, exist_ok=True)
    old = time.time() - TOKEN_TTL_SEC - 5
    orphan = staging_root / "orphan.dump"
    orphan.write_bytes(b"x")
    os.utime(orphan, (old, old))
    fresh_orphan = staging_root / "fresh.dump"
    fresh_orphan.write_bytes(b"y")
    broken = staging_root / "broken.json"
    broken.write_text("{not json", encoding="utf-8")
    broken_dump = staging_root / "broken.dump"
    broken_dump.write_bytes(b"z")
    token, _ttl = _stage(tmp_path)

    purge_expired_staging()

    assert not orphan.exists()
    assert fresh_orphan.exists()  # not past TTL yet
    assert not broken.exists() and not broken_dump.exists()
    assert (staging_root / f"{token}.dump").exists()
    assert (staging_root / f"{token}.json").exists()


@pytest.mark.asyncio
async def test_download_backup_cleans_temp_on_unexpected_error(tmp_path, monkeypatch):
    from app.routers import backup as backup_router

    dirs = []

    def fake_mkdtemp(prefix=""):
        d = tmp_path / f"tmp{len(dirs)}"
        d.mkdir()
        dirs.append(d)
        return str(d)

    async def fake_cfg(db):
        return {"backup_encryption_password": "", "backup_encryption_hint": ""}

    async def boom(url, path):
        raise RuntimeError("unexpected")

    monkeypatch.setattr(backup_router.tempfile, "mkdtemp", fake_mkdtemp)
    monkeypatch.setattr(backup_router, "get_backup_config", fake_cfg)
    monkeypatch.setattr(backup_router, "dump_to_path_to_thread", boom)

    with pytest.raises(RuntimeError, match="unexpected"):
        await backup_router.download_backup(
            body=backup_router.BackupDownloadBody(), db=None, _admin=None
        )
    assert len(dirs) == 1 and not dirs[0].exists()
