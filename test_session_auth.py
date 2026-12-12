"""Exercise product authentication against disposable databases."""

from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from hashlib import sha256
from threading import Event

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select, update
from sqlalchemy.orm import Session

from auth import sessions, web
from auth.models import RoleName, UserSession, utc_now
from auth.service import AccountService
from delivery_app import build_delivery_app
from main import create_incident_app, initialize_course_database, initialize_database
from system_sessions import SystemSessionRegistry, course_store_factory
from testing_database import disposable_engine

ORIGIN = "https://product.example"
COOKIE = "__Host-sec450_session"
PASSWORD = "synthetic account password"


@pytest.fixture
def product(tmp_path):
    with disposable_engine(tmp_path) as engine:
        initialize_database(engine)
        accounts = AccountService(engine)
        account = accounts.create_user(
            username="reviewer", email="reviewer@example.test",
            display_name="Synthetic Reviewer", password=PASSWORD,
        )
        accounts.assign_role(account.id, RoleName.REVIEWER, reason="Synthetic test")
        yield engine, accounts, account


def _login(client, identifier="reviewer", password=PASSWORD, *, origin=ORIGIN):
    return client.post(
        "/auth/login", headers={"Origin": origin},
        json={"identifier": identifier, "password": password},
    )


def _stored(engine, token):
    with Session(engine) as session:
        return session.scalar(select(UserSession).where(
            UserSession.token_hash == sha256(token.encode("ascii")).hexdigest(),
        ))


def test_login_cookie_session_rotation_and_logout(product):
    engine, _, account = product
    app = create_incident_app(engine, auth_origin=ORIGIN)
    with TestClient(app, base_url=ORIGIN) as client:
        anonymous = client.get("/auth/me")
        assert anonymous.status_code == 401 and anonymous.headers["Cache-Control"] == "no-store"
        first = _login(client, "  REVIEWER@Example.TEST ")
        assert first.status_code == 200
        payload = first.json()
        assert payload == {
            "id": str(account.id), "username": "reviewer", "display_name": "Synthetic Reviewer",
            "roles": ["REVIEWER"], "csrf_token": payload["csrf_token"],
        }
        cookie = first.headers["set-cookie"].lower()
        for attribute in ("httponly", "samesite=lax", "secure", "path=/", "max-age=28800"):
            assert attribute in cookie
        assert "domain=" not in cookie
        old_token = client.cookies[COOKIE]
        assert old_token not in first.text
        assert _stored(engine, old_token).token_hash != old_token
        assert client.get("/auth/me").json() == payload
        assert first.headers["Cache-Control"] == "no-store"

        replacement = _login(client)
        new_token = client.cookies[COOKIE]
        assert replacement.status_code == 200 and new_token != old_token
        assert _stored(engine, old_token).revoked_at is not None
        with TestClient(app, base_url=ORIGIN, cookies={COOKIE: old_token}) as stale:
            assert stale.get("/auth/me").status_code == 401

        stale_csrf = client.post("/auth/logout", headers={
            "Origin": ORIGIN, "X-CSRF-Token": payload["csrf_token"],
        })
        assert stale_csrf.status_code == 403
        logged_out = client.post("/auth/logout", headers={
            "Origin": ORIGIN, "X-CSRF-Token": replacement.json()["csrf_token"],
        })
        assert logged_out.status_code == 204
        assert logged_out.headers["Cache-Control"] == "no-store"
        assert "Max-Age=0" in logged_out.headers["Set-Cookie"]
        assert _stored(engine, new_token).revoked_at is not None
        assert client.get("/auth/me").status_code == 401
        with TestClient(app, base_url=ORIGIN, cookies={COOKIE: new_token}) as replay:
            assert replay.get("/auth/me").status_code == 401


