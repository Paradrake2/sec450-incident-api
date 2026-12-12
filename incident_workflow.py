"""Product workflow on the release candidate's incident, evidence and audit store."""

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from hashlib import sha256
from json import dumps, loads
import logging
from typing import Literal
from uuid import uuid4

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator
from sqlalchemy import delete, select, update
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from auth.permissions import read_access, review_access
from evidence_store import AuditEventRow, EvidenceRow, current_revision, record_event
from incident_analysis import AnalysisFailure, AnalysisInput, EvidenceSource, validate_analysis, validate_disclosure
from incident_deadline import EASTERN, deadline_view, item_105_due_at
from incident_store import DisclosureRow, IncidentRow, ReviewRow
from incident_workflow_models import AnalysisRun, DraftGeneration, DraftVersion, FilingDeadline
from item_105_form import Form8KDocument, initial_document, render_form_pdf, render_item_105
from triage import assess_log

log = logging.getLogger(__name__)
LEASE = timedelta(minutes=2)


@dataclass(frozen=True)
class _AnalysisJob:
    id: str
    incident_id: str
    revision: int
    username: str
    actor_id: str | None


def reject(status, code, message):
    raise HTTPException(status, {"error": code, "message": message})


def now():
    return datetime.now(timezone.utc)


def _utc(value):
    return value.astimezone(timezone.utc) if value.tzinfo else value.replace(tzinfo=timezone.utc)


def _stamp(value):
    return _utc(value).isoformat() if value is not None else None


def _incident(session, incident_id):
    row = session.get(IncidentRow, incident_id)
    if row is None:
        reject(404, "INCIDENT_NOT_FOUND", "No incident exists with the supplied identifier")
    return row


def lock_incident(session, incident_id):
    # Same parent-row write lock as canonical evidence appends and Team 102
    # imports. A no-op UPDATE also serializes writers on SQLite.
    changed = session.execute(update(IncidentRow).where(IncidentRow.id == incident_id)
                              .values(title=IncidentRow.title).execution_options(synchronize_session=False))
    if changed.rowcount != 1:
        reject(404, "INCIDENT_NOT_FOUND", "No incident exists with the supplied identifier")
    row = _incident(session, incident_id)
    session.refresh(row)
    return row


def _require_revision(session, row, revision):
    if current_revision(session, row.id) != revision:
        reject(409, "STALE_EVIDENCE", "Evidence changed since you opened this incident. Refresh and review again.")
    if row.state == "CLOSED":
        reject(409, "INVALID_STATE", "Closed incidents cannot be modified")


def _sources(session, incident_id, revision):
    entries = session.scalars(select(EvidenceRow).where(
        EvidenceRow.incident_id == incident_id, EvidenceRow.revision <= revision,
    ).order_by(EvidenceRow.revision)).all()
    superseded = {entry.supersedes_id for entry in entries if entry.supersedes_id}
    return [entry for entry in entries if entry.id not in superseded]


def snapshot(session, row, revision):
    return AnalysisInput(title=row.title, summary="", evidence=tuple(
        EvidenceSource(id=entry.id, title=entry.kind.replace("_", " "), content=entry.content)
        for entry in _sources(session, row.id, revision)
    ))


def assessment_revision(session, incident_id):
    events = session.scalars(select(AuditEventRow.detail).where(
        AuditEventRow.incident_id == incident_id, AuditEventRow.action == "incident.assessed",
    ))
    # Before this feature, deterministic assessment always assessed the
    # original log, which is evidence revision one.
    return max((loads(item).get("evidenceRevision", 1) for item in events), default=None)


def _assessment(session, row, revision, recommendation=None):
    value = assess_log("\n\n".join(entry.content for entry in _sources(session, row.id, revision)))
    if recommendation is not None:
        flagged = recommendation["potentiallyMaterial"]
        value["potentiallyMaterial"] = value["potentiallyMaterial"] or flagged
        value["explanation"] = (
            f"AI recommendation: {'potentially material' if flagged else 'not flagged'}. "
            f"Rules: {value['explanation']}"
        )
        value["indicators"] = list(dict.fromkeys(value["indicators"] + recommendation["indicators"]))
    return value


