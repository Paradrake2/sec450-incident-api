"""Audit trail correctness: coverage, atomicity, isolation and tamper detection."""

from datetime import datetime
import json
import os

import pytest
from fastapi.routing import APIRoute
from sqlalchemy import delete, func, select, text, update
from sqlalchemy.orm import Session

from test_api import TestClient, app, new_incident  # selects the test store first
import audit_check
import main
from evidence_store import AuditEventRow, EvidenceRow
from testing_database import disposable_engine

# Every write route and the audit action it must record. A new write route
# fails test_every_write_route_is_audited until it is added here.
AUDITED_WRITES = {
    ("POST", "/api/v1/incidents"): "incident.created",
    ("POST", "/api/v1/incidents/{incidentId}/assessment"): "incident.assessed",
    ("POST", "/api/v1/incidents/{incidentId}/review"): "review.recorded",
    ("POST", "/api/v1/incidents/{incidentId}/related"): "relation.added",
    ("POST", "/api/v1/incidents/{incidentId}/disclosure"): "disclosure.generated",
    ("POST", "/api/v1/incidents/{incidentId}/evidence"): "evidence.added",
}
NOT_AUDITED = {("POST", "/api/v1/test/reset")}  # synthetic reset clears the trail itself


def create(client, log="Possible ransomware on production servers", **extra):
    response = new_incident(client, log) if not extra else client.post("/api/v1/incidents", json={
        "title": "Synthetic", "log": log, "occurredAt": "2026-10-31T12:00:00Z", **extra,
    })
    assert response.status_code in (200, 201)
    return response.json()["id"]


def events(client, ident):
    response = client.get(f"/api/v1/incidents/{ident}/audit")
    assert response.status_code == 200
    return response.json()


def evidence(client, ident):
    return client.get(f"/api/v1/incidents/{ident}/evidence").json()


def count(model):
    with Session(main.engine) as session:
        return session.scalar(select(func.count()).select_from(model))


def problems():
    with Session(main.engine) as session:
        return audit_check.find_problems(session)


def full_workflow(client):
    """Exercise every audited write once; returns (incident, other incident)."""
    a, b = create(client, "MARKER-LOG-A ransomware on production servers"), create(client, "MARKER-LOG-B routine")
    assert client.post(f"/api/v1/incidents/{a}/assessment").status_code == 200
    note = client.post(f"/api/v1/incidents/{a}/evidence", json={"content": "MARKER-NOTE finance ledger"})
    assert note.status_code == 201
    fix = client.post(f"/api/v1/incidents/{a}/evidence", json={
        "content": "MARKER-FIX finance ledger and payroll", "supersedesEvidenceId": note.json()["id"],
        "reason": "MARKER-REASON scope grew",
    })
    assert fix.status_code == 201
    assert client.post(f"/api/v1/incidents/{a}/review",
                       json={"decision": "MATERIAL", "reviewer": "legal-1"}).status_code == 200
    assert client.post(f"/api/v1/incidents/{a}/related", json={"relatedIncidentId": b}).status_code == 200
    assert client.post(f"/api/v1/incidents/{a}/disclosure").status_code == 200
    return a, b


def test_every_write_route_is_audited():
    writes = {
        (method, route.path)
        for route in app.routes if isinstance(route, APIRoute)
        for method in route.methods if method not in {"GET", "HEAD"}
    }
    assert writes - NOT_AUDITED == set(AUDITED_WRITES)
    with TestClient(app) as client:
        client.post("/api/v1/test/reset")
        a, _ = full_workflow(client)
        assert set(AUDITED_WRITES.values()) <= {e["action"] for e in events(client, a)}


def test_a_write_cannot_commit_without_its_audit_event(monkeypatch):
    with TestClient(app, raise_server_exceptions=False) as client:
        client.post("/api/v1/test/reset")
        assessed, fresh = create(client), create(client, "Routine server event")
        assert client.post(f"/api/v1/incidents/{assessed}/assessment").status_code == 200
        before = (count(main.IncidentRow), count(EvidenceRow), count(AuditEventRow), count(main.ReviewRow))

        def broken(*args, **kwargs):
            raise RuntimeError("synthetic audit failure")

        monkeypatch.setattr(main, "record_event", broken)
        attempts = [
            ("/api/v1/incidents", {"title": "t", "log": "l", "occurredAt": "2026-10-31T12:00:00Z"}),
            (f"/api/v1/incidents/{fresh}/assessment", None),
            (f"/api/v1/incidents/{assessed}/review", {"decision": "MATERIAL", "reviewer": "legal-1"}),
            (f"/api/v1/incidents/{assessed}/related", {"relatedIncidentId": fresh}),
            (f"/api/v1/incidents/{assessed}/evidence", {"content": "note"}),
        ]
        for path, body in attempts:
            response = client.post(path, json=body) if body is not None else client.post(path)
            assert response.status_code == 500, path
        monkeypatch.undo()
        after = (count(main.IncidentRow), count(EvidenceRow), count(AuditEventRow), count(main.ReviewRow))
        assert after == before
        assert client.get(f"/api/v1/incidents/{fresh}").json()["state"] == "RECEIVED"
        assert client.get(f"/api/v1/incidents/{assessed}").json()["relatedIncidentIds"] == []


