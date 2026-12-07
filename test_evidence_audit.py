"""Evidence revisions, corrections and the audit trail."""

from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from datetime import datetime, timezone
from pathlib import Path
import re
from threading import Barrier

import httpx
import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from test_api import TestClient, app, engine, new_incident  # selects the test store first
import main
from course_fixtures import make_fixture_seed
from evidence_store import IMPORTER_ACTOR, AuditEventRow, EvidenceRow
from migration_tools import upgrade_database
from team102_client import Team102Client
from team102_import import import_incident
from test_team102_integration import RANSOMWARE_REPORT
from testing_database import disposable_engine


def create(client, log="Possible ransomware on production servers"):
    response = new_incident(client, log)
    assert response.status_code == 201
    return response.json()["id"]


def evidence(client, ident):
    response = client.get(f"/api/v1/incidents/{ident}/evidence")
    assert response.status_code == 200
    return response.json()


def actions(client, ident):
    response = client.get(f"/api/v1/incidents/{ident}/audit")
    assert response.status_code == 200
    return [event["action"] for event in response.json()]


def add(client, ident, **body):
    return client.post(f"/api/v1/incidents/{ident}/evidence", json=body)


def test_new_incident_has_its_log_as_revision_one_and_a_created_event():
    with TestClient(app) as client:
        client.post("/api/v1/test/reset")
        ident = create(client, "Synthetic first log")
        [first] = evidence(client, ident)
        assert first["revision"] == 1 and first["kind"] == "submitted_log"
        assert first["content"] == "Synthetic first log"
        assert len(first["contentSha256"]) == 64
        assert first["supersedesEvidenceId"] is first["supersededByEvidenceId"] is None
        [event] = client.get(f"/api/v1/incidents/{ident}/audit").json()
        assert event["action"] == "incident.created" and event["entityId"] == first["id"]
        assert event["actor"] is None
        assert event["detail"]["contentSha256"] == first["contentSha256"]


def test_correction_supersedes_without_changing_earlier_rows_or_incident_log():
    with TestClient(app) as client:
        client.post("/api/v1/test/reset")
        ident = create(client, "Original log")
        note = add(client, ident, content="EDR shows 3 more hosts")
        assert note.status_code == 201 and note.json()["revision"] == 2 and note.json()["kind"] == "note"
        fix = add(client, ident, content="EDR shows 5 more hosts",
                  supersedesEvidenceId=note.json()["id"], reason="Recount after full scan")
        assert fix.status_code == 201
        assert fix.json()["revision"] == 3 and fix.json()["kind"] == "note"
        assert fix.json()["reason"] == "Recount after full scan"
        rows = evidence(client, ident)
        assert [row["revision"] for row in rows] == [1, 2, 3]
        assert rows[1]["content"] == "EDR shows 3 more hosts"
        assert rows[1]["supersededByEvidenceId"] == fix.json()["id"]
        assert rows[2]["supersedesEvidenceId"] == note.json()["id"]
        # The original log can be corrected too; the incident still shows the submission.
        assert add(client, ident, content="Corrected log", supersedesEvidenceId=rows[0]["id"],
                   reason="Typo in host name").json()["kind"] == "submitted_log"
        assert client.get(f"/api/v1/incidents/{ident}").json()["log"] == "Original log"
        assert actions(client, ident) == [
            "incident.created", "evidence.added", "evidence.corrected", "evidence.corrected",
        ]


@pytest.mark.parametrize("body, status, code, field", [
    ({}, 400, "INVALID_REQUEST", "content"),
    ({"content": "   "}, 400, "INVALID_REQUEST", "content"),
    ({"content": "x" * 100_001}, 400, "INVALID_REQUEST", "content"),
    ({"content": "x", "unexpected": 1}, 400, "INVALID_REQUEST", "unexpected"),
    ({"content": "x", "reason": None}, 400, "INVALID_REQUEST", "reason"),
    ({"content": "x", "supersedesEvidenceId": None}, 400, "INVALID_REQUEST", "supersedesEvidenceId"),
    ({"content": "x", "supersedesEvidenceId": "TARGET"}, 400, "INVALID_REQUEST", "reason"),
    ({"content": "x", "supersedesEvidenceId": "TARGET", "reason": " "}, 400, "INVALID_REQUEST", "reason"),
    ({"content": "x", "supersedesEvidenceId": "missing", "reason": "r"}, 404, "EVIDENCE_NOT_FOUND", None),
    ({"content": "x", "supersedesEvidenceId": "OTHER", "reason": "r"}, 404, "EVIDENCE_NOT_FOUND", None),
])
def test_rejected_evidence_writes_nothing(body, status, code, field):
    with TestClient(app) as client:
        client.post("/api/v1/test/reset")
        ident, other = create(client), create(client)
        lookup = {"TARGET": evidence(client, ident)[0]["id"], "OTHER": evidence(client, other)[0]["id"]}
        if body.get("supersedesEvidenceId") in lookup:
            body = {**body, "supersedesEvidenceId": lookup[body["supersedesEvidenceId"]]}
        response = add(client, ident, **body)
        assert response.status_code == status
        assert response.json()["error"] == code
        assert response.json().get("field") == field
        assert len(evidence(client, ident)) == 1
        assert actions(client, ident) == ["incident.created"]


