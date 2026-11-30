"""Quickly backup file format: manifest + pg_dump payload, optional AES-GCM encryption."""
from __future__ import annotations

import json
import os
import struct
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
from cryptography.hazmat.primitives.kdf.pbkdf2 import PBKDF2HMAC

CHUNK = 1024 * 1024

MAGIC = b"QUICKLYBK\x02"
LEGACY_MAGIC = b"QUICKLYBK\x01"
VERSION = 2

FLAG_PLAIN = 0
FLAG_ENCRYPTED = 1

MIN_PASSWORD_LEN = 8
MAX_HINT_LEN = 200
MAX_MANIFEST_JSON = 256 * 1024

_PBKDF2_ITERATIONS = 390_000
_SALT_LEN = 16
_NONCE_LEN = 12


class BackupPackageError(Exception):
    """Invalid backup file, wrong password, or corrupt payload."""


def _app_version() -> str:
    # The build-time release value is authoritative.  Prefer it over package
    # metadata so a stale/local package version cannot misreport an official
    # image (and so a ``v``-prefixed Git tag is normalized for the wire format).
    value = os.getenv("QUICKLY_VERSION", "").strip()
    if not value:
        # A source checkout is not a release build. Do not fall back to package
        # metadata (which may report a stale development version); telemetry
        # must remain disabled until QUICKLY_VERSION is explicitly injected.
        value = "unknown"
    value = value.strip()
    if value.startswith("v"):
        value = value[1:]
    return value


def mask_email_for_preview(email: str) -> str:
    """Mask local part for display before password unlock (anti-phishing)."""
    email = (email or "").strip()
    if not email or "@" not in email:
        return "***"
    local, _, domain = email.partition("@")
    domain = domain or "***"
    if len(local) <= 1:
        masked_local = "*"
    else:
        masked_local = f"{local[0]}***{local[-1]}"
    return f"{masked_local}@{domain}"


def build_preview_manifest(manifest: dict[str, Any]) -> dict[str, Any]:
    """Subset/sanitized manifest stored in plaintext before the ciphertext (encrypted backups)."""
    out = dict(manifest)
    emails = out.get("admin_emails")
    if isinstance(emails, list):
        out["admin_emails"] = [mask_email_for_preview(str(e)) for e in emails]
    return out


def build_manifest_dict(
    *,
    lead_count: int,
    inbox_count: int,
    campaign_count: int,
    user_count: int,
    admin_emails: list[str],
    encrypted: bool,
) -> dict[str, Any]:
    return {
        "format_version": VERSION,
        "app_version": _app_version(),
        "backed_up_at": datetime.now(timezone.utc).isoformat(),
        "encrypted": encrypted,
        "lead_count": lead_count,
        "inbox_count": inbox_count,
        "campaign_count": campaign_count,
        "user_count": user_count,
        "admin_emails": admin_emails,
    }


# ---------------------------------------------------------------------------
# File codec: stream a dump/package of any size without holding it in memory.
# This is the only pack/unpack implementation; .qbk bytes are format-stable.
# ---------------------------------------------------------------------------

def _derive_key(password: str, salt: bytes) -> bytes:
    return PBKDF2HMAC(
        algorithm=hashes.SHA256(),
        length=32,
        salt=salt,
        iterations=_PBKDF2_ITERATIONS,
    ).derive(password.encode("utf-8"))


