"""Authentication API routes: register, login, token refresh, API key management."""
from __future__ import annotations

import asyncio
import logging
import secrets
import shutil
import tempfile
from datetime import datetime, timedelta
from pathlib import Path

from fastapi import (
    APIRouter,
    BackgroundTasks,
    Depends,
    File,
    Form,
    HTTPException,
    Request,
    Response,
    UploadFile,
    status,
)
from pydantic import BaseModel, Field, field_validator
from sqlalchemy import select, func, or_
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth import (
    ACCESS_TOKEN_EXPIRE_MINUTES,
    create_access_token,
    create_refresh_token,
    decode_token,
    get_current_user,
    hash_api_key,
    hash_password,
    is_setup_complete,
    require_admin,
    verify_password,
)
from app.backup_manifest import collect_backup_manifest
from app.backup_package import (
    BackupPackageError,
    read_backup_metadata_file,
    read_password_hint_file,
    unpack_backup_file,
)
from app.backup_pg import (
    BackupToolError,
    BackupUnsupportedError,
    validate_custom_format_dump_file,
)
from app.backup_restore_ops import restore_database_from_path
from app.backup_restore_staging import (
    consume_staged_dump,
    delete_staged_dump,
    purge_expired_staging,
    spool_upload,
    stage_decrypted_dump_file,
)
from app.client_ip import client_ip_from_request
from app.database import AsyncSessionLocal, get_db
from app.login_rate_limit import (
    LOGIN_RATE_LIMIT_DETAIL,
    REGISTER_RATE_LIMIT_DETAIL,
    check_login,
    check_register,
    clear_login,
    clear_register,
    record_login_failure,
    record_register_failure,
)
from app.restore_preview_rate import allow_restore_preview
from app.models import APIKey, User
from app.settings_manager import settings
from app.setup_code import clear_setup_code, log_setup_code, verify_setup_code
from app.time import utcnow

log = logging.getLogger("quickly.auth.routes")

router = APIRouter(prefix="/api/auth", tags=["auth"])

# Shown to anyone who tries to claim the first admin (or restore) without the
# code that was printed in the server logs.  Deliberately does not reveal it.
SETUP_CODE_REQUIRED_DETAIL = "Invalid or missing setup code. Find it in the server logs."


def _require_setup_code(code: str | None) -> None:
    """Raise 403 unless *code* matches the active one-time setup code."""
    if not verify_setup_code(code):
        raise HTTPException(status_code=403, detail=SETUP_CODE_REQUIRED_DETAIL)


# ---------------------------------------------------------------------------
# Schemas
# ---------------------------------------------------------------------------

def _check_password_bytes(password: str) -> None:
    # bcrypt raises on longer input.
    if len(password.encode()) > 72:
        raise ValueError("Password must be at most 72 bytes")


class RegisterRequest(BaseModel):
    username: str = Field(min_length=3, max_length=150)
    email: str = Field(min_length=5, max_length=255)
    password: str = Field(min_length=8, max_length=128)
    # Required only for the first user; ignored for admin-created accounts.
    setup_code: str = ""

    @field_validator("username")
    @classmethod
    def username_alphanumeric(cls, v: str) -> str:
        if not v.replace("_", "").replace("-", "").isalnum():
            raise ValueError("Username must contain only letters, numbers, hyphens, and underscores")
        return v.lower()

    @field_validator("email")
    @classmethod
    def email_format(cls, v: str) -> str:
        if "@" not in v or "." not in v.split("@")[-1]:
            raise ValueError("Invalid email format")
        return v.lower()

    @field_validator("password")
    @classmethod
    def password_strength(cls, v: str) -> str:
        if len(v) < 8:
            raise ValueError("Password must be at least 8 characters")
        if not any(c.isupper() for c in v):
            raise ValueError("Password must contain at least one uppercase letter")
        if not any(c.islower() for c in v):
            raise ValueError("Password must contain at least one lowercase letter")
        if not any(c.isdigit() for c in v):
            raise ValueError("Password must contain at least one digit")
        _check_password_bytes(v)
        return v


class LoginRequest(BaseModel):
    username: str
    password: str