def test_only_the_latest_version_can_be_corrected():
    with TestClient(app) as client:
        client.post("/api/v1/test/reset")
        ident = create(client)
        original = evidence(client, ident)[0]["id"]
        assert add(client, ident, content="v2", supersedesEvidenceId=original, reason="r").status_code == 201
        again = add(client, ident, content="v2b", supersedesEvidenceId=original, reason="r")
        assert again.status_code == 409 and again.json()["error"] == "EVIDENCE_SUPERSEDED"
        assert len(evidence(client, ident)) == 2


def test_validation_order_and_closed_incidents():
    with TestClient(app) as client:
        client.post("/api/v1/test/reset")
        missing = client.post("/api/v1/incidents/missing/evidence", json={})
        assert missing.status_code == 404 and missing.json()["error"] == "INCIDENT_NOT_FOUND"
        ident = create(client)
        media = client.post(f"/api/v1/incidents/{ident}/evidence", content="x",
                            headers={"Content-Type": "text/plain"})
        assert media.status_code == 415
        assert client.get("/api/v1/incidents/missing/evidence").status_code == 404
        assert client.get("/api/v1/incidents/missing/audit").status_code == 404
        with Session(main.engine) as session:
            session.get(main.IncidentRow, ident).state = "CLOSED"
            session.commit()
        closed = add(client, ident, content="late note")
        assert closed.status_code == 409 and closed.json()["error"] == "INVALID_STATE"
        assert add(client, ident, content="").status_code == 400  # 400 before 409


def test_database_rejects_a_correction_that_races_past_the_precheck(monkeypatch):
    with TestClient(app) as client:
        client.post("/api/v1/test/reset")
        ident = create(client)
        original = evidence(client, ident)[0]["id"]
        assert add(client, ident, content="v2", supersedesEvidenceId=original, reason="r").status_code == 201
        real = main.successor_id
        calls = []

        def stale_first_read(session, evidence_id):
            calls.append(evidence_id)
            return None if len(calls) == 1 else real(session, evidence_id)

        monkeypatch.setattr(main, "successor_id", stale_first_read)
        raced = add(client, ident, content="v2b", supersedesEvidenceId=original, reason="r")
        assert raced.status_code == 409 and raced.json()["error"] == "EVIDENCE_SUPERSEDED"
        assert len(evidence(client, ident)) == 2
        assert actions(client, ident).count("evidence.corrected") == 1


@pytest.mark.skipif(engine.dialect.name != "postgresql", reason="Needs PostgreSQL concurrency")
def test_concurrent_corrections_accept_exactly_one(monkeypatch):
    with TestClient(app) as client:
        client.post("/api/v1/test/reset")
        ident = create(client)
        original = evidence(client, ident)[0]["id"]
        real = main.successor_id
        both_checked = Barrier(2, timeout=10)
        calls = []

        def checked_together(session, evidence_id):
            result = real(session, evidence_id)
            calls.append(evidence_id)
            # Sync only the two pre-checks; the loser's post-conflict re-check runs alone.
            if len(calls) <= 2:
                both_checked.wait()
            return result

        with monkeypatch.context() as patch:
            patch.setattr(main, "successor_id", checked_together)
            with ThreadPoolExecutor(max_workers=2) as pool:
                futures = [pool.submit(add, client, ident, content=f"v{n}",
                                       supersedesEvidenceId=original, reason="r") for n in (1, 2)]
                responses = [future.result(timeout=20) for future in futures]
        assert sorted(response.status_code for response in responses) == [201, 409]
        loser = next(response for response in responses if response.status_code == 409)
        assert loser.json()["error"] == "EVIDENCE_SUPERSEDED"
        assert len(evidence(client, ident)) == 2