def test_origin_csrf_and_request_validation(product):
    engine, _, _ = product
    with TestClient(create_incident_app(engine, auth_origin=ORIGIN), base_url=ORIGIN) as client:
        for origin in ("null", "https://elsewhere.example", ORIGIN + ".example"):
            assert _login(client, origin=origin).status_code == 403
        assert client.post("/auth/login", json={"identifier": "reviewer", "password": PASSWORD}).status_code == 403
        headers = {"Origin": ORIGIN, "Content-Type": "application/json"}
        invalid = client.post("/auth/login", headers=headers, content='{"password": "synthetic input"}')
        assert invalid.status_code == 400 and "synthetic input" not in invalid.text
        assert invalid.headers["Cache-Control"] == "no-store"
        assert client.post("/auth/login", headers=headers, content="a" * (16 * 1024 + 1)).status_code == 413
        assert client.post("/auth/login", headers={"Origin": ORIGIN}, data={"password": PASSWORD}).status_code == 415

        csrf = _login(client).json()["csrf_token"]
        assert client.post("/auth/logout", headers={"X-CSRF-Token": csrf}).status_code == 403
        assert client.post("/auth/logout", headers={"Origin": ORIGIN}).status_code == 403
        assert client.post("/auth/logout", headers=[
            ("Origin", ORIGIN), ("X-CSRF-Token", csrf), ("X-CSRF-Token", csrf),
        ]).status_code == 403
        assert client.get("/auth/me").status_code == 200


def test_uniform_login_failures_and_rate_limit(product, monkeypatch):
    engine, accounts, account = product
    accounts.update_password(account.id, PASSWORD, must_change_password=True)
    accounts.create_user(
        username="active", email="active@example.test", display_name="Synthetic Active", password=PASSWORD,
    )
    disabled = accounts.create_user(
        username="disabled", email="disabled@example.test", display_name="Synthetic Disabled", password=PASSWORD,
    )
    accounts.disable_user(disabled.id)
    monkeypatch.setattr(web, "_LOGIN_LIMIT", 4)
    with TestClient(create_incident_app(engine, auth_origin=ORIGIN), base_url=ORIGIN) as client:
        responses = [
            _login(client, "unknown"),
            _login(client, "reviewer"),
            _login(client, "active", "incorrect password"),
            _login(client, "disabled"),
        ]
        assert all(response.status_code == 401 and "set-cookie" not in response.headers for response in responses)
        assert len({response.text for response in responses}) == 1
        rejected = _login(client, "active")
        assert rejected.status_code == 429 and "Retry-After" in rejected.headers


def test_expiry_role_changes_and_account_revocation(product):
    engine, accounts, account = product
    with TestClient(create_incident_app(engine, auth_origin=ORIGIN), base_url=ORIGIN) as client:
        assert _login(client).status_code == 200
        token = client.cookies[COOKIE]
        now = utc_now()
        with Session(engine) as session, session.begin():
            session.execute(update(UserSession).where(UserSession.id == _stored(engine, token).id)
                            .values(created_at=now - timedelta(days=1), expires_at=now))
        assert client.get("/auth/me").status_code == 401
        assert _login(client).status_code == 200
        accounts.revoke_role(account.id, RoleName.REVIEWER, reason="Synthetic test")
        assert client.get("/auth/me").json()["roles"] == []
        accounts.disable_user(account.id)
        assert client.get("/auth/me").status_code == 401
        accounts.enable_user(account.id)
        assert client.get("/auth/me").status_code == 401
        assert _login(client).status_code == 200
        accounts.update_password(account.id, "new synthetic password")
        assert client.get("/auth/me").status_code == 401


def test_password_change_during_verification_cannot_create_a_session(product, monkeypatch):
    engine, accounts, account = product
    verified = Event()
    resume = Event()
    original = sessions.verify_password

    def paused_verification(*args):
        result = original(*args)
        verified.set()
        if not resume.wait(10):
            raise RuntimeError("Timed out waiting for the password change")
        return result

    monkeypatch.setattr(sessions, "verify_password", paused_verification)
    with ThreadPoolExecutor(max_workers=1) as executor:
        attempted = executor.submit(sessions.SessionService(engine).login, "reviewer", PASSWORD)
        try:
            assert verified.wait(10)
            accounts.update_password(account.id, "new synthetic password")
        finally:
            resume.set()
        assert attempted.result(timeout=10) is None
    with Session(engine) as session:
        assert session.scalar(select(UserSession.id)) is None


