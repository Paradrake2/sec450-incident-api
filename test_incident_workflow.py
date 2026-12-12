"""Product HTTP regression with a synthetic local provider fixture."""

from datetime import datetime
from hashlib import sha256

from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from audit_check import find_problems
from incident_analysis import AnalysisFailure
from incident_store import DisclosureRow
from incident_deadline import EASTERN, item_105_due_at
from incident_workflow_models import FilingDeadline
from main import create_incident_app
from test_session_auth import ORIGIN, _login, product


REPORT = "Synthetic incident interrupted the billing platform."
DETERMINED = "2025-11-24T15:30:00-05:00"


class FixtureGemini:
    engine = "gemini"
    model = "synthetic-fixture"

    def __init__(self):
        self.inputs = []
        self.draft_inputs = []
        self.before_draft = None
        self.fail_draft = True

    @staticmethod
    def finding(inputs):
        return {"text": "A billing interruption was reported.",
                "evidenceRefs": [{"evidenceId": inputs.evidence[0].id, "quote": inputs.evidence[0].content}]}

    def __call__(self, inputs):
        self.inputs.append(inputs)
        finding = self.finding(inputs)
        return {"incidentSummary": finding, "facts": [finding], "unknowns": [], "conflicts": [],
                "followUpQuestions": [], "materialityRecommendation": {
                    "potentiallyMaterial": True, "indicators": ["service_outage"], "rationale": finding,
                }}

    def draft(self, inputs):
        self.draft_inputs.append(inputs)
        if self.before_draft:
            self.before_draft()
        if self.fail_draft:
            raise AnalysisFailure("DISCLOSURE_TIMEOUT", "Synthetic timeout.")
        return {"nature": [self.finding(inputs)], "scope": [], "timing": [], "impact": [],
                "reviewQuestions": ["Confirm duration."]}


def test_invalid_materiality_time_can_be_corrected_by_recording_now(product):
    engine, _, _ = product
    app = create_incident_app(engine, auth_origin=ORIGIN, workflow_provider=None)
    with TestClient(app, base_url=ORIGIN) as client:
        login = _login(client)
        headers = {"Origin": ORIGIN, "X-CSRF-Token": login.json()["csrf_token"]}
        created = client.post("/api/v1/incidents", headers=headers, json={
            "title": "Synthetic past incident", "log": REPORT, "occurredAt": "2025-11-20T14:00:00Z",
        })
        assert created.status_code == 201
        path = "/api/v1/incidents/" + created.json()["id"]
        assert client.post(path + "/assessment", headers=headers).status_code == 200
        decision = {"decision": "MATERIAL", "reviewer": "reviewer", "evidenceRevision": 1,
                    "rationale": "Synthetic business impact for the walkthrough."}
        for invalid_time in ("2025-11-20T13:59:59Z", "2099-12-30T14:00:00Z"):
            response = client.post(path + "/review", headers=headers, json={**decision, "determinedAt": invalid_time})
            assert response.status_code == 400
            assert response.json()["error"] == "INVALID_DETERMINATION_TIME"
            assert client.get(path + "/reviews").json() == []
            assert client.get(path + "/workflow").json()["deadline"] is None
            assert all(event["action"] != "review.recorded" for event in client.get(path + "/audit").json())

        recorded = client.post(path + "/review", headers=headers, json=decision)
        assert recorded.status_code == 200, recorded.text
        assert recorded.json()["state"] == "MATERIAL_CONFIRMED"
        deadline = client.get(path + "/workflow").json()["deadline"]
        assert deadline["basis"] == "REVIEW_RECORDED"
        determined = datetime.fromisoformat(deadline["determinedAt"])
        assert determined == datetime.fromisoformat(recorded.json()["review"]["reviewedAt"])
        template = client.post(path + "/workflow/drafts", headers=headers, json={"evidenceRevision": 1, "mode": "TEMPLATE"})
        assert template.status_code == 200, template.text
        draft, = template.json()["drafts"]
        day = determined.astimezone(EASTERN).date()
        assert draft["document"]["cover"]["reportDate"] == f"{day:%B} {day.day}, {day.year}"


def test_omitting_revision_cannot_skip_product_screening(product):
    engine, _, _ = product
    app = create_incident_app(engine, auth_origin=ORIGIN, workflow_provider=None)
    with TestClient(app, base_url=ORIGIN) as client:
        login = _login(client)
        headers = {"Origin": ORIGIN, "X-CSRF-Token": login.json()["csrf_token"]}
        incident = client.post("/api/v1/incidents", headers=headers, json={
            "title": "Synthetic interruption", "log": REPORT, "occurredAt": "2025-11-20T14:00:00Z",
        })
        assert incident.status_code == 201, incident.text
        path = "/api/v1/incidents/" + incident.json()["id"]
        assert client.post(path + "/assessment", headers=headers).status_code == 200
        assert client.post(path + "/evidence", headers=headers, json={"content": "Scope expanded."}).status_code == 201
        decision = {"decision": "MATERIAL", "reviewer": "reviewer"}
        reject = client.post(path + "/review", headers=headers, json=decision)
        assert reject.status_code == 409 and reject.json()["error"] == "SCREENING_REQUIRED"
        assert client.get(path + "/reviews").json() == []
        assert client.get(path + "/workflow").json()["deadline"] is None
        assert client.post(path + "/assessment", headers=headers).status_code == 200
        assert client.post(path + "/review", headers=headers, json=decision).status_code == 200
        event, = [event for event in client.get(path + "/audit").json() if event["action"] == "review.recorded"]
        assert event["incidentId"] == incident.json()["id"]
        assert event["detail"]["evidenceRevision"] == 2