def test_every_accepted_write_is_audited_with_state_changes():
    with TestClient(app) as client:
        client.post("/api/v1/test/reset")
        a, b = create(client), create(client, "Routine server event")
        assert client.post(f"/api/v1/incidents/{a}/assessment").status_code == 200
        add(client, a, content="Finance confirms ledger exposure")
        review = client.post(f"/api/v1/incidents/{a}/review",
                             json={"decision": "MATERIAL", "reviewer": "legal-1"})
        assert review.status_code == 200
        assert client.post(f"/api/v1/incidents/{a}/related", json={"relatedIncidentId": b}).status_code == 200
        draft = client.post(f"/api/v1/incidents/{a}/disclosure")
        assert draft.status_code == 200
        events = client.get(f"/api/v1/incidents/{a}/audit").json()
        assert [e["action"] for e in events] == [
            "incident.created", "incident.assessed", "evidence.added", "review.recorded",
            "relation.added", "disclosure.generated",
        ]
        by_action = {e["action"]: e for e in events}
        assert by_action["incident.assessed"]["detail"] == {
            "fromState": "RECEIVED", "toState": "POTENTIALLY_MATERIAL", "potentiallyMaterial": True,
        }
        assert by_action["review.recorded"]["detail"] == {
            "decision": "MATERIAL", "submittedReviewer": "legal-1", "fromState": "POTENTIALLY_MATERIAL",
            "toState": "MATERIAL_CONFIRMED", "evidenceRevision": 2,
        }
        assert by_action["review.recorded"]["entityId"] == client.get(
            f"/api/v1/incidents/{a}/reviews").json()[0]["id"]
        assert by_action["disclosure.generated"]["detail"] == {"evidenceRevision": 2}
        assert by_action["relation.added"]["detail"] == {"otherIncidentId": b}
        assert actions(client, b) == ["incident.created", "relation.added"]
        # Evidence added after submission leaves the review's revision behind.
        add(client, a, content="Later forensic report")
        assert evidence(client, a)[-1]["revision"] > by_action["review.recorded"]["detail"]["evidenceRevision"]
        # Rejected writes leave no events.
        before = actions(client, a)
        assert client.post(f"/api/v1/incidents/{a}/assessment").status_code == 409
        assert client.post(f"/api/v1/incidents/{a}/review",
                           json={"decision": "NOT_MATERIAL", "reviewer": "x"}).status_code == 409
        assert client.post(f"/api/v1/incidents/{a}/related", json={"relatedIncidentId": b}).status_code == 409
        assert actions(client, a) == before


def test_actor_comes_from_authenticated_account(tmp_path):
    from fastapi.testclient import TestClient as ProductClient
    from auth.service import AccountService
    from auth.models import RoleName
    from test_session_auth import ORIGIN, PASSWORD, _login

    with disposable_engine(tmp_path) as store:
        main.initialize_database(store)
        accounts = AccountService(store)
        account = accounts.create_user(username="reviewer", email="reviewer@example.test",
                                       display_name="Reviewer", password=PASSWORD)
        accounts.assign_role(account.id, RoleName.REVIEWER, reason="Synthetic test")
        facade = main.create_incident_app(store, auth_origin=ORIGIN)

        @facade.middleware("http")
        async def misleading_state(request, call_next):
            request.state.actor = "unverified-actor"
            return await call_next(request)

        with ProductClient(facade, base_url=ORIGIN) as client:
            body = {"title": "Synthetic", "log": "Synthetic first log",
                    "occurredAt": "2026-10-31T12:00:00Z"}
            assert client.post("/api/v1/incidents", json=body).status_code == 401
            login = _login(client)
            assert login.status_code == 200
            headers = {"Origin": ORIGIN, "X-CSRF-Token": login.json()["csrf_token"]}
            created = client.post("/api/v1/incidents", json=body, headers=headers)
            assert created.status_code == 201, created.text
            ident = created.json()["id"]
            path = f"/api/v1/incidents/{ident}"
            assert client.post(path + "/evidence", json={"content":"note"}).status_code == 403
            assert client.post(path + "/evidence", json={"content":"note"}, headers=headers).status_code == 201
            assert {e["actor"] for e in client.get(path + "/audit").json()} == {"reviewer"}
            assert {row["submittedBy"] for row in evidence(client, ident)} == {"reviewer"}
            assert client.post(path + "/assessment", headers=headers).status_code == 200
            review = {"decision":"MATERIAL", "reviewer":"spoofed", "evidenceRevision":1}
            stale = client.post(path + "/review", json=review, headers=headers)
            assert stale.status_code == 409
            assert stale.json()["error"] == "STALE_EVIDENCE"
            assert client.get(path + "/reviews").json() == []
            review["evidenceRevision"] = 2
            accepted = client.post(path + "/review", json=review, headers=headers)
            assert accepted.status_code == 200, accepted.text
            assert accepted.json()["review"]["reviewer"] == "reviewer"
            events = client.get(path + "/audit").json()
            assert {e["actor"] for e in events} == {"reviewer"}
            decisions = [e for e in events if e["action"] == "review.recorded"]
            assert len(decisions) == 1 and decisions[0]["detail"]["evidenceRevision"] == 2


