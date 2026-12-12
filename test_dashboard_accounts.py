from fastapi.testclient import TestClient
from auth.models import RoleName
from main import create_incident_app
from test_session_auth import product, ORIGIN, PASSWORD, _login


def headers(response):
    assert response.status_code == 200
    return {"Origin": ORIGIN, "X-CSRF-Token": response.json()["csrf_token"]}


def test_admin_accounts(product):
    engine, service, _ = product
    admin = service.create_user(username="admin", email="admin@example.test",
                                display_name="Admin", password=PASSWORD)
    service.assign_role(admin.id, RoleName.ADMINISTRATOR, reason="Test")
    body = {"username": "newuser", "email": "new@example.test",
            "display_name": "New user", "password": PASSWORD}
    with TestClient(create_incident_app(engine, auth_origin=ORIGIN), base_url=ORIGIN) as client:
        assert client.get("/accounts").status_code == 401
        h = headers(_login(client))
        assert client.get("/accounts").status_code == 403
        assert client.post("/accounts", json=body, headers=h).status_code == 403
        h = headers(_login(client, "admin"))
        assert client.post("/accounts", json=body).status_code == 403
        result = client.post("/accounts", json=body, headers=h)
        assert result.status_code == 201, result.text
        uid = result.json()["id"]
        assert client.post(f"/accounts/{uid}/grant", headers=h,
                           json={"role":"CONTRIBUTOR","reason":"Test"}).status_code == 200
        rows = client.get("/accounts").json()
        assert any(r["id"] == uid and r["roles"] == ["CONTRIBUTOR"] for r in rows)
        assert all("password_hash" not in r for r in rows)
        assert client.post(f"/accounts/{admin.id}/disable", headers=h).status_code == 400
        assert client.post(f"/accounts/{uid}/disable", headers=h).status_code == 200
        assert _login(client, "newuser").status_code == 401


def test_password_change(product):
    engine, _, _ = product
    new = "a different synthetic password"
    with TestClient(create_incident_app(engine, auth_origin=ORIGIN), base_url=ORIGIN) as client:
        h = headers(_login(client))
        body = {"current_password": PASSWORD, "new_password": new}
        assert client.post("/account/password", json=body).status_code == 403
        assert client.post("/account/password", headers=h,
                           json={**body,"current_password":"wrong"}).status_code == 400
        assert client.post("/account/password", headers=h, json=body).status_code == 200
        assert client.get("/auth/me").status_code == 401
        assert _login(client).status_code == 401
        assert _login(client, password=new).status_code == 200


def test_account_routes_not_on_course_facade(product):
    engine, _, _ = product
    with TestClient(create_incident_app(engine), base_url=ORIGIN) as client:
        assert client.get("/accounts").status_code == 404
        assert client.post("/account/password", json={}).status_code == 404
