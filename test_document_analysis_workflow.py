from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from json import loads
from threading import Event

from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import Session

from incident_analysis import AnalysisFailure
from incident_workflow_models import AnalysisRun
from main import create_incident_app
from test_session_auth import ORIGIN, _login, product


class DocumentProvider:
    engine = "gemini"
    model = "synthetic-documents"

    def __init__(self):
        self.calls = []
        self.failure = None
        self.on_call = None

    def __call__(self, inputs):
        self.calls.append(inputs)
        if self.on_call is not None:
            self.on_call()
        if self.failure is not None:
            raise self.failure
        documents = [{"evidenceId": source.id,
                      "summary": {"text": "Synthetic document analysis.", "evidenceRefs": [
                          {"evidenceId": source.id, "quote": source.content[:40]},
                      ]}, "facts": []} for source in inputs.evidence]
        summary = documents[0]["summary"]
        return {"incidentSummary": summary, "facts": [], "unknowns": [], "conflicts": [], "followUpQuestions": [],
                "materialityRecommendation": {"potentiallyMaterial": False, "indicators": [], "rationale": summary},
                "documents": documents}


def _login_for_posts(client):
    response = _login(client)
    assert response.status_code == 200
    return {"Origin": ORIGIN, "X-CSRF-Token": response.json()["csrf_token"]}


def _submit(client, headers):
    response = client.post("/api/v1/incidents", headers=headers, json={
        "title": "Synthetic intake", "log": "Initial synthetic evidence.", "occurredAt": "2025-11-20T14:00:00Z",
    })
    assert response.status_code == 201, response.text
    return response.json()["id"]


def test_opted_in_intake_commits_before_ai_runs_and_analysis_precedes_review(product):
    engine, _, _ = product
    provider = DocumentProvider()
    entered, release = Event(), Event()

    def hold_provider():
        entered.set()
        assert release.wait(10)

    provider.on_call = hold_provider
    app = create_incident_app(engine, auth_origin=ORIGIN, workflow_provider=provider, workflow_auto_analysis=True)
    with TestClient(app, base_url=ORIGIN) as client, ThreadPoolExecutor(max_workers=1) as pool:
        headers = _login_for_posts(client)
        submitted = pool.submit(_submit, client, headers)
        try:
            assert entered.wait(10)
            ident = client.get("/api/v1/incidents").json()[0]["id"]
            path = f"/api/v1/incidents/{ident}"
            body = client.get(path + "/workflow").json()
            assert body["aiAutoAnalysisEnabled"] is True
            assert body["analysis"]["status"] == "running"
            assert body["canReview"] is False
            duplicate = client.post(path + "/workflow/analysis", headers=headers, json={"evidenceRevision": 1})
            assert duplicate.status_code == 409
            assert duplicate.json()["error"] == "ANALYSIS_RUNNING"
        finally:
            release.set()
        assert submitted.result(timeout=10) == ident
        settled = client.get(path + "/workflow").json()
        assert settled["analysis"]["status"] == "completed"
        assert settled["canReview"] is True
        assert settled["deadline"] is None
        evidence_id = client.get(path + "/evidence").json()[0]["id"]
        assert settled["analysis"]["result"]["documents"][0]["evidenceId"] == evidence_id


def test_corrections_reanalyse_only_active_documents_and_preserve_prior_runs(product):
    engine, _, _ = product
    provider = DocumentProvider()
    with TestClient(create_incident_app(engine, auth_origin=ORIGIN, workflow_provider=provider,
                                      workflow_auto_analysis=True), base_url=ORIGIN) as client:
        headers = _login_for_posts(client)
        ident = _submit(client, headers)
        path = f"/api/v1/incidents/{ident}"
        initial = provider.calls[0].evidence[0].id
        note = client.post(path + "/evidence", headers=headers, json={"content": "Independent synthetic note."})
        assert note.status_code == 201, note.text
        corrected = client.post(path + "/evidence", headers=headers, json={
            "content": "Correction to original synthetic evidence.", "supersedesEvidenceId": initial,
            "reason": "Corrected initial synthetic statement.",
        })
        assert corrected.status_code == 201, corrected.text
        correction_id = corrected.json()["id"]
        note_id = note.json()["id"]
        body = client.get(path + "/workflow").json()
        assert body["analysis"]["evidenceRevision"] == 3
        assert {doc["evidenceId"] for doc in body["analysis"]["result"]["documents"]} == {note_id, correction_id}
        assert [entry.id for entry in provider.calls[-1].evidence] == [note_id, correction_id]
        with Session(engine) as session:
            earlier = session.scalar(select(AnalysisRun).where(AnalysisRun.incident_id == ident, AnalysisRun.revision == 1))
            assert loads(earlier.result)["documents"][0]["evidenceId"] == initial


def test_failed_and_interrupted_analysis_can_be_retried(product):
    engine, _, _ = product
    provider = DocumentProvider()
    provider.failure = AnalysisFailure("ANALYSIS_TIMEOUT", "Synthetic provider interruption.")
    with TestClient(create_incident_app(engine, auth_origin=ORIGIN, workflow_provider=provider,
                                      workflow_auto_analysis=True), base_url=ORIGIN) as client:
        headers = _login_for_posts(client)
        ident = _submit(client, headers)
        path = f"/api/v1/incidents/{ident}/workflow"
        failed = client.get(path).json()
        assert failed["analysis"]["error"]["code"] == "ANALYSIS_TIMEOUT"
        assert failed["analysis"]["result"] is None
        assert failed["canReview"] is False
        with Session(engine) as session, session.begin():
            session.add(AnalysisRun(id="interrupted-run", incident_id=ident, revision=1, engine=provider.engine,
                                    model=provider.model, created_at=datetime.now(timezone.utc) - timedelta(minutes=5)))
            failed_run = session.get(AnalysisRun, failed["analysis"]["id"])
            failed_run.created_at = datetime.now(timezone.utc) - timedelta(minutes=10)
        assert client.get(path).json()["analysis"]["error"]["code"] == "ANALYSIS_INTERRUPTED"
        provider.failure = None
        recovered = client.post(path + "/analysis", headers=headers, json={"evidenceRevision": 1})
        assert recovered.status_code == 200, recovered.text
        assert recovered.json()["analysis"]["status"] == "completed"


def test_provider_configuration_alone_keeps_ingest_egress_explicit(product, monkeypatch):
    monkeypatch.delenv("PRODUCT_AI_AUTO_ANALYSIS", raising=False)
    engine, _, _ = product
    provider = DocumentProvider()
    with TestClient(create_incident_app(engine, auth_origin=ORIGIN, workflow_provider=provider), base_url=ORIGIN) as client:
        ident = _submit(client, _login_for_posts(client))
        body = client.get(f"/api/v1/incidents/{ident}/workflow").json()
        assert body["aiEnabled"] is True and body["aiAutoAnalysisEnabled"] is False
        assert body["analysis"] is None and not provider.calls