def test_reset_clears_evidence_and_audit():
    with TestClient(app) as client:
        ident = create(client)
        add(client, ident, content="note")
        assert client.post("/api/v1/test/reset").status_code == 204
        with Session(main.engine) as session:
            assert session.scalars(select(EvidenceRow)).all() == []
            assert session.scalars(select(AuditEventRow)).all() == []


def test_backfill_and_fixture_seed_give_every_incident_revision_one(tmp_path):
    with disposable_engine(tmp_path) as store:
        upgrade_database(store)  # a migrated store whose incidents predate evidence
        now = datetime(2026, 10, 31, 12, tzinfo=timezone.utc)
        with Session(store) as session:
            session.add(main.IncidentRow(id="legacy", title="t", log="legacy log", occurred_at=now,
                                         created_at=now, state="RECEIVED", related="[]"))
            session.commit()
        main.initialize_database(store)
        main.initialize_database(store)  # idempotent
        with Session(store) as session:
            make_fixture_seed()(session)
            session.commit()
            rows = session.scalars(select(EvidenceRow)).all()
            incidents = session.scalars(select(main.IncidentRow)).all()
        assert {row.incident_id for row in rows} == {incident.id for incident in incidents}
        assert all(row.revision == 1 and row.kind == "submitted_log" for row in rows)
        assert next(row for row in rows if row.incident_id == "legacy").content == "legacy log"


def test_team102_import_links_snapshots_as_source_evidence(tmp_path):
    def source(report):
        return httpx.MockTransport(lambda request: httpx.Response(200, json=report))

    with disposable_engine(tmp_path) as store:
        upgrade_database(store)
        with Team102Client("synthetic-key", transport=source(RANSOMWARE_REPORT)) as client:
            first = import_incident(store, 501, client=client)
            retry = import_incident(store, 501, client=client)
        changed = deepcopy(RANSOMWARE_REPORT)
        changed["body"]["summary"] = "Changed source summary"
        with Team102Client("synthetic-key", transport=source(changed)) as client:
            second = import_incident(store, 501, client=client)
        with Session(store) as session:
            rows = session.scalars(select(EvidenceRow).order_by(EvidenceRow.revision)).all()
            events = session.scalars(select(AuditEventRow).order_by(AuditEventRow.recorded_at)).all()
            incident = session.get(main.IncidentRow, first.incident_id)
        assert retry.incident_id == second.incident_id == first.incident_id
        assert [(r.revision, r.kind, r.source_snapshot_id) for r in rows] == [
            (1, "source_report", first.report.snapshot_id),
            (2, "source_report", second.report.snapshot_id),
        ]
        assert rows[1].supersedes_id == rows[0].id and rows[1].reason
        assert rows[0].content == incident.log and incident.title == RANSOMWARE_REPORT["body"]["summary"]
        assert [e.action for e in events] == ["report.imported"] * 3
        assert {e.actor for e in events} == {IMPORTER_ACTOR}


def test_no_code_updates_or_deletes_evidence_or_audit_rows_outside_reset():
    pattern = re.compile(r"(update|delete)\((EvidenceRow|AuditEventRow)")
    root = Path(__file__).resolve().parent
    offenders = []
    for path in root.glob("*.py"):
        if path.name.startswith("test_"):
            continue
        text = path.read_text(encoding="utf-8")
        if path.name == "main.py":
            # reset() is the single permitted deletion site.
            start = text.index("def reset(")
            text = text[:start] + text[text.index("\n@app.", start):]
        offenders += [f"{path.name}: {m.group(0)}" for m in pattern.finditer(text)]
    assert offenders == []