def save_assessment(session, row, revision, actor, recommendation=None):
    value = _assessment(session, row, revision, recommendation)
    previous = row.state
    if row.state in {"RECEIVED", "POTENTIALLY_MATERIAL", "UNDER_REVIEW"}:
        row.state = "POTENTIALLY_MATERIAL" if value["potentiallyMaterial"] else "UNDER_REVIEW"
    row.assessment = dumps(value)
    record_event(session, "incident.assessed", row.id, actor=actor, fromState=previous, toState=row.state,
                 potentiallyMaterial=value["potentiallyMaterial"], evidenceRevision=revision,
                 engine="combined-advisory" if recommendation is not None else "rules")
    return value


def _review_context(session, incident_id):
    # The event is part of the canonical review transaction and carries its
    # evidence revision. Historical decisions without events stay readable.
    entries = session.execute(select(ReviewRow, AuditEventRow.detail).outerjoin(
        AuditEventRow, (AuditEventRow.action == "review.recorded") & (AuditEventRow.entity_id == ReviewRow.id),
    ).where(ReviewRow.incident_id == incident_id))
    choices = [(review, loads(details).get("evidenceRevision") if details else None) for review, details in entries]
    return max(choices, key=lambda item: (item[1] or 0, item[0].decision == "MATERIAL",
                                          item[0].reviewed_at, item[0].id), default=(None, None))


def review_is_stale(session, incident_id, revision):
    review, reviewed_revision = _review_context(session, incident_id)
    return bool(review and reviewed_revision != revision)


def _legacy_first_material(session, incident_id):
    return session.scalar(select(ReviewRow).where(
        ReviewRow.incident_id == incident_id, ReviewRow.decision == "MATERIAL",
    ).order_by(ReviewRow.reviewed_at, ReviewRow.id).limit(1))


def record_deadline(session, row, review_id, recorded, determined):
    previous = session.get(FilingDeadline, row.id)
    legacy = _legacy_first_material(session, row.id)
    if previous or legacy:
        if determined is not None:
            reject(400, "INVALID_DETERMINATION_TIME", "Enter a determination time only for the first material review")
        return None, {}
    try:
        at = _utc(determined) if determined is not None else recorded
        if not _utc(row.occurred_at) <= at <= recorded:
            reject(400, "INVALID_DETERMINATION_TIME", "Determine materiality between incident occurrence and the present")
        due = _utc(item_105_due_at(at))
    except (OverflowError, ValueError):
        reject(400, "INVALID_DETERMINATION_TIME", "Enter a determination time within the supported date range")
    tracked = FilingDeadline(incident_id=row.id, review_id=review_id, determined_at=at, due_at=due,
                             basis="REVIEWER_SUPPLIED" if determined is not None else "REVIEW_RECORDED")
    return tracked, {"determinedAt": _stamp(at), "dueAt": _stamp(due)}


def _deadline(session, incident_id):
    tracked = session.get(FilingDeadline, incident_id)
    if tracked is not None:
        return {**deadline_view(tracked.determined_at, tracked.due_at, as_of=now()),
                "reviewId": tracked.review_id, "basis": tracked.basis}
    legacy = _legacy_first_material(session, incident_id)
    if legacy is None:
        return None
    return {**deadline_view(legacy.reviewed_at, item_105_due_at(legacy.reviewed_at), as_of=now()),
            "reviewId": legacy.id, "basis": "LEGACY_REVIEW_RECORDED"}


def _drafts(session, incident_id):
    return session.execute(select(DisclosureRow, DraftVersion).outerjoin(
        DraftVersion, DraftVersion.draft_id == DisclosureRow.id,
    ).where(DisclosureRow.incident_id == incident_id).order_by(
        DisclosureRow.generated_at.desc(), DisclosureRow.id.desc(),
    )).all()


def _current_draft(drafts, revision, review_id):
    versions = [version for _, version in drafts
                if version is not None and version.revision == revision and version.review_id == review_id]
    parents = {version.parent_id for version in versions if version.parent_id}
    return next((version.draft_id for version in versions if version.draft_id not in parents), None)


