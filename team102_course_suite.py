"""Read-only Team 102 query API cases for the official course tester."""
from uuid import uuid4

from tester_http import TEAM102_BASE
from tester_interfaces import SuiteCase, ProtocolFailure
from testing_protocol import TestResult
from team102_acceptance import _envelope, _has_keys, _object, InvalidResponse


def require(condition):
    if not condition:
        raise InvalidResponse("Team 102 response contract did not match")


def error_body(data):
    require(_object(data) and isinstance(data.get("error"), str) and bool(data["error"]))
    require(not any(field in data for field in ("events", "logs", "reports", "clusters")))


def events(data):
    require(all(_has_keys(item, ("event_id", "ts", "source")) for item in _envelope(data, "events")))


def logs(data):
    require(all(_has_keys(item, ("event_id", "raw_id", "ts", "source", "host", "client_ip", "username", "text"))
                and isinstance(item["text"], str) for item in _envelope(data, "logs")))


def reports(data):
    rows = _envelope(data, "reports")
    require(all(_has_keys(row, ("report_id", "body", "cluster_id", "generated_at"))
                and type(row["report_id"]) is int and row["report_id"] > 0
                and _object(row["body"]) for row in rows))


def integrity(data):
    require(_object(data) and all(_object(data.get(name)) and data[name].get("status") == "intact"
                                  for name in ("batches", "audit")))


def build_team102_cases(gateway, api_key=None):
    cases = []

    def add(name, path, validator, *, expected=200, authenticated=False, invalid_key=False, params=None):
        async def run(context):
            def result(outcome, message, source=None):
                return TestResult(test_id=name, outcome=outcome, message=message, source=source)

            if context.target_url != TEAM102_BASE:
                return result("error", "Peer suite target mismatch", "tester")
            if authenticated and not api_key:
                return result("skip", "SEC450_KEY is not configured for the peer tester")
            sample = context.state.get("team102_report_id")
            if name == "reports.detail" and sample is None:
                return result("skip", "No valid report sample available from reports.list")
            relative = f"/v1/reports/{sample}" if name == "reports.detail" else path
            kwargs = {"params": params} if params is not None else {}
            if authenticated:
                kwargs["peer_bearer"] = api_key
            elif invalid_key:
                kwargs["peer_bearer"] = "team105-invalid-" + uuid4().hex
            try:
                response = await gateway.request(context.target_url, context.session_id, "GET", relative, **kwargs)
                if response.status_code == 429:
                    return result("error", "Peer rate limit reached", "system")
                if response.status_code != expected:
                    return result("fail", f"Expected HTTP {expected}, received HTTP {response.status_code}")
                require(response.headers.get("content-type", "").split(";")[0].strip().lower() == "application/json")
                if expected == 401:
                    require("bearer" in response.headers.get("www-authenticate", "").lower())
                data = response.json()
                validator(data)
                if name == "reports.list" and data["reports"]:
                    context.state["team102_report_id"] = data["reports"][0]["report_id"]
                if name == "reports.detail":
                    require(data["report_id"] == sample)
                return result("pass", f"HTTP {expected} and Team 102 response contract matched")
            except (InvalidResponse, ValueError, TypeError, KeyError):
                return result("fail", "Team 102 response contract did not match")
            except ProtocolFailure as exc:
                return result("error", "Peer request could not complete", exc.source)
        cases.append(SuiteCase(name, run))

    add("health.ok", "/health", lambda d: require(_object(d) and d.get("status") == "ok"))
    add("auth.missing-key", "/v1/events", error_body, expected=401)
    add("auth.invalid-key", "/v1/events", error_body, expected=401, invalid_key=True)
    add("events.list", "/v1/events", events, authenticated=True, params={"limit": 5})
    add("events.invalid-limit", "/v1/events", error_body, authenticated=True, expected=400, params={"limit": 0})
    add("logs.list", "/v1/logs", logs, authenticated=True, params={"limit": 5})
    add("reports.list", "/v1/reports", reports, authenticated=True, params={"limit": 5})
    add("reports.detail", None, lambda d: require(_has_keys(d, ("report_id", "body", "cluster_id", "generated_at")) and _object(d["body"])), authenticated=True)
    add("reports.invalid-id", "/v1/reports/abc", error_body, authenticated=True, expected=400)
    add("integrity.intact", "/v1/integrity", integrity, authenticated=True)
    return tuple(cases)
