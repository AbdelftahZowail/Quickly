"""Quickly .qbk backup wrapper format (streaming file codec)."""
from __future__ import annotations

import base64
import struct

import pytest

import app.backup_package as backup_package
from app.backup_package import (
    BackupPackageError,
    MIN_PASSWORD_LEN,
    build_manifest_dict,
    mask_email_for_preview,
    pack_backup_to_file,
    read_backup_metadata_file,
    read_password_hint_file,
    unpack_backup_file,
)

DUMP = b"PGDMP" + bytes(range(64))


def _sample_manifest() -> dict:
    return build_manifest_dict(
        lead_count=3,
        inbox_count=1,
        campaign_count=2,
        user_count=1,
        admin_emails=["alice@example.com", "bob@test.org"],
        encrypted=False,
    )


def _pack(tmp_path, *, encrypt: bool, password: str | None = None, hint: str = ""):
    dump_file = tmp_path / "dump.pgdmp"
    dump_file.write_bytes(DUMP)
    qbk = tmp_path / "backup.qbk"
    pack_backup_to_file(
        _sample_manifest(), dump_file, qbk, encrypt=encrypt, password=password, password_hint=hint
    )
    return qbk


# .qbk files produced by the pre-streaming (v2.7.0) byte codec.  They must stay
# readable: users upgrade the server but keep old backups.
OLD_PLAIN_QBK = base64.b64decode(
    "UVVJQ0tMWUJLAgAAAAAJY29kZSB3b3JkAAAAzXsiYWRtaW5fZW1haWxzIjpbImFsaWNlQGV4YW1wbGUuY29t"
    "Il0sImFwcF92ZXJzaW9uIjoiMi43LjAiLCJiYWNrZWRfdXBfYXQiOiIyMDI2LTAxLTAyVDAzOjA0OjA1"
    "KzAwOjAwIiwiY2FtcGFpZ25fY291bnQiOjMsImVuY3J5cHRlZCI6ZmFsc2UsImZvcm1hdF92ZXJzaW9u"
    "IjoyLCJpbmJveF9jb3VudCI6MiwibGVhZF9jb3VudCI6NywidXNlcl9jb3VudCI6MX1QR0RNUAABAgME"
    "BQYHCAkKCwwNDg8QERITFBUWFxgZGhscHR4fICEiIyQlJicoKSorLC0uLzAxMjM0NTY3ODk6Ozw9Pj8="
)
OLD_ENCRYPTED_QBK = base64.b64decode(
    "UVVJQ0tMWUJLAgEAAAAJY29kZSB3b3JkAAAAzHsiYWRtaW5fZW1haWxzIjpbImEqKiplQGV4YW1wbGUu"
    "Y29tIl0sImFwcF92ZXJzaW9uIjoiMi43LjAiLCJiYWNrZWRfdXBfYXQiOiIyMDI2LTAxLTAyVDAzOjA0"
    "OjA1KzAwOjAwIiwiY2FtcGFpZ25fY291bnQiOjMsImVuY3J5cHRlZCI6dHJ1ZSwiZm9ybWF0X3ZlcnNp"
    "b24iOjIsImluYm94X2NvdW50IjoyLCJsZWFkX2NvdW50Ijo3LCJ1c2VyX2NvdW50IjoxfRytyIzWLy9H"
    "3jcKu63vqdQjsKE0MX+7znH97Sx9OQww/yjm3jze7FP91xoVvoBqfYXse5eowGnFjiClHrP0+Nt/9s9N"
    "miTagFCTythrgXYhP2FBDPpXvL/SRuzPX2tOSVIAXdSRRD/cM8S2WH8eBm2pPxiHKjje0rh2uonM+kK"
    "XfXnIEFniZMEJVp30VYPVyROBvzKzvEp8iSbQTG9HMbV03EHu+os5AQORtTglu50Fv8hFWA7bfAwwmM1"
    "BuwWcpSkl5o4Z2P9Lb94dHglcakPDpT/KtY7tITM1wHHSoZ9zXsZZLHHnpx4jnfRK/53WkvOcoqg0btV"
    "+eZX19CpuNgzyXB219PfSIVsqEHCziPTtDX6l8muV2CXJs0qOpK5fBBkKuFMNxLe3tTtcr6w6ZroWlZUs"
    "EnJicjh/jUiJrIAB8g=="
)


def test_mask_email_for_preview():
    assert "@" in mask_email_for_preview("alice@example.com")
    assert "alice" not in mask_email_for_preview("alice@example.com")
    assert mask_email_for_preview("no-at") == "***"


def test_pack_unpack_plain_roundtrip(tmp_path):
    qbk = _pack(tmp_path, encrypt=False, hint="not secret")
    assert read_password_hint_file(qbk) == "not secret"
    meta, enc, hint = read_backup_metadata_file(qbk)
    assert enc is False and hint == "not secret"
    assert meta["lead_count"] == 3
    assert meta["admin_emails"] == ["alice@example.com", "bob@test.org"]

    out = tmp_path / "out.pgdmp"
    manifest = unpack_backup_file(qbk, out)
    assert manifest["lead_count"] == 3
    assert out.read_bytes() == DUMP