def _read_file_header(f):
    """Return (flag, hint, preview, header_bytes) from an open backup file."""
    magic = f.read(len(MAGIC))
    if magic[: len(LEGACY_MAGIC)] == LEGACY_MAGIC:
        raise BackupPackageError(
            "This backup uses an older file format. Export a new .qbk from Settings → Backup "
            "on a current Quickly instance."
        )
    if magic != MAGIC:
        raise BackupPackageError(
            "Not a Quickly backup file (.qbk). Download a new backup from Settings → Backup."
        )
    header = bytearray(magic)
    flag_b = f.read(1)
    if not flag_b:
        raise BackupPackageError("Truncated backup header")
    flag = flag_b[0]
    header += flag_b
    hint_len_b = f.read(4)
    if len(hint_len_b) != 4:
        raise BackupPackageError("Truncated backup header")
    (hint_len,) = struct.unpack(">I", hint_len_b)
    if hint_len > MAX_HINT_LEN:
        raise BackupPackageError("Invalid backup header")
    hint_b = f.read(hint_len)
    if len(hint_b) != hint_len:
        raise BackupPackageError("Truncated backup header")
    header += hint_len_b + hint_b
    try:
        hint = hint_b.decode("utf-8")
    except UnicodeDecodeError as e:
        raise BackupPackageError("Invalid password hint encoding") from e

    preview = None
    if flag == FLAG_ENCRYPTED:
        prev_len_b = f.read(4)
        if len(prev_len_b) != 4:
            raise BackupPackageError("Truncated encrypted backup")
        (prev_len,) = struct.unpack(">I", prev_len_b)
        if prev_len > MAX_MANIFEST_JSON:
            raise BackupPackageError("Invalid preview length")
        preview_b = f.read(prev_len)
        if len(preview_b) != prev_len:
            raise BackupPackageError("Truncated encrypted backup")
        header += prev_len_b + preview_b
        try:
            preview = json.loads(preview_b.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as e:
            raise BackupPackageError("Invalid preview manifest") from e
        if not isinstance(preview, dict):
            raise BackupPackageError("Invalid preview manifest")
    return flag, hint, preview, bytes(header)


def _copy_chunks(src, dst) -> None:
    while True:
        chunk = src.read(CHUNK)
        if not chunk:
            return
        dst.write(chunk)


def _parse_manifest_json(raw_m: bytes) -> dict[str, Any]:
    try:
        manifest = json.loads(raw_m.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as e:
        raise BackupPackageError("Invalid manifest JSON") from e
    if not isinstance(manifest, dict):
        raise BackupPackageError("Invalid manifest")
    return manifest


def _split_inner_file(inner_path: Path, dump_path: Path) -> dict[str, Any]:
    """Validate the inner manifest/dump header, then stream the dump out."""
    with open(inner_path, "rb") as src:
        len_b = src.read(4)
        if len(len_b) != 4:
            raise BackupPackageError("Backup payload too small")
        (mlen,) = struct.unpack(">I", len_b)
        if mlen > MAX_MANIFEST_JSON:
            raise BackupPackageError("Invalid manifest length")
        raw_m = src.read(mlen)
        if len(raw_m) != mlen:
            raise BackupPackageError("Truncated manifest")
        # Validate everything before creating the output so a corrupt package
        # never leaves a half-written dump behind.
        if src.read(5) != b"PGDMP":
            raise BackupPackageError(
                "Backup does not contain a valid PostgreSQL custom-format dump"
            )
        manifest = _parse_manifest_json(raw_m)
        with open(dump_path, "wb") as out:
            out.write(b"PGDMP")
            _copy_chunks(src, out)
    return manifest


def pack_backup_to_file(
    manifest: dict[str, Any],
    dump_path: str | Path,
    out_path: str | Path,
    *,
    encrypt: bool,
    password: str | None = None,
    password_hint: str = "",
) -> None:
    """Stream a pg_dump file into a .qbk file."""
    manifest = dict(manifest)
    manifest["format_version"] = VERSION
    manifest["encrypted"] = encrypt
    dump_path = Path(dump_path)
    out_path = Path(out_path)
    with open(dump_path, "rb") as d:
        if d.read(5) != b"PGDMP":
            raise BackupPackageError("Internal error: expected pg_dump custom-format data")
    mj = json.dumps(manifest, separators=(",", ":"), sort_keys=True).encode("utf-8")
    if len(mj) > MAX_MANIFEST_JSON:
        raise BackupPackageError("Manifest too large")
    inner_prefix = struct.pack(">I", len(mj)) + mj

    hint = (password_hint or "").strip().encode("utf-8")
    if len(hint) > MAX_HINT_LEN:
        raise BackupPackageError(f"Password hint must be at most {MAX_HINT_LEN} characters")

    header = bytearray(MAGIC)
    if encrypt:
        if not password or len(password) < MIN_PASSWORD_LEN:
            raise BackupPackageError(f"Password must be at least {MIN_PASSWORD_LEN} characters")
        header.append(FLAG_ENCRYPTED)
        header.extend(struct.pack(">I", len(hint)))
        header.extend(hint)
        preview = build_preview_manifest(manifest)
        prev_bytes = json.dumps(preview, separators=(",", ":"), sort_keys=True).encode("utf-8")
        if len(prev_bytes) > MAX_MANIFEST_JSON:
            raise BackupPackageError("Preview manifest too large")
        header.extend(struct.pack(">I", len(prev_bytes)))
        header.extend(prev_bytes)
        salt = os.urandom(_SALT_LEN)
        nonce = os.urandom(_NONCE_LEN)
        encryptor = Cipher(algorithms.AES(_derive_key(password, salt)), modes.GCM(nonce)).encryptor()
        encryptor.authenticate_additional_data(bytes(header))
        with open(out_path, "wb") as out:
            out.write(header)
            out.write(salt)
            out.write(nonce)
            out.write(encryptor.update(inner_prefix))
            with open(dump_path, "rb") as d:
                while True:
                    chunk = d.read(CHUNK)
                    if not chunk:
                        break
                    out.write(encryptor.update(chunk))
            # GCM returns the authentication tag via .tag, not finalize().
            out.write(encryptor.finalize())
            out.write(encryptor.tag)
    else:
        header.append(FLAG_PLAIN)
        header.extend(struct.pack(">I", len(hint)))
        header.extend(hint)
        with open(out_path, "wb") as out:
            out.write(header)
            out.write(inner_prefix)
            with open(dump_path, "rb") as d:
                _copy_chunks(d, out)


def unpack_backup_file(
    qbk_path: str | Path, dump_path: str | Path, password: str | None = None
) -> dict[str, Any]:
    """Stream a .qbk file into its pg_dump payload; return the manifest."""
    qbk_path = Path(qbk_path)
    dump_path = Path(dump_path)
    with open(qbk_path, "rb") as f:
        flag, _hint, _preview, header = _read_file_header(f)
        if flag == FLAG_PLAIN:
            len_b = f.read(4)
            if len(len_b) != 4:
                raise BackupPackageError("Backup payload too small")
            (mlen,) = struct.unpack(">I", len_b)
            if mlen > MAX_MANIFEST_JSON:
                raise BackupPackageError("Invalid manifest length")
            raw_m = f.read(mlen)
            if len(raw_m) != mlen:
                raise BackupPackageError("Truncated manifest")
            # Validate everything before creating the output so corrupt input
            # never leaves a half-written dump behind.
            magic = f.read(5)
            if magic != b"PGDMP":
                raise BackupPackageError(
                    "Backup does not contain a valid PostgreSQL custom-format dump"
                )
            manifest = _parse_manifest_json(raw_m)
            with open(dump_path, "wb") as out:
                out.write(magic)
                _copy_chunks(f, out)
            return manifest

        if flag != FLAG_ENCRYPTED:
            raise BackupPackageError("Unknown backup format version")
        if not password:
            raise BackupPackageError("This backup is password-protected")
        salt = f.read(_SALT_LEN)
        nonce = f.read(_NONCE_LEN)
        if len(salt) != _SALT_LEN or len(nonce) != _NONCE_LEN:
            raise BackupPackageError("Truncated encrypted backup")
        decryptor = Cipher(algorithms.AES(_derive_key(password, salt)), modes.GCM(nonce)).decryptor()
        decryptor.authenticate_additional_data(header)
        inner_path = dump_path.with_suffix(dump_path.suffix + ".inner")
        tail = b""
        try:
            with open(inner_path, "wb") as inner:
                while True:
                    chunk = f.read(CHUNK)
                    if not chunk:
                        break
                    tail += chunk
                    if len(tail) > 16:
                        body, tail = tail[:-16], tail[-16:]
                        inner.write(decryptor.update(body))
                if len(tail) != 16:
                    raise BackupPackageError("Truncated ciphertext")
                try:
                    inner.write(decryptor.finalize_with_tag(tail))
                except Exception as e:
                    raise BackupPackageError("Wrong password or corrupted backup") from e
            return _split_inner_file(inner_path, dump_path)
        finally:
            try:
                inner_path.unlink(missing_ok=True)
            except OSError:
                pass


def read_backup_metadata_file(
    path: str | Path,
) -> tuple[dict[str, Any], bool, str]:
    """Header-only metadata read; never loads the dump."""
    with open(path, "rb") as f:
        flag, hint, preview, _header = _read_file_header(f)
        if flag == FLAG_ENCRYPTED:
            if preview is None:
                raise BackupPackageError("Invalid preview manifest")
            return preview, True, hint
        if flag != FLAG_PLAIN:
            raise BackupPackageError("Unknown backup format")
        len_b = f.read(4)
        if len(len_b) != 4:
            raise BackupPackageError("Truncated backup")
        (mlen,) = struct.unpack(">I", len_b)
        if mlen > MAX_MANIFEST_JSON:
            raise BackupPackageError("Invalid manifest length")
        raw_m = f.read(mlen)
        if len(raw_m) != mlen:
            raise BackupPackageError("Truncated manifest")
        # Preserve the old metadata contract: a plain .qbk is only valid when it
        # carries a PostgreSQL custom-format payload (still a header-only read).
        if f.read(5) != b"PGDMP":
            raise BackupPackageError(
                "Backup does not contain a valid PostgreSQL custom-format dump"
            )
        return _parse_manifest_json(raw_m), False, hint


def read_password_hint_file(path: str | Path) -> str | None:
    try:
        with open(path, "rb") as f:
            _flag, hint, _preview, _header = _read_file_header(f)
        return hint or None
    except (OSError, BackupPackageError):
        return None
