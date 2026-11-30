"""Short-lived decrypted dumps for two-step restore (preview → confirm → execute)."""
from __future__ import annotations

import json
import logging
import os
import re
import secrets
import time
from pathlib import Path

log = logging.getLogger("quickly.backup_restore_staging")

TOKEN_TTL_SEC = 15 * 60
_STAGING_SUBDIR = "quickly-restore-staging"
UPLOAD_CHUNK = 1024 * 1024
# ``secrets.token_urlsafe(32)`` output; nothing else may reach the filesystem.
_TOKEN_RE = re.compile(r"^[A-Za-z0-9_-]{20,128}$")


def _staging_root() -> Path:
    base = os.getenv("QUICKLY_RESTORE_STAGING_DIR", "").strip()
    if base:
        root = Path(base)
    else:
        root = Path(os.environ.get("TMPDIR", "/tmp"))
    d = (root / _STAGING_SUBDIR).resolve()
    d.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(d, 0o700)
    except OSError:
        pass
    return d


def _meta_path(token: str) -> Path:
    return _staging_root() / f"{token}.json"


def stage_decrypted_dump_file(source: str | Path, *, kind: str) -> tuple[str, int]:
    """Move an already-materialised dump file into staging; return (token, ttl)."""
    import shutil

    root = _staging_root()
    token = secrets.token_urlsafe(32)
    dump_path = root / f"{token}.dump"
    try:
        try:
            os.replace(source, dump_path)
        except OSError:
            shutil.move(str(source), str(dump_path))
    except OSError:
        dump_path.unlink(missing_ok=True)
        raise
    try:
        os.chmod(dump_path, 0o600)
    except OSError:
        pass
    meta = {
        "path": str(dump_path),
        "created": time.time(),
        "kind": kind,
    }
    mp = _meta_path(token)
    mp.write_text(json.dumps(meta), encoding="utf-8")
    try:
        os.chmod(mp, 0o600)
    except OSError:
        pass
    return token, TOKEN_TTL_SEC


def consume_staged_dump(token: str, *, expected_kind: str) -> Path | None:
    """Atomically claim a staged dump if the token is valid and the kind matches.

    The meta file is renamed first, so two concurrent execute requests can never
    both restore the same upload.  Caller deletes the returned dump file.
    """
    if not _TOKEN_RE.fullmatch(token or ""):
        return None
    mp = _meta_path(token)
    # Ends in ``.json`` so purge_expired_staging() also reaps abandoned claims.
    claim = _staging_root() / f"{token}.claim.json"
    try:
        os.replace(mp, claim)
    except OSError:
        return None
    try:
        meta = json.loads(claim.read_text(encoding="utf-8"))
        created = float(meta.get("created", 0))
    except (OSError, ValueError, TypeError):
        claim.unlink(missing_ok=True)
        return None
    if meta.get("kind") != expected_kind:
        # Not this endpoint's token: put it back unclaimed.
        try:
            os.replace(claim, mp)
        except OSError:
            claim.unlink(missing_ok=True)
        return None
    path_str = meta.get("path")
    if time.time() - created > TOKEN_TTL_SEC:
        claim.unlink(missing_ok=True)
        if isinstance(path_str, (str, Path)):
            Path(path_str).unlink(missing_ok=True)
        return None
    if not path_str or not isinstance(path_str, str):
        claim.unlink(missing_ok=True)
        return None
    p = Path(path_str)
    if not p.is_file():
        claim.unlink(missing_ok=True)
        return None
    try:
        claim.unlink()
    except OSError:
        pass
    return p


def delete_staged_dump(path: Path) -> None:
    try:
        path.unlink(missing_ok=True)
    except OSError as e:
        log.warning("Could not remove staged restore file %s: %s", path, e)


def _cleanup_token(token: str, path_str: object | None) -> None:
    _meta_path(token).unlink(missing_ok=True)
    if isinstance(path_str, (str, Path)):
        Path(path_str).unlink(missing_ok=True)


def purge_expired_staging() -> None:
    """Remove expired meta + dump files, plus orphan dumps (best-effort)."""
    root = _staging_root()
    now = time.time()
    live: set[Path] = set()
    for p in root.glob("*.json"):
        try:
            meta = json.loads(p.read_text(encoding="utf-8"))
            created = float(meta.get("created", 0))
        except (OSError, ValueError, TypeError):
            # Unreadable meta can never be consumed; drop it and its dump.
            _cleanup_token(p.stem, root / f"{p.stem}.dump")
            continue
        if now - created <= TOKEN_TTL_SEC:
            path_str = meta.get("path")
            if isinstance(path_str, str):
                live.add(Path(path_str))
            continue
        _cleanup_token(p.stem, meta.get("path"))
    # Crash between moving the dump and writing its meta leaves an unreferenced
    # .dump that no token can consume; remove it after the normal TTL.
    for d in root.glob("*.dump"):
        if d in live:
            continue
        try:
            if now - d.stat().st_mtime > TOKEN_TTL_SEC:
                d.unlink(missing_ok=True)
        except OSError:
            continue


async def spool_upload(file, path: Path) -> int:
    """Copy a FastAPI ``UploadFile`` to *path* in chunks; return bytes written.

    Uploads spool to disk before any parsing so a multi-gigabyte backup never
    becomes a single in-memory bytes object.
    """
    size = 0
    with open(path, "wb") as out:
        while True:
            chunk = await file.read(UPLOAD_CHUNK)
            if not chunk:
                break
            size += len(chunk)
            out.write(chunk)
    return size
