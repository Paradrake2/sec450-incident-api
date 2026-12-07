from fastapi.testclient import TestClient
from main import create_incident_app
from test_session_auth import product, ORIGIN, _login


def test_dashboard_product_assets_and_session(product):
    engine, _, _ = product
    with TestClient(create_incident_app(engine, auth_origin=ORIGIN), base_url=ORIGIN) as client:
        page = client.get("/dashboard")
        assert page.status_code == 200
        assert page.headers["Cache-Control"] == "no-store"
        assert "frame-ancestors 'none'" in page.headers["Content-Security-Policy"]
        assert client.get("/dashboard/app.js").status_code == 200
        assert client.get("/dashboard/style.css").status_code == 200
        assert client.get("/api/v1/incidents").status_code == 401
        assert _login(client).status_code == 200
        assert client.get("/api/v1/incidents").status_code == 200


def test_dashboard_not_mounted_on_course_facade(product):
    engine, _, _ = product
    with TestClient(create_incident_app(engine), base_url=ORIGIN) as client:
        assert client.get("/dashboard").status_code == 404
        assert client.get("/dashboard/app.js").status_code == 404