class ChangePasswordRequest(BaseModel):
    current_password: str
    new_password: str = Field(min_length=8, max_length=128)

    @field_validator("new_password")
    @classmethod
    def password_strength(cls, v: str) -> str:
        if not any(c.isupper() for c in v):
            raise ValueError("Password must contain at least one uppercase letter")
        if not any(c.islower() for c in v):
            raise ValueError("Password must contain at least one lowercase letter")
        if not any(c.isdigit() for c in v):
            raise ValueError("Password must contain at least one digit")
        _check_password_bytes(v)
        return v


class CreateAPIKeyRequest(BaseModel):
    name: str = Field(min_length=1, max_length=255)
    scopes: list[str] = []
    expires_in_days: int | None = None  # None = no expiry


class APIKeyResponse(BaseModel):
    id: int
    name: str
    prefix: str
    scopes: list[str]
    revoked: bool
    last_used_at: datetime | None
    expires_at: datetime | None
    created_at: datetime

    class Config:
        from_attributes = True


class TokenResponse(BaseModel):
    access_token: str
    token_type: str = "bearer"
    expires_in: int = ACCESS_TOKEN_EXPIRE_MINUTES * 60


class UserResponse(BaseModel):
    id: int
    username: str
    email: str
    role: str
    is_active: bool
    has_password: bool
    created_at: datetime

    class Config:
        from_attributes = True


# ---------------------------------------------------------------------------
# Setup check endpoint (publicly accessible)
# ---------------------------------------------------------------------------


@router.get("/setup-status")
async def setup_status(db: AsyncSession = Depends(get_db)):
    """Public setup state plus which login providers are configured."""
    done = await is_setup_complete(db)
    if not done:
        # Surface the code when the login page loads, even if startup logging
        # never ran (e.g. reloads, workers, or tests).
        log_setup_code()
    return {
        "setup_complete": done,
        "setup_code_required": not done,
        "auth_providers": {
            "google": bool(settings.google_client_id and settings.google_client_secret),
            "microsoft": bool(
                settings.office365_client_id and settings.office365_client_secret
            ),
        },
    }


class SetupCodeVerifyRequest(BaseModel):
    code: str = Field(default="", max_length=64)


@router.post("/setup-code/verify")
async def verify_setup_code_endpoint(
    body: SetupCodeVerifyRequest,
    request: Request,
    db: AsyncSession = Depends(get_db),
):
    """Check the printed setup code before revealing the first-run forms.

    The login page shows nothing but the code field until this succeeds. It
    only confirms the code; it creates no user and consumes nothing, so the
    real gates on ``/register``, OAuth authorize and the restore routes stay
    authoritative. Rate-limited with the registration bucket so the code
    cannot be brute-forced.
    """
    if await is_setup_complete(db):
        raise HTTPException(
            status_code=403,
            detail="Setup already complete. Sign in to continue.",
        )

    client_ip = client_ip_from_request(request)
    retry_after = check_register(client_ip)
    if retry_after is not None:
        raise HTTPException(
            status_code=429,
            detail=REGISTER_RATE_LIMIT_DETAIL,
            headers={"Retry-After": str(retry_after)},
        )

    if not verify_setup_code(body.code):
        record_register_failure(client_ip)
        raise HTTPException(status_code=403, detail=SETUP_CODE_REQUIRED_DETAIL)

    # A correct code earns a clean slate for the follow-up registration.
    clear_register(client_ip)
    return {"ok": True}


STAGING_KIND_RESTORE_SETUP = "restore-setup"


class RestoreSetupExecuteBody(BaseModel):
    restore_token: str = Field(..., min_length=10, max_length=256)
    setup_code: str = ""


@router.post("/restore-setup/metadata")
async def restore_setup_metadata(
    request: Request,
    file: UploadFile = File(...),
    setup_code: str = Form(""),
):
    """Backup summary from file only (no password); same rate limit as restore preview."""
    ip = client_ip_from_request(request) or "unknown"
    if not allow_restore_preview(ip):
        raise HTTPException(
            status_code=429,
            detail="Too many restore attempts. Try again later.",
        )
    async with AsyncSessionLocal() as db:
        if await is_setup_complete(db):
            raise HTTPException(
                status_code=403,
                detail="Setup already complete. Sign in and use Settings → Backup to restore.",
            )
    # Gate before touching the uploaded file.
    _require_setup_code(setup_code)
    tmp = Path(tempfile.mkdtemp(prefix="quickly-setup-meta-"))
    qbk_path = tmp / "upload.qbk"
    try:
        size = await spool_upload(file, qbk_path)
        if size < 32:
            raise HTTPException(status_code=400, detail="Invalid or empty backup file")
        try:
            backup_preview, encrypted, hint = read_backup_metadata_file(qbk_path)
        except BackupPackageError as e:
            raise HTTPException(status_code=400, detail=str(e)) from e
        async with AsyncSessionLocal() as db:
            current = await collect_backup_manifest(db, encrypted=False)
        return {
            "backup_preview": backup_preview,
            "encrypted": encrypted,
            "password_required": encrypted,
            "password_hint": hint or "",
            "current_database": current,
        }
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