def _generation_view(session, row, review, reviewed_revision, revision, drafts):
    if row.state != "MATERIAL_CONFIRMED" or review is None or reviewed_revision != revision:
        return None
    if _current_draft(drafts, revision, review.id):
        return {"status": "COMPLETED", "error": None, "retryAvailableAt": None}
    attempt = session.get(DraftGeneration, review.id)
    if attempt is None:
        return {"status": "PENDING", "error": None, "retryAvailableAt": None}
    if _active(attempt):
        return {"status": "RUNNING", "error": None, "retryAvailableAt": _stamp(attempt.lease_until)}
    failure = ({"code": attempt.error_code, "message": attempt.error_message} if attempt.status == "FAILED" else
               {"code": "DRAFT_INTERRUPTED", "message": "Draft generation was interrupted. You can retry."})
    return {"status": "FAILED", "error": failure, "retryAvailableAt": None}


def _analysis_in_progress(run):
    return run.result is None and run.error_code is None and _utc(run.created_at) + LEASE > now()


def _analysis_view(run, revision):
    if run is None:
        return None
    if run.result is not None:
        state, error = "completed", None
    elif run.error_code:
        state = "failed"
        error = {"code": run.error_code, "message": run.error_message}
    elif _analysis_in_progress(run):
        state, error = "running", None
    else:
        state = "failed"
        error = {"code": "ANALYSIS_INTERRUPTED", "message": "Analysis was interrupted. You can retry."}
    return {
        "id": run.id, "status": state, "engine": run.engine, "model": run.model,
        "evidenceRevision": run.revision, "createdAt": _stamp(run.created_at),
        "stale": run.revision != revision, "result": loads(run.result) if run.result else None, "error": error,
    }


def detail(session, incident_id, provider, *, auto_analysis=False):
    row = _incident(session, incident_id)
    revision = current_revision(session, incident_id)
    review, reviewed_revision = _review_context(session, incident_id)
    drafts = _drafts(session, incident_id)
    latest = _current_draft(drafts, revision, review.id) if review else None
    drafts.sort(key=lambda item: item[0].id != latest)
    run = session.scalar(select(AnalysisRun).where(AnalysisRun.incident_id == incident_id).order_by(
        AnalysisRun.created_at.desc(), AnalysisRun.id.desc(),
    ).limit(1))
    reviewed_stale = bool(review and reviewed_revision != revision)
    return {
        "evidenceRevision": revision, "reviewEvidenceRevision": reviewed_revision, "reviewStale": reviewed_stale,
        "canReview": assessment_revision(session, incident_id) == revision,
        "aiEnabled": provider is not None, "aiProvider": provider.engine if provider else None,
        "aiAutoAnalysisEnabled": auto_analysis,
        "aiDraftsEnabled": callable(getattr(provider, "draft", None)),
        "analysis": _analysis_view(run, revision), "deadline": _deadline(session, incident_id),
        "draftGeneration": _generation_view(session, row, review, reviewed_revision, revision, drafts),
        "drafts": [{
            "id": draft.id, "text": draft.draft, "generatedAt": _stamp(draft.generated_at), "final": False,
            "kind": version.kind if version else "GENERATED", "engine": version.engine if version else None,
            "model": version.model if version else None, "reason": version.reason if version else None,
            "parentId": version.parent_id if version else None, "actorName": version.actor if version else None,
            "evidenceRevision": version.revision if version else None, "isLatest": draft.id == latest,
            "stale": version is None or version.revision != revision or reviewed_stale,
            "reviewedBy": version.reviewed_by if version else None, "reviewNote": version.review_note if version else None,
            "reviewedAt": _stamp(version.reviewed_at) if version else None,
            "sourceMaterial": loads(version.source_material) if version and version.source_material else None,
            "document": loads(version.form_data) if version and version.form_data else None,
        } for draft, version in drafts],
    }


def _active(generation):
    return bool(generation and generation.status == "RUNNING" and _utc(generation.lease_until) > now())


