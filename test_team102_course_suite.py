"""Offline end-to-end course tester routing; never uses live peer data."""
import asyncio
from collections import Counter
import json

import httpx
import pytest

from delivery_app import build_delivery_app
from tester_http import HttpTargetGateway, TEAM102_BASE
from tester_interfaces import ProtocolFailure
from team102_acceptance import CHECKS
from test_team102_acceptance import mock_api
from test_delivery_app import delivery  # noqa: F401


@pytest.mark.parametrize("key,expected", [
    ("test-key", {"pass": 10}),
    (None, {"pass": 3, "skip": 7}),
])
def test_official_peer_tester(monkeypatch, delivery, key, expected):
    if key:
        monkeypatch.setenv("SEC450_KEY", key)
    else:
        monkeypatch.delenv("SEC450_KEY", raising=False)
    _original, registry, normal, outbound = delivery
    origin = "https://synthetic-delivery.example"
    own = origin + "/system"
    seen = []

    async def handler(request):
        seen.append(request)
        if request.url.host != "seclog.redinbo.win":
            return await outbound.handle_async_request(request)
        assert request.url.path.startswith("/system/")
        path = request.url.path.removeprefix("/system")
        if path == "/test/setup":
            assert request.method == "POST"
            assert request.headers.get("authorization") is None
            return httpx.Response(201, json={"session_id": json.loads(request.content)["session_id"]})
        if path == "/test/report":
            assert request.headers.get("authorization") is None
            return httpx.Response(200, json={"session_id": request.url.params["session_id"],
                "coverage": {"code": {"covered": None, "total": None, "basis": "Peer uninstrumented"}}})
        assert request.method == "GET"
        return mock_api(httpx.Request("GET", request.url.copy_with(path=path), headers=request.headers))

    gateway = HttpTargetGateway((own, TEAM102_BASE), transport=httpx.MockTransport(handler))
    application = build_delivery_app(public_base_url=origin, database_engine=normal,
        registry=registry, gateway=gateway, approved_targets=(own, TEAM102_BASE))

    async def scenario():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=application), base_url=origin) as client:
            setup = await client.post("/tester/test/setup", json={"target_url": TEAM102_BASE})
            assert setup.status_code == 201
            sid = setup.json()["session_id"]
            response = await client.post("/tester/test/run", json={"session_id": sid})
            assert response.status_code == 200, response.text
            report = response.json()
            assert [r["test_id"] for r in report["results"]] == list(CHECKS)
            assert Counter(r["outcome"] for r in report["results"]) == expected
            assert "test-key" not in response.text
            assert "synthetic log" not in response.text
            assert (await client.get("/tester/test/report", params={"session_id": sid})).json() == report
            assert (await client.post("/tester/test/run", json={"session_id": sid})).status_code == 409
            with pytest.raises(ProtocolFailure):
                await gateway.request(own, sid, "GET", "/v1/events", peer_bearer="test-key")
            with pytest.raises(ProtocolFailure):
                await gateway.request(TEAM102_BASE, sid, "POST", "/v1/events", peer_bearer="test-key")
            assert all(r.method == "GET" or r.url.path == "/system/test/setup" for r in seen)
    asyncio.run(asyncio.wait_for(scenario(), timeout=20))
