"""Tests for PUT /api/auth/change-password and the has_password flag on /me."""
from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from app import login_rate_limit as lrl
from app import setup_code
from app.auth import create_access_token
from app.models import User

SETUP_CODE_RAW = "TEST-CODE-1234"
OLD = "Password1"
NEW = "Different2"


@pytest.fixture
def client(engine, monkeypatch):
    from app import database as adb
    from app.main import app
    from app.routers import auth as auth_routes

    monkeypatch.setenv(setup_code.ENV_VAR, SETUP_CODE_RAW)
    monkeypatch.setattr(auth_routes, "AsyncSessionLocal", adb.AsyncSessionLocal)
    setup_code.reset_for_tests()
    lrl.reset_for_tests()
    yield TestClient(app)
    setup_code.reset_for_tests()
    lrl.reset_for_tests()


def _login(client, password):
    return client.post("/api/auth/login", json={"username": "admin", "password": password})


@pytest.fixture
def headers(client):
    resp = client.post(
        "/api/auth/register",
        json={
            "username": "admin",
            "email": "admin@example.com",
            "password": OLD,
            "setup_code": SETUP_CODE_RAW,
        },
    )
    assert resp.status_code == 201, resp.text
    return {"Authorization": f"Bearer {_login(client, OLD).json()['access_token']}"}


def _change(client, headers, current, new):
    return client.put(
        "/api/auth/change-password",
        json={"current_password": current, "new_password": new},
        headers=headers,
    )


def test_change_password_replaces_the_old_one(client, headers):
    assert _change(client, headers, OLD, NEW).status_code == 200
    assert _login(client, OLD).status_code == 401
    assert _login(client, NEW).status_code == 200


def test_wrong_current_password_is_rejected(client, headers):
    resp = _change(client, headers, "Wrong1234", NEW)
    assert resp.status_code == 400
    assert resp.json()["detail"] == "Current password is incorrect"
    assert _login(client, OLD).status_code == 200


@pytest.mark.parametrize("weak", ["Short1", "alllower1", "ALLUPPER1", "NoDigitsHere", "Aa1" + "x" * 70, "Aa1" + "é" * 35])
def test_weak_new_password_is_rejected(client, headers, weak):
    assert _change(client, headers, OLD, weak).status_code == 422
    assert _login(client, OLD).status_code == 200


def test_change_password_requires_login(client):
    assert _change(client, {}, OLD, NEW).status_code == 401


def test_me_reports_has_password(client, headers):
    assert client.get("/api/auth/me", headers=headers).json()["has_password"] is True


async def test_me_reports_no_password_for_oauth_user(client, session):
    user = User(
        username="oauth",
        email="oauth@example.com",
        password_hash=None,
        oauth_provider="google",
        oauth_sub="123",
        role="admin",
        is_active=True,
    )
    session.add(user)
    await session.commit()
    headers = {"Authorization": f"Bearer {create_access_token(user.id, user.role)}"}
    assert client.get("/api/auth/me", headers=headers).json()["has_password"] is False