def _draft_context(session, row, revision):
    _require_revision(session, row, revision)
    review, reviewed_revision = _review_context(session, row.id)
    if row.state != "MATERIAL_CONFIRMED" or review is None or review.decision != "MATERIAL":
        reject(409, "MATERIAL_REVIEW_REQUIRED", "Record a material human review before drafting")
    if reviewed_revision != revision:
        reject(409, "REVIEW_STALE", "Review the current evidence before drafting")
    return review


def _save_draft(session, row, review, revision, actor, *, engine, model=None, source=None,
                text=None, document=None, parent=None, reason=None, attempt_id=None):
    form_hashes = {}
    form_json, form_pdf = None, None
    if text is None:
        if document is None:
            deadline = session.get(FilingDeadline, row.id)
            if deadline is not None:
                determined_at = deadline.determined_at
            else:
                first_review = _legacy_first_material(session, row.id) or review
                determined_at = first_review.reviewed_at
            day = _utc(determined_at).astimezone(EASTERN).date()
            document = initial_document(source, report_date=f"{day:%B} {day.day}, {day.year}")
        text = render_item_105(document)
        form_json = document.model_dump_json()
        form_pdf = render_form_pdf(document)
        form_hashes = {"formSha256": sha256(form_json.encode("utf-8")).hexdigest(),
                       "pdfSha256": sha256(form_pdf).hexdigest()}
    saved = DisclosureRow(id=str(uuid4()), incident_id=row.id, final=False, draft=text, generated_at=now())
    session.add(saved)
    session.flush()
    session.add(DraftVersion(draft_id=saved.id, review_id=review.id, revision=revision, actor=actor.username,
                             engine=engine, model=model, source_material=dumps(source) if source is not None else None,
                             form_data=form_json, form_pdf=form_pdf,
                             parent_id=parent, kind="EDITED" if parent else "GENERATED", reason=reason))
    record_event(session, "disclosure.revised" if parent else "disclosure.generated", row.id, entity_id=saved.id,
                 actor=actor.username, actorId=str(actor.id), evidenceRevision=revision, reviewId=review.id,
                 parentId=parent, engine=engine, model=model, attemptId=attempt_id, reason=reason,
                 sha256=sha256(saved.draft.encode("utf-8")).hexdigest(), **form_hashes)
    return saved


def _provider_result(provider_call, validate, inputs, error_code):
    try:
        value = validate(provider_call(inputs), inputs)
        return value.model_dump(mode="json", by_alias=True), None
    except AnalysisFailure as exc:
        return None, exc
    except Exception as exc:
        log.error("incident workflow provider failed type=%s", type(exc).__name__)
        return None, AnalysisFailure(error_code, "The AI provider could not complete this request.")


def reserve_analysis(session, incident_id, revision, provider, *, username, actor_id=None, automatic=False):
    """Reserve one run while the caller holds the incident write lock."""
    latest = session.scalar(select(AnalysisRun).where(
        AnalysisRun.incident_id == incident_id, AnalysisRun.revision == revision,
    ).order_by(AnalysisRun.created_at.desc(), AnalysisRun.id.desc()).limit(1))
    if latest is not None and _analysis_in_progress(latest):
        if automatic:
            return None
        reject(409, "ANALYSIS_RUNNING", "Analysis of this evidence is already in progress")
    if automatic and latest is not None:
        return None
    job = _AnalysisJob(str(uuid4()), incident_id, revision, username, actor_id)
    session.add(AnalysisRun(id=job.id, incident_id=incident_id, revision=revision,
                            engine=provider.engine, model=provider.model, created_at=now()))
    record_event(session, "analysis.queued", incident_id, entity_id=job.id, actor=username,
                 actorId=actor_id, evidenceRevision=revision, engine=provider.engine, model=provider.model,
                 trigger="intake" if automatic else "reviewer")
    return job