@router.post("/restore-setup/preview")
async def restore_setup_preview(
    request: Request,
    file: UploadFile = File(...),
    password: str = Form(""),
    setup_code: str = Form(""),
):
    """Validate backup and return manifest + token; does not modify the database."""
    ip = client_ip_from_request(request) or "unknown"
    if not allow_restore_preview(ip):
        raise HTTPException(
            status_code=429,
            detail="Too many restore preview attempts. Try again later.",
        )
    async with AsyncSessionLocal() as db:
        if await is_setup_complete(db):
            raise HTTPException(
                status_code=403,
                detail="Setup already complete. Sign in and use Settings → Backup to restore.",
            )
    # Gate before touching the uploaded file.
    _require_setup_code(setup_code)
    tmp = Path(tempfile.mkdtemp(prefix="quickly-setup-restore-"))
    qbk_path = tmp / "upload.qbk"
    dump_path = tmp / "restore.dump"
    try:
        size = await spool_upload(file, qbk_path)
        if size < 32:
            raise HTTPException(status_code=400, detail="Invalid or empty backup file")
        purge_expired_staging()
        pw = (password or "").strip() or None
        try:
            manifest = unpack_backup_file(qbk_path, dump_path, password=pw)
        except BackupPackageError as e:
            raise HTTPException(status_code=400, detail=str(e)) from e
        try:
            await asyncio.to_thread(validate_custom_format_dump_file, dump_path)
        except BackupToolError as e:
            raise HTTPException(status_code=400, detail=str(e)) from e
        async with AsyncSessionLocal() as db:
            current = await collect_backup_manifest(db, encrypted=False)
        token, ttl = stage_decrypted_dump_file(
            dump_path, kind=STAGING_KIND_RESTORE_SETUP
        )
        hint = read_password_hint_file(qbk_path)
        return {
            "restore_token": token,
            "expires_in_seconds": ttl,
            "password_hint": hint or "",
            "backup": manifest,
            "current_database": current,
        }
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


@router.post("/restore-setup/execute")
async def restore_setup_execute(
    body: RestoreSetupExecuteBody,
    background_tasks: BackgroundTasks,
    response: Response,
):
    """Run restore after :func:`restore_setup_preview` returned a token."""
    async with AsyncSessionLocal() as db:
        if await is_setup_complete(db):
            raise HTTPException(
                status_code=403,
                detail="Setup already complete. Sign in and use Settings → Backup to restore.",
            )
    # Gate before consuming the staged restore token / invoking pg_restore.
    _require_setup_code(body.setup_code)
    path = consume_staged_dump(body.restore_token, expected_kind=STAGING_KIND_RESTORE_SETUP)
    if path is None:
        raise HTTPException(
            status_code=400,
            detail="Invalid or expired restore confirmation. Run preview again.",
        )
    try:
        await restore_database_from_path(path, background_tasks)
    except BackupUnsupportedError:
        raise HTTPException(status_code=501, detail="Restore requires PostgreSQL.")
    except BackupToolError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e
    finally:
        delete_staged_dump(path)
    clear_setup_code()
    log.warning("Database restored from backup during pre-setup flow")
    response.headers["X-Quickly-Reload"] = "1"
    return {"ok": True, "detail": "Database restored; you can sign in or create an admin account."}


# ---------------------------------------------------------------------------
# Registration & Login
# ---------------------------------------------------------------------------