def test_event_details_never_copy_raw_evidence_text():
    with TestClient(app) as client:
        client.post("/api/v1/test/reset")
        full_workflow(client)
        with Session(main.engine) as session:
            details = [row.detail for row in session.scalars(select(AuditEventRow))]
        assert details and not [d for d in details if "MARKER-" in d]


def test_events_are_utc_ordered_unique_and_typed():
    with TestClient(app) as client:
        client.post("/api/v1/test/reset")
        a, b = full_workflow(client)
        trail = events(client, a)
        stamps = [datetime.fromisoformat(e["recordedAt"]) for e in trail]
        assert all(s.utcoffset().total_seconds() == 0 for s in stamps)
        assert stamps == sorted(stamps)
        assert len({e["id"] for e in trail}) == len(trail)
        assert all(isinstance(e["detail"], dict) for e in trail)
        other_trail = events(client, b)
        assert [e["action"] for e in other_trail] == ["incident.created", "relation.added"]
        assert {e["incidentId"] for e in trail} == {a}
        assert {e["incidentId"] for e in other_trail} == {b}
        assert {e["id"] for e in trail}.isdisjoint(e["id"] for e in other_trail)


def test_repeated_team102_source_create_writes_no_second_event():
    with TestClient(app) as client:
        client.post("/api/v1/test/reset")
        first = create(client, "report log", source="team102:report:777")
        again = client.post("/api/v1/incidents", json={
            "title": "Synthetic", "log": "report log", "occurredAt": "2026-10-31T12:00:00Z",
            "source": "team102:report:777",
        })
        assert again.status_code == 200 and again.json()["id"] == first
        assert [e["action"] for e in events(client, first)] == ["incident.created"]
        assert len(evidence(client, first)) == 1


def test_isolated_store_writes_its_own_trail_only(tmp_path):
    with TestClient(app) as client:
        client.post("/api/v1/test/reset")
        create(client)
    product_events = count(AuditEventRow)
    with disposable_engine(tmp_path) as other:
        with TestClient(main.create_incident_app(other)) as isolated:
            ident = create(isolated)
            assert [e["action"] for e in events(isolated, ident)] == ["incident.created"]
        with Session(other) as session:
            assert session.scalar(select(func.count()).select_from(AuditEventRow)) == 1
    assert count(AuditEventRow) == product_events


def evidence_as_of(items, revision):
    """The documented rule: rows up to N, minus rows superseded by a row up to N."""
    upto = [item for item in items if item["revision"] <= revision]
    replaced = {item["supersedesEvidenceId"] for item in upto if item["supersedesEvidenceId"]}
    return [item["content"] for item in upto if item["id"] not in replaced]


def test_review_records_evidence_revision_at_submission():
    with TestClient(app) as client:
        client.post("/api/v1/test/reset")
        ident = create(client, "original log")
        assert client.post(f"/api/v1/incidents/{ident}/assessment").status_code == 200
        note = client.post(f"/api/v1/incidents/{ident}/evidence", json={"content": "3 hosts"}).json()
        client.post(f"/api/v1/incidents/{ident}/review", json={"decision": "NOT_MATERIAL", "reviewer": "r"})
        client.post(f"/api/v1/incidents/{ident}/evidence", json={
            "content": "40 hosts", "supersedesEvidenceId": note["id"], "reason": "full scan"})
        client.post(f"/api/v1/incidents/{ident}/review", json={"decision": "MATERIAL", "reviewer": "r"})
        at_submission = [e["detail"]["evidenceRevision"] for e in events(client, ident)
                         if e["action"] == "review.recorded"]
        items = evidence(client, ident)
        assert [evidence_as_of(items, revision) for revision in at_submission] == [
            ["original log", "3 hosts"], ["original log", "40 hosts"],
        ]