def test_pack_unpack_encrypted_roundtrip_and_metadata(tmp_path):
    pw = "a" * MIN_PASSWORD_LEN
    qbk = _pack(tmp_path, encrypt=True, password=pw, hint="hint")
    assert read_password_hint_file(qbk) == "hint"
    meta, enc, hint = read_backup_metadata_file(qbk)
    assert enc is True and hint == "hint"
    assert meta["lead_count"] == 3
    assert "alice" not in "".join(meta["admin_emails"]).lower()

    with pytest.raises(BackupPackageError):
        unpack_backup_file(qbk, tmp_path / "none.pgdmp", password=None)
    with pytest.raises(BackupPackageError):
        unpack_backup_file(qbk, tmp_path / "wrong.pgdmp", password="wrong" * 5)
    assert not (tmp_path / "wrong.pgdmp").exists()

    out = tmp_path / "out.pgdmp"
    manifest = unpack_backup_file(qbk, out, password=pw)
    assert manifest["encrypted"] is True
    assert manifest["admin_emails"] == ["alice@example.com", "bob@test.org"]
    assert out.read_bytes() == DUMP


def test_rejects_non_quickly_file(tmp_path):
    bad = tmp_path / "bad.qbk"
    bad.write_bytes(b"PGDMP" + b"x" * 40)
    with pytest.raises(BackupPackageError, match="Not a Quickly backup"):
        read_backup_metadata_file(bad)
    with pytest.raises(BackupPackageError, match="Not a Quickly backup"):
        unpack_backup_file(bad, tmp_path / "out")


def test_rejects_legacy_magic(tmp_path):
    legacy = tmp_path / "legacy.qbk"
    legacy.write_bytes(b"QUICKLYBK\x01" + b"\x00" * 40)
    with pytest.raises(BackupPackageError, match="older file format"):
        read_backup_metadata_file(legacy)
    with pytest.raises(BackupPackageError, match="older file format"):
        unpack_backup_file(legacy, tmp_path / "out")


def test_plain_metadata_rejects_missing_dump(tmp_path):
    manifest = b'{"format_version":2,"encrypted":false,"lead_count":1}'
    raw = (
        backup_package.MAGIC
        + bytes([backup_package.FLAG_PLAIN])
        + struct.pack(">I", 0)
        + struct.pack(">I", len(manifest))
        + manifest
        + b"NOTPG"
    )
    path = tmp_path / "bad.qbk"
    path.write_bytes(raw)
    with pytest.raises(BackupPackageError, match="custom-format dump"):
        read_backup_metadata_file(path)


def _plain_qbk(manifest: bytes, dump: bytes, declared_len: int | None = None) -> bytes:
    return (
        backup_package.MAGIC
        + bytes([backup_package.FLAG_PLAIN])
        + struct.pack(">I", 0)
        + struct.pack(">I", len(manifest) if declared_len is None else declared_len)
        + manifest
        + dump
    )


@pytest.mark.parametrize("kind", ["bad_magic", "bad_json", "truncated"])
def test_corrupt_plain_input_leaves_no_dump(tmp_path, kind):
    if kind == "bad_magic":
        raw = _plain_qbk(b'{"format_version":2,"encrypted":false}', b"NOTPG" + b"x" * 32)
    elif kind == "bad_json":
        raw = _plain_qbk(b"{oops}", b"PGDMP" + b"x" * 32)
    else:
        raw = _plain_qbk(b'{"format_version":2}', b"", declared_len=100)
    path = tmp_path / "bad.qbk"
    path.write_bytes(raw)
    out = tmp_path / "out.pgdmp"
    with pytest.raises(BackupPackageError):
        unpack_backup_file(path, out)
    assert not out.exists()


@pytest.mark.parametrize("size", [0, 1, 15, 16, 17, 36, 37, 38, 111, 112, 113])
def test_chunk_boundaries_roundtrip(tmp_path, monkeypatch, size):
    """Exercise multi-chunk GCM streaming and the 16-byte tag split."""
    monkeypatch.setattr(backup_package, "CHUNK", 37)
    dump = b"PGDMP" + b"q" * size
    dump_file = tmp_path / "dump.pgdmp"
    dump_file.write_bytes(dump)
    for encrypt in (False, True):
        qbk = tmp_path / f"b{encrypt}.qbk"
        pack_backup_to_file(
            _sample_manifest(),
            dump_file,
            qbk,
            encrypt=encrypt,
            password="chunk-pass-1" if encrypt else None,
        )
        out = tmp_path / f"o{encrypt}.pgdmp"
        unpack_backup_file(qbk, out, password="chunk-pass-1" if encrypt else None)
        assert out.read_bytes() == dump


def test_old_release_plain_backup_still_readable(tmp_path):
    path = tmp_path / "old.qbk"
    path.write_bytes(OLD_PLAIN_QBK)
    meta, enc, hint = read_backup_metadata_file(path)
    assert enc is False and hint == "code word" and meta["lead_count"] == 7
    out = tmp_path / "old.pgdmp"
    unpack_backup_file(path, out)
    assert out.read_bytes() == DUMP


def test_old_release_encrypted_backup_still_readable(tmp_path):
    path = tmp_path / "old.qbk"
    path.write_bytes(OLD_ENCRYPTED_QBK)
    entry, enc, hint = read_backup_metadata_file(path)
    assert enc is True and hint == "code word"
    assert "alice" not in str(entry["admin_emails"])
    out = tmp_path / "old.pgdmp"
    manifest = unpack_backup_file(path, out, password="oldpass123")
    assert manifest["lead_count"] == 7
    assert out.read_bytes() == DUMP