@router.post("/register", response_model=UserResponse, status_code=201)
async def register(
    data: RegisterRequest,
    request: Request,
    db: AsyncSession = Depends(get_db),
):
    """Register a new user. The first user automatically becomes admin.
    Subsequent registrations are closed and require an admin to create accounts.
    """
    client_ip = client_ip_from_request(request)
    # Throttle setup-code guessing per IP before any lookup or code check.
    retry_after = check_register(client_ip)
    if retry_after is not None:
        raise HTTPException(
            status_code=429,
            detail=REGISTER_RATE_LIMIT_DETAIL,
            headers={"Retry-After": str(retry_after)},
        )

    setup_done = await is_setup_complete(db)
    if setup_done:
        raise HTTPException(
            status_code=403,
            detail="Registration closed. Contact an admin to create new accounts.",
        )

    # Proof of ownership: only whoever can read the server logs may create the
    # first admin.  Checked before any user row is created.
    try:
        _require_setup_code(data.setup_code)
    except HTTPException:
        record_register_failure(client_ip)
        raise

    # Check for existing username/email
    existing = await db.execute(
        select(User).where((User.username == data.username) | (User.email == data.email))
    )
    if existing.scalar_one_or_none():
        raise HTTPException(status_code=409, detail="Username or email already taken")

    user = User(
        username=data.username,
        email=data.email,
        password_hash=hash_password(data.password),
        role="admin",  # First user is always admin
        is_active=True,
    )
    db.add(user)
    await db.flush()
    # Setup is done: this code must not work again, even if env-provided.
    clear_setup_code()
    clear_register(client_ip)
    log.info("First user registered: %s (admin)", user.username)
    return user


@router.post("/login", response_model=TokenResponse)
async def login(
    data: LoginRequest,
    request: Request,
    response: Response,
    db: AsyncSession = Depends(get_db),
):
    """Authenticate with a username or email address and return JWT tokens."""
    identifier = (data.username or "").strip().lower()
    client_ip = client_ip_from_request(request)

    # Locked buckets are rejected before the credential check so a lock can
    # never confirm that a password was correct.
    retry_after = check_login(client_ip, identifier)
    if retry_after is not None:
        raise HTTPException(
            status_code=429,
            detail=LOGIN_RATE_LIMIT_DETAIL,
            headers={"Retry-After": str(retry_after)},
        )

    result = await db.execute(
        select(User).where(
            or_(
                func.lower(User.username) == identifier,
                func.lower(User.email) == identifier,
            )
        )
    )
    user = result.scalars().first()

    if not user or not verify_password(data.password, user.password_hash):
        # Count bad credentials against this IP and this account, then answer
        # with the same generic 401 whether or not the account exists.
        record_login_failure(client_ip, identifier)
        raise HTTPException(status_code=401, detail="Invalid credentials")

    if not user.is_active:
        raise HTTPException(status_code=403, detail="Account disabled")

    clear_login(client_ip, identifier)

    access_token = create_access_token(user.id, user.role)
    refresh_token = create_refresh_token(user.id, user.role)

    # Set httpOnly cookie for the refresh token scoped to the auth prefix
    response.set_cookie(
        key="refresh_token",
        value=refresh_token,
        httponly=True,
        secure=True,
        samesite="lax",
        max_age=7 * 24 * 60 * 60,  # 7 days
        path="/api/auth",
    )
    # Also set the access token as an httpOnly cookie so logged-in browsers
    # can reach API endpoints and top-level OAuth redirects (e.g. /oauth/google/authorize)
    # without needing a custom Authorization header. Path must be "/" so /oauth/* receives it.
    response.set_cookie(
        key="access_token",
        value=access_token,
        httponly=True,
        secure=True,
        samesite="lax",
        max_age=ACCESS_TOKEN_EXPIRE_MINUTES * 60,
        path="/",
    )

    return TokenResponse(access_token=access_token)


@router.post("/refresh", response_model=TokenResponse)
async def refresh_token(request: Request, response: Response, db: AsyncSession = Depends(get_db)):
    """Exchange a refresh token for a new access token."""
    token = request.cookies.get("refresh_token")
    if not token:
        raise HTTPException(status_code=401, detail="No refresh token")

    payload = decode_token(token)
    if payload.get("type") != "refresh":
        raise HTTPException(status_code=401, detail="Invalid token type")

    user_id = payload.get("sub")
    user = await db.get(User, int(user_id))
    if not user or not user.is_active:
        raise HTTPException(status_code=401, detail="User not found or disabled")

    # Issue new tokens (refresh token rotation)
    new_access = create_access_token(user.id, user.role)
    new_refresh = create_refresh_token(user.id, user.role)

    response.set_cookie(
        key="refresh_token",
        value=new_refresh,
        httponly=True,
        secure=True,
        samesite="lax",
        max_age=7 * 24 * 60 * 60,
        path="/api/auth",
    )
    # Rotate the access token cookie; clear legacy path="/api" so it cannot shadow the new one
    response.delete_cookie("access_token", path="/api")
    response.set_cookie(
        key="access_token",
        value=new_access,
        httponly=True,
        secure=True,
        samesite="lax",
        max_age=ACCESS_TOKEN_EXPIRE_MINUTES * 60,
        path="/",
    )

    return TokenResponse(access_token=new_access)