def _result_for_revision(session, job, provider):
    row = session.get(IncidentRow, job.incident_id)
    if row is None or row.state == "CLOSED" or current_revision(session, job.incident_id) != job.revision:
        return None, AnalysisFailure("ANALYSIS_SUPERSEDED", "Evidence changed before analysis could complete.")
    inputs = snapshot(session, row, job.revision)
    session.rollback()
    return _provider_result(provider, validate_analysis, inputs, "ANALYSIS_PROVIDER_UNAVAILABLE")


def run_reserved_analysis(database, job, provider, *, reauthorize=None):
    with Session(database) as session:
        run = session.get(AnalysisRun, job.id)
        if run is None or not _analysis_in_progress(run):
            return
        result, failure = _result_for_revision(session, job, provider)
        if reauthorize is not None:
            reauthorize()
        # Clear any read transaction before taking the incident write lock.
        session.rollback()
        row = lock_incident(session, job.incident_id)
        run = session.get(AnalysisRun, job.id)
        if run is None or not _analysis_in_progress(run):
            return
        if row.state == "CLOSED" or current_revision(session, row.id) != job.revision:
            result, failure = None, AnalysisFailure("ANALYSIS_SUPERSEDED", "Evidence changed before analysis could complete.")
        run.result = dumps(result) if result is not None else None
        run.error_code = failure.code if failure else None
        run.error_message = str(failure) if failure else None
        record_event(session, "analysis.failed" if failure else "analysis.completed", row.id, entity_id=job.id,
                     actor=job.username, actorId=job.actor_id, evidenceRevision=job.revision,
                     engine=provider.engine, model=provider.model, errorCode=run.error_code)
        if result is not None:
            save_assessment(session, row, job.revision, job.username, result["materialityRecommendation"])
        session.commit()


def run_automatic_analysis(database, job, provider):
    """A missing or interrupted run stays recoverable through the workflow UI."""
    try:
        run_reserved_analysis(database, job, provider)
    except (HTTPException, SQLAlchemyError) as exc:
        log.warning("automatic incident analysis stopped: %s", type(exc).__name__)


def queue_automatic_analysis(request, session, background, incident_id, revision, actor):
    provider = getattr(request.app.state, "incident_analysis_provider", None)
    if actor is None or provider is None or not getattr(request.app.state, "incident_analysis_automatic", False):
        return
    job = reserve_analysis(session, incident_id, revision, provider,
                           username=actor.username, actor_id=str(actor.id), automatic=True)
    if job is not None:
        background.add_task(run_automatic_analysis, session.get_bind(), job, provider)


def generate(session, request, incident_id, revision, actor, provider, *, template=False, reuse_existing=False):
    row = lock_incident(session, incident_id)
    review = _draft_context(session, row, revision)
    existing = _current_draft(_drafts(session, row.id), revision, review.id)
    if existing:
        if reuse_existing:
            return session.get(DisclosureRow, existing)
        reject(409, "DRAFT_ALREADY_EXISTS", "Use or revise the current disclosure draft")
    generation = session.get(DraftGeneration, review.id)
    if _active(generation):
        reject(409, "DRAFT_GENERATING", "A disclosure draft is already being generated")
    if template:
        if generation and generation.status == "RUNNING":
            generation.status = "SUPERSEDED"
        saved = _save_draft(session, row, review, revision, actor, engine="template")
        session.commit()
        return saved
    if not callable(getattr(provider, "draft", None)):
        reject(503, "DISCLOSURE_AI_DISABLED", "AI drafting is disabled. Create the Form 8-K template to continue.")
    inputs = snapshot(session, row, revision)
    review_id, attempt_id = review.id, str(uuid4())
    if generation is None:
        generation = DraftGeneration(review_id=review_id)
        session.add(generation)
    generation.attempt_id = attempt_id
    generation.status = "RUNNING"
    generation.lease_until = now() + LEASE
    generation.error_code = generation.error_message = None
    record_event(session, "disclosure.generation_started", incident_id, entity_id=review_id, actor=actor.username,
                 actorId=str(actor.id), evidenceRevision=revision, attemptId=attempt_id,
                 engine=provider.engine, model=provider.model)
    session.commit()

    result, failure = _provider_result(provider.draft, validate_disclosure, inputs, "DISCLOSURE_PROVIDER_UNAVAILABLE")
    actor = review_access(request)
    row = lock_incident(session, incident_id)
    generation = session.get(DraftGeneration, review_id, populate_existing=True)
    if generation is None or generation.attempt_id != attempt_id or generation.status != "RUNNING":
        session.rollback()
        return
    review, current_review_revision = _review_context(session, incident_id)
    details = {"evidenceRevision": revision, "attemptId": attempt_id, "actorId": str(actor.id),
               "engine": provider.engine, "model": provider.model}
    if (row.state != "MATERIAL_CONFIRMED" or review is None or review.id != review_id
            or current_review_revision != revision or current_revision(session, incident_id) != revision):
        generation.status = "SUPERSEDED"
        record_event(session, "disclosure.generation_superseded", incident_id, entity_id=review_id,
                     actor=actor.username, **details)
    elif failure or not _active(generation):
        failure = failure or AnalysisFailure("DRAFT_INTERRUPTED", "Draft generation was interrupted. You can retry.")
        generation.status = "FAILED"
        generation.error_code, generation.error_message = failure.code, str(failure)
        record_event(session, "disclosure.generation_failed", incident_id, entity_id=review_id,
                     actor=actor.username, errorCode=failure.code, **details)
    else:
        generation.status = "COMPLETED"
        _save_draft(session, row, review, revision, actor, engine=provider.engine, model=provider.model,
                    source=result, attempt_id=attempt_id)
    session.commit()


