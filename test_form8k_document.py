"""Verify versioned form fields, PDF layout and authorized export."""

from hashlib import sha256
from io import BytesIO

from fastapi.testclient import TestClient
from pypdf import PdfReader
from sqlalchemy.orm import Session

from audit_check import find_problems
from incident_workflow_models import DraftVersion
from item_105_form import Form8KDocument, render_form_pdf
from main import create_incident_app
from test_incident_workflow import FixtureGemini, REPORT
from test_session_auth import ORIGIN, _login, product


def _pdf_pages(content):
    return [page.extract_text() for page in PdfReader(BytesIO(content)).pages]


def test_pdf_uses_sec_cover_fields_and_wraps_long_item_content():
    fields = Form8KDocument.model_validate({
        "cover": {"registrantName": "Example & Associates, Inc.", "reportDate": "December 8, 2026",
                  "incorporation": "Delaware", "commissionFileNumber": "000-45678",
                  "securities": [{"classTitle": "Common stock", "tradingSymbol": "EXMP", "exchange": "Nasdaq"}],
                  "solicitingMaterial": True},
        "item105": {"nature": ("Operations were disrupted. " * 120 + "\n\n") * 2 + "End of reported nature.",
                    "scope": "One & only one production network was affected.",
                    "timing": "Service resumed at noon.", "impact": "Staff resumed normal operations."},
        "signature": {"registrant": "Example & Associates, Inc.", "by": "/s/ Alex Example",
                      "name": "Alex Example", "title": "Chief Financial Officer"},
    })
    pages = _pdf_pages(render_form_pdf(fields))
    assert len(pages) >= 3
    assert "FORM 8-K" in pages[0] and "December 8, 2026" in pages[0]
    assert "Example & Associates, Inc." in pages[0] and "EXMP" in pages[0]
    assert "[x] Soliciting material" in " ".join(pages[0].split())
    assert "Item 1.05 Material Cybersecurity Incidents." in pages[1]
    text = "\n".join(pages)
    assert "End of reported nature." in text
    assert "One & only one production network was affected." in text
    assert "Service resumed at noon." in text and "Chief Financial Officer" in text
    assert all("DRAFT FOR BUSINESS AND LEGAL REVIEW" in page for page in pages)


def test_structured_revision_preserves_original_and_downloads_archived_pdf(product):
    engine, _, _ = product
    provider = FixtureGemini()
    provider.fail_draft = False
    app = create_incident_app(engine, auth_origin=ORIGIN, workflow_provider=provider)
    with TestClient(app, base_url=ORIGIN) as client:
        login = _login(client)
        headers = {"Origin": ORIGIN, "X-CSRF-Token": login.json()["csrf_token"]}
        incident = client.post("/api/v1/incidents", headers=headers, json={
            "title": "Synthetic operations outage", "log": REPORT, "occurredAt": "2025-11-20T14:00:00Z",
        })
        assert incident.status_code == 201
        path = "/api/v1/incidents/" + incident.json()["id"]
        workflow = path + "/workflow"
        analysis = client.post(workflow + "/analysis", headers=headers, json={"evidenceRevision": 1})
        assert analysis.status_code == 200
        review = client.post(path + "/review", headers=headers, json={
            "decision": "MATERIAL", "reviewer": "synthetic", "evidenceRevision": 1,
            "determinedAt": "2025-11-24T02:30:00Z",
        })
        assert review.status_code == 200
        original, = client.get(workflow).json()["drafts"]
        assert original["document"]["cover"]["registrantName"] == ""
        assert original["document"]["cover"]["reportDate"] == "November 23, 2025"
        assert original["document"]["item105"]["nature"] == "A billing interruption was reported."
        assert original["sourceMaterial"]["nature"][0]["evidenceRefs"][0]["quote"] == REPORT
        pdf_url = workflow + "/drafts/" + original["id"] + "/pdf"
        original_pdf = client.post(pdf_url, headers=headers, json={})
        assert original_pdf.status_code == 200
        assert original_pdf.headers["content-type"] == "application/pdf"
        assert original_pdf.headers["content-disposition"].startswith("attachment; filename=")
        original_pages = _pdf_pages(original_pdf.content)
        assert "November 23, 2025" in original_pages[0]
        assert REPORT not in "\n".join(original_pages)

        fields = original["document"]
        fields["cover"]["registrantName"] = "Reviewed Fictional Company"
        fields["cover"]["reportDate"] = "November 22, 2025"
        fields["item105"]["impact"] = "Customer billing resumed later that day."
        fields["signature"]["name"] = "Synthetic Signing Officer"
        revise = workflow + "/drafts/" + original["id"] + "/revisions"
        revision = {"reason": "Completed the cover and updated business impact", "evidenceRevision": 1}
        assert client.post(revise, headers=headers, json={**revision, "document": fields, "text": "ambiguous"}).status_code == 400
        edited = client.post(revise, headers=headers, json={**revision, "document": fields})
        assert edited.status_code == 200
        current, previous = edited.json()["drafts"]
        assert previous["document"]["cover"]["registrantName"] == ""
        assert previous["document"]["cover"]["reportDate"] == "November 23, 2025"
        assert current["parentId"] == previous["id"] == original["id"]
        assert current["document"] == fields
        archived = client.post(pdf_url, headers=headers, json={})
        assert archived.content == original_pdf.content
        new_url = workflow + "/drafts/" + current["id"] + "/pdf"
        new_pdf = client.post(new_url, headers=headers, json={})
        assert new_pdf.status_code == 200
        new_pages = _pdf_pages(new_pdf.content)
        assert len(new_pages) == 2
        assert "Reviewed Fictional Company" in new_pages[0] and "November 22, 2025" in new_pages[0]
        assert "Customer billing resumed later that day." in new_pages[1]
        assert "Synthetic Signing Officer" in new_pages[1]
        downloads = [event for event in client.get(path + "/audit").json()
                     if event["action"] == "disclosure.downloaded" and event["entityId"] == current["id"]]
        assert downloads[0]["detail"]["format"] == "pdf"
        assert downloads[0]["detail"]["pdfSha256"] == sha256(new_pdf.content).hexdigest()

        with TestClient(app, base_url=ORIGIN) as anonymous:
            assert anonymous.post(new_url, json={}).status_code == 401
        with Session(engine) as session:
            assert find_problems(session) == []
            session.get(DraftVersion, current["id"]).form_pdf = b"not the saved review copy"
            session.commit()
            assert any(item["problem"] == "draft_pdf_hash_mismatch" for item in find_problems(session))

        raw_revision = client.post(workflow + "/drafts/" + current["id"] + "/revisions", headers=headers,
                                   json={**revision, "text": "Preserved compatibility for text-only callers"})
        assert raw_revision.status_code == 200
        raw = raw_revision.json()["drafts"][0]
        assert raw["document"] is None
        raw_url = workflow + "/drafts/" + raw["id"]
        assert client.post(raw_url + "/pdf", headers=headers, json={}).status_code == 409
        assert client.post(raw_url + "/download", headers=headers, json={}).json()["text"] == raw["text"]