def test_materiality_clock_and_retrying_immutable_disclosure(product):
    engine, _, _ = product
    provider = FixtureGemini()
    app = create_incident_app(engine, auth_origin=ORIGIN, workflow_provider=provider)
    with TestClient(app, base_url=ORIGIN) as client:
        login = _login(client)
        assert login.status_code == 200
        headers = {"Origin": ORIGIN, "X-CSRF-Token": login.json()["csrf_token"]}
        new = client.post("/api/v1/incidents", headers=headers, json={
            "title": "Synthetic billing disruption", "log": REPORT, "occurredAt": "2025-11-20T14:00:00Z",
        })
        assert new.status_code == 201, new.text
        ident = new.json()["id"]
        incident = f"/api/v1/incidents/{ident}"
        workflow = incident + "/workflow"

        def post(path, body):
            return client.post(path, headers=headers, json=body)

        def get():
            response = client.get(workflow)
            assert response.status_code == 200, response.text
            assert response.headers["Cache-Control"] == "no-store"
            return response.json()

        assert get()["deadline"] is None
        analysed = post(workflow + "/analysis", {"evidenceRevision": 1})
        assert analysed.status_code == 200, analysed.text
        summary = analysed.json()["analysis"]
        assert summary["engine"] == "gemini" and summary["result"]["materialityRecommendation"]["potentiallyMaterial"]
        assert analysed.json()["canReview"] is True
        assert client.get(incident).json()["state"] == "POTENTIALLY_MATERIAL"
        assert get()["deadline"] is None

        def check_first_review_committed():
            with Session(engine) as session:
                deadline = session.get(FilingDeadline, ident)
                assert deadline is not None
                assert deadline.determined_at.date().isoformat() == "2025-11-24"

        provider.before_draft = check_first_review_committed
        review = post(incident + "/review", {"decision": "MATERIAL", "reviewer": "untrusted",
                                              "evidenceRevision": 1, "determinedAt": DETERMINED})
        assert review.status_code == 200, review.text
        assert review.json()["review"]["reviewer"] == "reviewer"
        state = get()
        assert state["deadline"]["dueAt"] == "2025-12-01T22:30:00+00:00"
        assert state["deadline"]["basis"] == "REVIEWER_SUPPLIED"
        assert state["draftGeneration"]["error"]["code"] == "DISCLOSURE_TIMEOUT"
        assert state["drafts"] == []

        provider.fail_draft = False
        retry = post(workflow + "/drafts", {"evidenceRevision": 1})
        assert retry.status_code == 200, retry.text
        original, = retry.json()["drafts"]
        assert original["engine"] == "gemini"
        assert "FORM 8-K" in original["text"] and "Item 1.05" in original["text"]
        assert REPORT not in original["text"]
        assert original["sourceMaterial"]["nature"][0]["evidenceRefs"][0]["quote"] == REPORT
        assert retry.json()["deadline"] == state["deadline"]

        base_draft = workflow + "/drafts/" + original["id"]
        revised = post(base_draft + "/revisions", {"text": "Synthetic revised Form 8-K working copy",
                                                     "reason": "Clarified the business impact",
                                                     "evidenceRevision": 1})
        assert revised.status_code == 200, revised.text
        version = revised.json()["drafts"][0]
        assert version["parentId"] == original["id"]
        checked = post(workflow + "/drafts/" + version["id"] + "/review", {
            "evidenceRevision": 1, "note": "Reviewed this version for the business team.",
        })
        assert checked.status_code == 200, checked.text
        assert checked.json()["drafts"][0]["reviewedBy"] == "reviewer"
        downloaded = post(base_draft + "/download", {})
        assert downloaded.status_code == 200 and downloaded.json()["text"] == original["text"]
        audit = client.get(incident + "/audit").json()
        exported, = [event for event in audit if event["action"] == "disclosure.downloaded"]
        assert exported["entityId"] == original["id"]
        assert exported["detail"]["sha256"] == sha256(original["text"].encode("utf-8")).hexdigest()

        edited = post(incident + "/evidence", {"content": "Synthetic evidence corrected.",
             "supersedesEvidenceId": provider.inputs[0].evidence[0].id, "reason": "Correction"})
        assert edited.status_code == 201, edited.text
        assert get()["reviewStale"] is True
        legacy = client.post(incident + "/disclosure", headers=headers)
        assert legacy.status_code == 409 and legacy.json()["error"] == "REVIEW_STALE"
        reaffirm = {"decision": "MATERIAL", "reviewer": "untrusted", "evidenceRevision": 2}
        stale = post(incident + "/review", reaffirm)
        assert stale.status_code == 409 and stale.json()["error"] == "SCREENING_REQUIRED"
        assert post(workflow + "/analysis", {"evidenceRevision": 2}).status_code == 200
        assert [entry.content for entry in provider.inputs[-1].evidence] == ["Synthetic evidence corrected."]
        assert post(incident + "/review", reaffirm).status_code == 200
        assert get()["deadline"] == state["deadline"]
        assert get()["reviewEvidenceRevision"] == 2
        assert len(client.get(incident + "/reviews").json()) == 2
        with Session(engine) as session:
            assert find_problems(session) == []
            session.get(DisclosureRow, original["id"]).draft = "Altered outside the application"
            session.commit()
            problems = find_problems(session)
            assert any(problem["problem"] == "draft_hash_mismatch" and problem["draftId"] == original["id"]
                       for problem in problems)