def clear_product_rows(session):
    for model in (DraftGeneration, DraftVersion, FilingDeadline, AnalysisRun):
        session.execute(delete(model))


class _Body(BaseModel):
    model_config = ConfigDict(extra="forbid")


class _EvidenceRevision(_Body):
    evidenceRevision: int = Field(ge=1, strict=True)


class _DraftRequest(_EvidenceRevision):
    mode: Literal["AUTO", "TEMPLATE"] = "AUTO"


class _RevisionRequest(_EvidenceRevision):
    text: str | None = Field(default=None, min_length=1, max_length=60000)
    document: Form8KDocument | None = None
    reason: str = Field(min_length=1, max_length=1000)

    @field_validator("text", "reason")
    @classmethod
    def valid_text(cls, value):
        return _valid_text(value) if value is not None else value

    @model_validator(mode="after")
    def single_representation(self):
        if (self.text is None) == (self.document is None):
            raise ValueError("Provide either editable document fields or legacy draft text")
        return self


class _DraftReview(_EvidenceRevision):
    note: str = Field(min_length=1, max_length=2000)

    @field_validator("note")
    @classmethod
    def valid_note(cls, value):
        return _valid_text(value)


def _valid_text(value):
    if not value.strip() or "\x00" in value:
        raise ValueError("Enter a nonblank text value")
    value.encode("utf-8")
    return value


def _find_draft(session, incident_id, draft_id):
    draft = session.get(DisclosureRow, draft_id)
    if draft is None or draft.incident_id != incident_id:
        reject(404, "DRAFT_NOT_FOUND", "No disclosure draft exists with that identifier")
    return draft


def _latest_version(session, row, revision, review, draft_id):
    _find_draft(session, row.id, draft_id)
    if draft_id != _current_draft(_drafts(session, row.id), revision, review.id):
        reject(409, "DRAFT_SUPERSEDED", "Use the latest draft for current evidence")
    return session.get(DraftVersion, draft_id)


