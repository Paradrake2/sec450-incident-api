from types import SimpleNamespace
from uuid import uuid4

import pytest
from fastapi import FastAPI, Request, Depends
from fastapi.testclient import TestClient

from auth.permissions import read_access, submit_access, review_access, admin_access


@pytest.mark.parametrize("role,expected", [
    (None, [401, 401, 401, 401]),
    ("CONTRIBUTOR", [200, 200, 403, 403]),
    ("REVIEWER", [200, 200, 200, 403]),
    ("ADMINISTRATOR", [200, 200, 200, 200]),
    ("UNKNOWN", [403, 403, 403, 403]),
])
def test_role_matrix(role, expected):
    app = FastAPI()
    app.state.auth_origin = "https://example.test"
    app.state.session_cookie = "session"
    user = None if role is None else SimpleNamespace(
        id=uuid4(), username="reviewer", roles=(role,), csrf_token="a" * 64)
    app.state.auth_sessions = SimpleNamespace(resolve=lambda token: user if token == "valid" else None)
    for index, dependency in enumerate((read_access, submit_access, review_access, admin_access)):
        app.add_api_route(f"/{index}", lambda: {"ok": True},
                          methods=["POST"], dependencies=[Depends(dependency)])
    with TestClient(app) as client:
        client.cookies.set("session", "valid")
        headers = {"Origin": "https://example.test", "X-CSRF-Token": "a" * 64}
        assert [client.post(f"/{i}", headers=headers).status_code for i in range(4)] == expected
        if role == "ADMINISTRATOR":
            assert client.post("/3").status_code == 403


def test_missing_configuration_fails_closed():
    app = FastAPI()
    app.add_api_route("/", lambda: {}, dependencies=[Depends(read_access)])
    with TestClient(app) as client:
        assert client.get("/", headers={"X-Test-Session-Id": "fake"}).status_code == 401