def test_baseline_deadline_skips_weekends_and_observed_edgar_holidays():
    assert item_105_due_at(datetime.fromisoformat("2026-07-02T23:00:00-04:00")).isoformat() == (
        "2026-07-09T17:30:00-04:00"
    )
    assert item_105_due_at(datetime.fromisoformat("2026-12-05T10:00:00-05:00")).isoformat() == (
        "2026-12-10T17:30:00-05:00"
    )


def test_below_threshold_still_needs_authorized_review_but_starts_no_clock(product):
    engine, _, _ = product

    class BelowThreshold(FixtureGemini):
        def __call__(self, inputs):
            result = super().__call__(inputs)
            result["materialityRecommendation"].update(potentiallyMaterial=False, indicators=[])
            return result

    provider = BelowThreshold()
    app = create_incident_app(engine, auth_origin=ORIGIN, workflow_provider=provider)
    with TestClient(app, base_url=ORIGIN) as client:
        assert client.get("/api/v1/incidents/synthetic/workflow").status_code == 401
        login = _login(client)
        headers = {"Origin": ORIGIN, "X-CSRF-Token": login.json()["csrf_token"]}
        incident = client.post("/api/v1/incidents", headers=headers, json={
            "title": "Scheduled maintenance",
            "log": "Authorized routine maintenance was completed.",
            "occurredAt": "2025-11-20T14:00:00Z",
        })
        assert incident.status_code == 201, incident.text
        path = "/api/v1/incidents/" + incident.json()["id"]
        response = client.post(path + "/workflow/analysis", headers=headers, json={"evidenceRevision": 1})
        assert response.status_code == 200, response.text
        assert response.json()["canReview"] and response.json()["deadline"] is None
        assert client.get(path).json()["state"] == "UNDER_REVIEW"
        decision = client.post(path + "/review", headers=headers, json={
            "decision": "NOT_MATERIAL", "reviewer": "synthetic", "evidenceRevision": 1,
            "rationale": "The evidence describes scheduled maintenance only.",
        })
        assert decision.status_code == 200, decision.text
        assert decision.json()["state"] == "NOT_MATERIAL"
        state = client.get(path + "/workflow").json()
        assert state["deadline"] is None and state["draftGeneration"] is None and state["drafts"] == []
        assert provider.draft_inputs == []


def test_draft_in_flight_cannot_publish_against_superseded_evidence(product):
    engine, _, _ = product
    provider = FixtureGemini()
    provider.fail_draft = False
    app = create_incident_app(engine, auth_origin=ORIGIN, workflow_provider=provider)
    with TestClient(app, base_url=ORIGIN) as client:
        login = _login(client)
        headers = {"Origin": ORIGIN, "X-CSRF-Token": login.json()["csrf_token"]}
        created = client.post("/api/v1/incidents", headers=headers, json={
            "title": "Synthetic billing interruption",
            "log": REPORT,
            "occurredAt": "2025-11-20T14:00:00Z",
        })
        assert created.status_code == 201, created.text
        path = "/api/v1/incidents/" + created.json()["id"]
        assert client.post(path + "/workflow/analysis", headers=headers, json={"evidenceRevision": 1}).status_code == 200

        def correct_during_generation():
            response = client.post(path + "/evidence", headers=headers, json={
                "content": "Synthetic correction from the service owner.",
                "supersedesEvidenceId": provider.inputs[0].evidence[0].id,
                "reason": "Corrected timing and affected service",
            })
            assert response.status_code == 201, response.text

        provider.before_draft = correct_during_generation
        review = client.post(path + "/review", headers=headers, json={
            "decision": "MATERIAL", "reviewer": "synthetic", "evidenceRevision": 1,
            "determinedAt": DETERMINED,
        })
        assert review.status_code == 200, review.text
        state = client.get(path + "/workflow").json()
        assert state["deadline"]["dueAt"] == "2025-12-01T22:30:00+00:00"
        assert state["reviewStale"] is True and state["evidenceRevision"] == 2
        assert state["drafts"] == []
        actions = [event["action"] for event in client.get(path + "/audit").json()]
        assert "disclosure.generation_superseded" in actions