@router.post("/logout")
async def logout(response: Response):
    """Clear auth cookies (refresh + access; access may exist at legacy path /api)."""
    response.delete_cookie("refresh_token", path="/api/auth")
    response.delete_cookie("access_token", path="/")
    response.delete_cookie("access_token", path="/api")
    return {"detail": "Logged out"}


# ---------------------------------------------------------------------------
# Current user
# ---------------------------------------------------------------------------


@router.get("/me", response_model=UserResponse)
async def get_me(user=Depends(get_current_user)):
    """Get the currently authenticated user."""
    return user


@router.put("/change-password")
async def change_password(
    data: ChangePasswordRequest,
    user=Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Change the current user's password."""
    if not verify_password(data.current_password, user.password_hash):
        raise HTTPException(status_code=400, detail="Current password is incorrect")
    user.password_hash = hash_password(data.new_password)
    await db.flush()
    return {"detail": "Password changed"}


# ---------------------------------------------------------------------------
# User management (admin only)
# ---------------------------------------------------------------------------


@router.post("/users", response_model=UserResponse, status_code=201)
async def create_user(
    data: RegisterRequest,
    admin=Depends(require_admin),
    db: AsyncSession = Depends(get_db),
):
    """Admin creates a new user."""
    existing = await db.execute(
        select(User).where((User.username == data.username) | (User.email == data.email))
    )
    if existing.scalar_one_or_none():
        raise HTTPException(status_code=409, detail="Username or email already taken")

    user = User(
        username=data.username,
        email=data.email,
        password_hash=hash_password(data.password),
        role="user",
        is_active=True,
    )
    db.add(user)
    await db.flush()
    return user


@router.get("/users", response_model=list[UserResponse])
async def list_users(admin=Depends(require_admin), db: AsyncSession = Depends(get_db)):
    """List all users (admin only)."""
    result = await db.execute(select(User).order_by(User.id))
    return result.scalars().all()


# ---------------------------------------------------------------------------
# API Key management
# ---------------------------------------------------------------------------


@router.post("/api-keys")
async def create_api_key(
    data: CreateAPIKeyRequest,
    user=Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Create a new API key. The raw key is returned ONLY once."""
    raw_key = f"qk_{secrets.token_urlsafe(48)}"
    prefix = raw_key[:12]

    expires_at = None
    if data.expires_in_days:
        expires_at = utcnow() + timedelta(days=data.expires_in_days)

    api_key = APIKey(
        user_id=user.id,
        name=data.name,
        key_hash=hash_api_key(raw_key),
        prefix=prefix,
        scopes=data.scopes,
        expires_at=expires_at,
    )
    db.add(api_key)
    await db.flush()

    return {
        "id": api_key.id,
        "name": api_key.name,
        "key": raw_key,  # ONLY returned on creation
        "prefix": prefix,
        "scopes": data.scopes,
        "expires_at": expires_at.isoformat() if expires_at else None,
        "message": "Save this key now — it cannot be retrieved again.",
    }


@router.get("/api-keys", response_model=list[APIKeyResponse])
async def list_api_keys(user=Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    """List all API keys for the current user (hashes are never exposed)."""
    result = await db.execute(
        select(APIKey)
        .where(APIKey.user_id == user.id, APIKey.revoked == False)
        .order_by(APIKey.created_at.desc())
    )
    return result.scalars().all()


@router.delete("/api-keys/{key_id}")
async def revoke_api_key(
    key_id: int,
    user=Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Revoke an API key (soft delete)."""
    api_key = await db.get(APIKey, key_id)
    if not api_key or api_key.user_id != user.id:
        raise HTTPException(status_code=404, detail="API key not found")
    api_key.revoked = True
    await db.flush()
    return {"detail": "API key revoked"}