def test_delivery_auth_is_product_only_with_loopback_cookie(product, tmp_path):
    engine, _, _ = product
    origin = "http://127.0.0.1:8002"
    registry = SystemSessionRegistry(
        course_store_factory(temporary_root=tmp_path), initialize_course_database,
    )
    app = build_delivery_app(public_base_url=origin, local=True, database_engine=engine, registry=registry)
    with TestClient(app, base_url=origin) as client:
        assert client.post("/system/test/setup", json={"session_id": "auth", "setup": {}}).status_code == 201
        assert client.get("/system/auth/me").status_code == 404
        assert client.post("/tester/auth/login").status_code == 404
        assert client.get("/api/v1/incidents").status_code == 401
        assert client.get("/api/v1/incidents", headers={"X-Test-Session-Id": "auth"}).status_code == 401
        response = _login(client, origin=origin)
        assert response.status_code == 200
        assert "sec450_local_session=" in response.headers["set-cookie"]
        assert "secure" not in response.headers["set-cookie"].lower()
        assert client.get("/auth/me").status_code == 200
        assert client.get("/api/v1/incidents").status_code == 200
        assert client.post("/api/v1/test/reset", headers={"Origin": origin, "X-CSRF-Token": response.json()["csrf_token"]}).status_code == 403
        assert client.get("/system/api/v1/incidents", headers={"X-Test-Session-Id": "auth"}).status_code == 200


@pytest.mark.parametrize("origin", [
    "http://example.com", "https://user@example.com", "https://example.com/path",
    "https://example.com:0", "https://example.com?origin=other",
])
def test_auth_rejects_unsafe_origin_configuration(origin):
    with pytest.raises(ValueError):
        create_incident_app(auth_origin=origin)


def test_product_incident_roles_and_reviewer_attribution(product):
    from main import ReviewRow
    engine, accounts, reviewer = product
    contributor = accounts.create_user(username="contributor", email="contributor@example.test",
                                       display_name="Contributor", password=PASSWORD)
    accounts.assign_role(contributor.id, RoleName.CONTRIBUTOR, reason="Synthetic test")
    admin = accounts.create_user(username="admin", email="admin@example.test",
                                 display_name="Administrator", password=PASSWORD)
    accounts.assign_role(admin.id, RoleName.ADMINISTRATOR, reason="Synthetic test")
    with TestClient(create_incident_app(engine, auth_origin=ORIGIN), base_url=ORIGIN) as client:
        body = {"title": "Synthetic incident", "log": "Routine event",
                "occurredAt": "2026-10-31T12:00:00Z"}
        assert client.post("/api/v1/incidents", json=body).status_code == 401
        def sign_in(username):
            response = _login(client, username)
            assert response.status_code == 200
            return {"Origin": ORIGIN, "X-CSRF-Token": response.json()["csrf_token"]}
        headers = sign_in("contributor")
        assert client.post("/api/v1/incidents", json=body).status_code == 403
        created = client.post("/api/v1/incidents", json=body, headers=headers)
        assert created.status_code == 201, created.text
        path = "/api/v1/incidents/" + created.json()["id"]
        assert client.get(path).status_code == 200
        assert client.post(path + "/assessment", headers=headers).status_code == 403
        headers = sign_in("reviewer")
        assert client.post(path + "/assessment", headers=headers).status_code == 200
        response = client.post(path + "/review", headers=headers,
                               json={"decision": "MATERIAL", "reviewer": "spoofed"})
        assert response.status_code == 200, response.text
        assert response.json()["review"]["reviewer"] == "reviewer"
        with Session(engine) as session:
            row = session.scalar(select(ReviewRow).where(ReviewRow.incident_id == created.json()["id"]))
            assert row.reviewer_user_id == reviewer.id
        assert client.post("/api/v1/test/reset", headers=headers).status_code == 403
        headers = sign_in("admin")
        assert client.post("/api/v1/test/reset", headers=headers).status_code == 204
