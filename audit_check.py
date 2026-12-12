"""Read-only consistency check of evidence revisions and the audit trail.

    python -m audit_check     # prints a JSON report; exit 1 if any problem

Verifies what the application guarantees: contiguous revisions, valid
correction links, stored hashes that match content, and an audit event for
every audited row. Revision 1 rows may predate the audit trail (startup
backfill), so they are not required to have an event. Without a hash chain,
an edit that keeps every row mutually consistent is not detectable.
"""

from collections import defaultdict
from hashlib import sha256
from json import JSONDecodeError, dumps, loads
import os
from pathlib import Path
import sys

from dotenv import dotenv_values
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session

from evidence_store import AuditEventRow, EvidenceRow
from incident_store import DisclosureRow, IncidentRow, ReviewRow
from incident_workflow_models import DraftVersion

EVIDENCE_EVENTS = {"incident.created", "evidence.added", "evidence.corrected"}


def find_problems(session: Session) -> list[dict]:
    problems = []

    def bad(problem, **where):
        problems.append({"problem": problem, **where})

    rows = session.scalars(select(EvidenceRow).order_by(EvidenceRow.incident_id, EvidenceRow.revision)).all()
    by_id = {row.id: row for row in rows}
    by_incident = defaultdict(list)
    for row in rows:
        by_incident[row.incident_id].append(row)
    incident_ids = set(session.scalars(select(IncidentRow.id)))

    for ident in sorted(incident_ids - by_incident.keys()):
        bad("missing_revision_one", incidentId=ident)
    for ident, items in by_incident.items():
        if [row.revision for row in items] != list(range(1, len(items) + 1)):
            bad("revision_gap", incidentId=ident)
        first = items[0]
        if first.revision == 1 and (first.kind not in ("submitted_log", "source_report") or first.supersedes_id):
            bad("bad_revision_one", evidenceId=first.id)
    for row in rows:
        if sha256(row.content.encode("utf-8")).hexdigest() != row.content_sha256:
            bad("content_hash_mismatch", evidenceId=row.id)
        if row.supersedes_id is not None:
            target = by_id.get(row.supersedes_id)
            if target is None or target.incident_id != row.incident_id or target.revision >= row.revision:
                bad("bad_supersedes", evidenceId=row.id)
            if not (row.reason or "").strip():
                bad("correction_without_reason", evidenceId=row.id)

    audited = set()
    for event in session.scalars(select(AuditEventRow)):
        try:
            detail = loads(event.detail)
        except (TypeError, JSONDecodeError):
            detail = None
        if not isinstance(detail, dict):
            bad("bad_event_detail", eventId=event.id)
            continue
        if event.incident_id is not None and event.incident_id not in incident_ids:
            bad("event_for_unknown_incident", eventId=event.id)
        if event.action in EVIDENCE_EVENTS:
            audited.add(event.entity_id)
            row = by_id.get(event.entity_id)
            if row is None or row.incident_id != event.incident_id or row.content_sha256 != detail.get("contentSha256"):
                bad("event_evidence_mismatch", eventId=event.id)
        elif event.action == "report.imported" and detail.get("evidenceId") is not None:
            evidence_id = detail["evidenceId"]
            row = by_id.get(evidence_id) if isinstance(evidence_id, str) else None
            if row is None or row.incident_id != event.incident_id:
                bad("event_evidence_mismatch", eventId=event.id)
            else:
                audited.add(evidence_id)
        elif event.action == "review.recorded":
            review = session.get(ReviewRow, event.entity_id)
            if review is None or review.incident_id != event.incident_id:
                bad("event_without_row", eventId=event.id)
        elif event.action in {"disclosure.generated", "disclosure.revised", "disclosure.reviewed", "disclosure.downloaded"}:
            draft = session.get(DisclosureRow, event.entity_id)
            if draft is None or draft.incident_id != event.incident_id:
                bad("event_without_row", eventId=event.id)
            else:
                if "sha256" in detail and sha256(draft.draft.encode("utf-8")).hexdigest() != detail["sha256"]:
                    bad("draft_hash_mismatch", eventId=event.id, draftId=draft.id)
                if "formSha256" in detail or "pdfSha256" in detail:
                    version = session.get(DraftVersion, draft.id)
                    if "formSha256" in detail and (
                        version is None or version.form_data is None
                        or sha256(version.form_data.encode("utf-8")).hexdigest() != detail["formSha256"]
                    ):
                        bad("draft_form_hash_mismatch", eventId=event.id, draftId=draft.id)
                    if "pdfSha256" in detail and (
                        version is None or version.form_pdf is None
                        or sha256(version.form_pdf).hexdigest() != detail["pdfSha256"]
                    ):
                        bad("draft_pdf_hash_mismatch", eventId=event.id, draftId=draft.id)
    for row in rows:
        if row.revision > 1 and row.id not in audited:
            bad("unaudited_evidence", evidenceId=row.id)
    return problems


def main(argv=None):
    file_values = dotenv_values(Path(__file__).resolve().with_name(".env"))
    raw_url = os.environ.get("DATABASE_URL") or file_values.get("DATABASE_URL")
    if not raw_url:
        print(dumps({"status": "error", "error": "DATABASE_URL must be set"}))
        return 2
    if raw_url.startswith("postgres://"):
        raw_url = "postgresql://" + raw_url[len("postgres://"):]
    engine = create_engine(raw_url, pool_pre_ping=True)
    try:
        with Session(engine) as session:
            problems = find_problems(session)
    finally:
        engine.dispose()
    print(dumps({"status": "problems" if problems else "ok", "problems": problems}, indent=2))
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