def mount_workflow(application, database, provider, *, auto_analysis=False):
    application.state.incident_workflow = True
    application.state.incident_analysis_provider = provider
    auto_analysis = auto_analysis and provider is not None
    application.state.incident_analysis_automatic = auto_analysis
    router = APIRouter(prefix="/api/v1/incidents/{incident_id}/workflow", include_in_schema=False)

    @router.get("")
    def get(incident_id: str, session=Depends(database), _=Depends(read_access)):
        return detail(session, incident_id, provider, auto_analysis=auto_analysis)

    @router.post("/analysis")
    def analyse(incident_id: str, body: _EvidenceRevision, request: Request,
                session=Depends(database), actor=Depends(review_access)):
        if provider is None:
            reject(503, "ANALYSIS_DISABLED", "AI analysis is disabled. Rule screening is available.")
        revision = body.evidenceRevision
        row = lock_incident(session, incident_id)
        _require_revision(session, row, revision)
        job = reserve_analysis(session, incident_id, revision, provider, username=actor.username, actor_id=str(actor.id))
        session.commit()
        run_reserved_analysis(session.get_bind(), job, provider, reauthorize=lambda: review_access(request))
        return detail(session, incident_id, provider, auto_analysis=auto_analysis)

    @router.post("/drafts")
    def draft(incident_id: str, body: _DraftRequest, request: Request,
              session=Depends(database), actor=Depends(review_access)):
        generate(session, request, incident_id, body.evidenceRevision, actor, provider, template=body.mode == "TEMPLATE")
        return detail(session, incident_id, provider, auto_analysis=auto_analysis)

    @router.post("/drafts/{draft_id}/revisions")
    def revise(incident_id: str, draft_id: str, body: _RevisionRequest,
               session=Depends(database), actor=Depends(review_access)):
        row = lock_incident(session, incident_id)
        review = _draft_context(session, row, body.evidenceRevision)
        _latest_version(session, row, body.evidenceRevision, review, draft_id)
        _save_draft(session, row, review, body.evidenceRevision, actor, engine="human",
                    text=body.text, document=body.document, parent=draft_id, reason=body.reason)
        session.commit()
        return detail(session, incident_id, provider, auto_analysis=auto_analysis)

    @router.post("/drafts/{draft_id}/review")
    def review(incident_id: str, draft_id: str, body: _DraftReview,
               session=Depends(database), actor=Depends(review_access)):
        row = lock_incident(session, incident_id)
        review = _draft_context(session, row, body.evidenceRevision)
        version = _latest_version(session, row, body.evidenceRevision, review, draft_id)
        if version.reviewed_at:
            reject(409, "DRAFT_ALREADY_REVIEWED", "This draft version has already been reviewed")
        version.reviewed_at, version.reviewed_by, version.review_note = now(), actor.username, body.note
        record_event(session, "disclosure.reviewed", row.id, entity_id=draft_id,
                     actor=actor.username, actorId=str(actor.id), evidenceRevision=body.evidenceRevision)
        session.commit()
        return detail(session, incident_id, provider, auto_analysis=auto_analysis)

    @router.post("/drafts/{draft_id}/download")
    def download(incident_id: str, draft_id: str, body: _Body, session=Depends(database), actor=Depends(review_access)):
        draft = _find_draft(session, incident_id, draft_id)
        version = session.get(DraftVersion, draft_id)
        record_event(session, "disclosure.downloaded", incident_id, entity_id=draft_id, actor=actor.username,
                     actorId=str(actor.id), evidenceRevision=version.revision if version else None,
                     sha256=sha256(draft.draft.encode("utf-8")).hexdigest())
        session.commit()
        return {"filename": f"form-8-k-item-1-05-draft-{draft_id}.txt", "text": draft.draft}

    @router.post("/drafts/{draft_id}/pdf")
    def pdf(incident_id: str, draft_id: str, body: _Body, session=Depends(database), actor=Depends(review_access)):
        draft = _find_draft(session, incident_id, draft_id)
        version = session.get(DraftVersion, draft.id)
        if version is None or version.form_pdf is None:
            reject(409, "DRAFT_PDF_UNAVAILABLE", "This historical draft can be downloaded as text")
        content = version.form_pdf
        record_event(session, "disclosure.downloaded", incident_id, entity_id=draft.id, actor=actor.username,
                     actorId=str(actor.id), evidenceRevision=version.revision, format="pdf",
                     pdfSha256=sha256(content).hexdigest())
        session.commit()
        filename = f"form-8-k-item-1-05-draft-{draft.id}.pdf"
        return Response(content, media_type="application/pdf",
                        headers={"Content-Disposition": f'attachment; filename="{filename}"'})

    application.include_router(router)
