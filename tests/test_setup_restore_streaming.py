"""Setup-time restore streams uploads to disk; no whole-file bytes object."""
from __future__ import annotations

import pytest
from fastapi import HTTPException
from starlette.requests import Request

from app.backup_package import build_manifest_dict, pack_backup_to_file
from app.backup_restore_staging import consume_staged_dump
from app.routers import auth as auth_router


class _Upload:
    def __init__(self, data: bytes) -> None:
        self._data = data
        self._pos = 0

    async def read(self, size: int = -1) -> bytes:
        if self._pos >= len(self._data):
            return b""
        end = len(self._data) if size < 0 else self._pos + size
        chunk = self._data[self._pos : end]
        self._pos += len(chunk)
        return chunk


def _request() -> Request:
    return Request({"type": "http", "client": ("203.0.113.7", 5555), "headers": []})


@pytest.fixture(autouse=True)
def _staging(tmp_path, monkeypatch):
    monkeypatch.setenv("QUICKLY_RESTORE_STAGING_DIR", str(tmp_path / "restore"))
    monkeypatch.setattr(auth_router, "_require_setup_code", lambda code: None)
    monkeypatch.setattr(
        auth_router, "validate_custom_format_dump_file", lambda path: None
    )

    async def _not_complete(db):
        return False

    monkeypatch.setattr(auth_router, "is_setup_complete", _not_complete)

    class _Session:
        async def __aenter__(self):
            return None

        async def __aexit__(self, *exc):
            return False

    async def _manifest(db, encrypted=False):
        return {"lead_count": 0, "inbox_count": 0, "campaign_count": 0, "user_count": 0}

    monkeypatch.setattr(auth_router, "AsyncSessionLocal", _Session)
    monkeypatch.setattr(auth_router, "collect_backup_manifest", _manifest)
    yield


def _backup(tmp_path, password: str = "stream-pass-123") -> bytes:
    dump = b"PGDMP" + b"\x00" * 4096
    manifest = build_manifest_dict(
        lead_count=2,
        inbox_count=1,
        campaign_count=1,
        user_count=1,
        admin_emails=["admin@example.com"],
        encrypted=True,
    )
    dump_path = tmp_path / "src.dump"
    dump_path.write_bytes(dump)
    qbk = tmp_path / "src.qbk"
    pack_backup_to_file(
        manifest,
        dump_path,
        qbk,
        encrypt=True,
        password=password,
        password_hint="hint",
    )
    return qbk.read_bytes()


@pytest.mark.asyncio
async def test_setup_restore_metadata_reads_header_only(tmp_path):
    raw = _backup(tmp_path)
    result = await auth_router.restore_setup_metadata(
        request=_request(), file=_Upload(raw), setup_code="123456"
    )
    assert result["encrypted"] is True
    assert result["password_required"] is True
    assert result["password_hint"] == "hint"
    assert result["backup_preview"]["lead_count"] == 2
    assert "admin@example.com" not in str(result["backup_preview"])


@pytest.mark.asyncio
async def test_setup_restore_preview_stages_decrypted_dump(tmp_path):
    raw = _backup(tmp_path)
    result = await auth_router.restore_setup_preview(
        request=_request(),
        file=_Upload(raw),
        password="stream-pass-123",
        setup_code="123456",
    )
    assert result["backup"]["lead_count"] == 2

    path = consume_staged_dump(
        result["restore_token"], expected_kind=auth_router.STAGING_KIND_RESTORE_SETUP
    )
    assert path is not None
    assert path.read_bytes() == b"PGDMP" + b"\x00" * 4096


@pytest.mark.asyncio
async def test_setup_restore_preview_wrong_password_stages_nothing(tmp_path):
    raw = _backup(tmp_path)
    with pytest.raises(HTTPException) as exc_info:
        await auth_router.restore_setup_preview(
            request=_request(),
            file=_Upload(raw),
            password="wrong-password",
            setup_code="123456",
        )
    assert exc_info.value.status_code == 400
    staging = tmp_path / "restore" / "quickly-restore-staging"
    assert not list(staging.glob("*.dump"))
    assert not list(staging.glob("*.json"))