def test_revision_at_submission_can_be_newer_than_what_the_reviewer_opened():
    """Known limit (#19): the server can't know which revision the reviewer opened."""
    with TestClient(app) as client:
        client.post("/api/v1/test/reset")
        ident = create(client)
        assert client.post(f"/api/v1/incidents/{ident}/assessment").status_code == 200
        client.post(f"/api/v1/incidents/{ident}/evidence", json={"content": "3 hosts"})
        opened = evidence(client, ident)[-1]["revision"]  # reviewer loads revision 2
        client.post(f"/api/v1/incidents/{ident}/evidence", json={"content": "40 hosts"})  # revision 3 lands
        client.post(f"/api/v1/incidents/{ident}/review", json={"decision": "NOT_MATERIAL", "reviewer": "r"})
        [review] = [e for e in events(client, ident) if e["action"] == "review.recorded"]
        assert (opened, review["detail"]["evidenceRevision"]) == (2, 3)


def test_checker_passes_a_clean_store():
    with TestClient(app) as client:
        client.post("/api/v1/test/reset")
        full_workflow(client)
    assert problems() == []


def _first_note():
    with Session(main.engine) as session:
        return session.scalars(select(EvidenceRow).where(EvidenceRow.kind == "note")
                               .order_by(EvidenceRow.revision)).first()


def _edit_content(session):
    session.execute(update(EvidenceRow).where(EvidenceRow.id == _first_note().id).values(content="edited"))


def _drop_event(session):
    session.execute(delete(AuditEventRow).where(AuditEventRow.action == "evidence.added"))


def _edit_event_hash(session):
    event = session.scalars(select(AuditEventRow).where(AuditEventRow.action == "evidence.added")).one()
    detail = json.loads(event.detail)
    detail["contentSha256"] = "0" * 64
    session.execute(update(AuditEventRow).where(AuditEventRow.id == event.id).values(detail=json.dumps(detail)))


def _drop_review(session):
    session.execute(update(main.IncidentRow).values(review=None))
    session.execute(delete(main.ReviewRow))


def _orphan_incident(session):
    session.execute(text(
        "INSERT INTO incidents (id, title, log, occurred_at, created_at, state, related) "
        "VALUES ('orphan', 't', 'l', '2026-10-31 12:00:00', '2026-10-31 12:00:00', 'RECEIVED', '[]')"
    ))


def _bad_detail(session):
    session.execute(update(AuditEventRow).where(AuditEventRow.action == "incident.assessed").values(detail="{"))


def _non_object_event_detail(session):
    session.execute(update(AuditEventRow).where(AuditEventRow.action == "evidence.added").values(detail="[]"))


def _move_review_event(session):
    review = session.scalars(select(AuditEventRow).where(AuditEventRow.action == "review.recorded")).one()
    other = session.scalars(select(main.IncidentRow.id).where(main.IncidentRow.id != review.incident_id)).one()
    review.incident_id = other


@pytest.mark.parametrize("tamper, expected", [
    (_edit_content, "content_hash_mismatch"),
    (_drop_event, "unaudited_evidence"),
    (_edit_event_hash, "event_evidence_mismatch"),
    (_drop_review, "event_without_row"),
    (_orphan_incident, "missing_revision_one"),
    (_bad_detail, "bad_event_detail"),
    (_non_object_event_detail, "bad_event_detail"),
    (_move_review_event, "event_without_row"),
])
def test_checker_reports_direct_database_tampering(tamper, expected):
    with TestClient(app) as client:
        client.post("/api/v1/test/reset")
        full_workflow(client)
    with Session(main.engine) as session:
        tamper(session)
        session.commit()
    assert expected in {item["problem"] for item in problems()}


def test_checker_cli_exit_codes(monkeypatch, capsys):
    monkeypatch.setenv("DATABASE_URL", os.environ["DATABASE_URL"])
    with TestClient(app) as client:
        client.post("/api/v1/test/reset")
        full_workflow(client)
    assert audit_check.main() == 0
    assert json.loads(capsys.readouterr().out)["status"] == "ok"
    with Session(main.engine) as session:
        _edit_content(session)
        session.commit()
    assert audit_check.main() == 1
    report = json.loads(capsys.readouterr().out)
    assert report["status"] == "problems" and report["problems"][0]["problem"] == "content_hash_mismatch"
