"""SEC450 incident evidence API (educational, synthetic data only)."""
import logging
import os
from collections.abc import Iterator
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from uuid import uuid4
from json import dumps, loads, JSONDecodeError

from fastapi import APIRouter, BackgroundTasks, Depends, FastAPI, Request, HTTPException, Path as PathParam
from fastapi.routing import APIRoute
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, Response
from fastapi.openapi.utils import get_openapi
from sqlalchemy import create_engine, exists, inspect, or_, select, delete, update
from sqlalchemy.orm import Session
from sqlalchemy.engine import Engine
from sqlalchemy.exc import IntegrityError

from auth.web import mount_auth
from review_dashboard import mount_dashboard
from auth.permissions import read_access, submit_access, review_access, admin_access
from triage import assess_log
from disclosure_templates import build_draft
from request_models import CreateIncident, EvidenceRequest, ReviewRequest, LinkRequest
from request_preparation import build_preparation
from tester_app import create_tester_app
from incident_store import (
    Base, DisclosureRow, IncidentRow, InvalidIncidentError, RelationRow, ReviewRow,
    save_incident, team102_source_index,
)
from evidence_store import (
    AuditEventRow, EvidenceRow, add_evidence, current_revision, record_event, successor_id,
)
from incident_analysis import automatic_analysis_enabled, configured_provider
import incident_workflow as workflow
from migration_tools import (
    LEGACY_TABLES, _valid_team102_identity_index, configure_sqlite_foreign_keys,
    normalize_database_url, upgrade_database,
)
from contract_schemas import (
    IncidentResponse, AssessmentResponse, DisclosureResponse, ErrorResponse,
    ReviewHistoryResponse, DisclosureHistoryResponse, EvidenceResponse, AuditEventResponse,
)

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("sec450")

DB_URL = normalize_database_url(os.getenv("DATABASE_URL", "sqlite:///./incidents.db"))
engine = create_engine(
    DB_URL, pool_pre_ping=True, hide_parameters=True,
    connect_args={"check_same_thread": False} if DB_URL.startswith("sqlite") else {},
)

def stamp(dt):
    if not dt:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc).isoformat()

def related_ids(session, incident_id):
    """Read authoritative link records rather than legacy JSON snapshots."""
    pairs = session.execute(
        select(RelationRow.incident_a_id, RelationRow.incident_b_id).where(
            or_(RelationRow.incident_a_id == incident_id,
                RelationRow.incident_b_id == incident_id)
        )
    ).all()
    return sorted(b if a == incident_id else a for a, b in pairs)


def serialize(row, session):
    return {"id": row.id, "title": row.title, "log": row.log,
            "occurredAt": stamp(row.occurred_at), "createdAt": stamp(row.created_at),
            "source": row.source, "state": row.state,
            "assessment": loads(row.assessment) if row.assessment else None,
            "review": loads(row.review) if row.review else None,
            "relatedIncidentIds": related_ids(session, row.id)}

def error(code, message, status, field=None):
    body = {"error": code, "message": message}
    if field is not None:
        body["field"] = field
    raise HTTPException(status_code=status, detail=body)

def get_incident(session, incident_id):
    obj = session.get(IncidentRow, incident_id)
    if obj is None:
        error("INCIDENT_NOT_FOUND", "No incident exists with the supplied identifier", 404)
    return obj

def backfill_legacy_reviews(database_engine: Engine | None = None):
    """Preserve the latest existing review when upgrading a Phase 3 database.

    Previous overwritten decisions cannot be reconstructed. This is idempotent
    for normal single-worker startup; new reviews are inserted transactionally.
    """
    with Session(engine if database_engine is None else database_engine) as session:
        legacy_incidents = session.scalars(select(IncidentRow).where(IncidentRow.review.isnot(None)))
        count = 0
        for incident in legacy_incidents:
            existing = session.scalar(
                select(ReviewRow.id).where(ReviewRow.incident_id == incident.id).limit(1)
            )
            if existing is not None:
                continue
            snapshot = loads(incident.review)
            reviewed_at = datetime.fromisoformat(snapshot["reviewedAt"].replace("Z", "+00:00"))
            if reviewed_at.tzinfo is None:
                reviewed_at = reviewed_at.replace(tzinfo=timezone.utc)
            reviewed_at = reviewed_at.astimezone(timezone.utc)
            session.add(ReviewRow(
                id=str(uuid4()), incident_id=incident.id, decision=snapshot["decision"],
                reviewer=snapshot["reviewer"], rationale=snapshot.get("rationale"),
                reviewed_at=reviewed_at,
            ))
            count += 1
        session.commit()
        if count:
            log.info("backfilled %s legacy review snapshots", count)


def backfill_legacy_relations(database_engine: Engine | None = None):
    """One-time compatible import from old symmetric or asymmetric JSON lists.

    Existing serialized snapshots remain untouched. A valid legacy link is
    imported once even if both incident rows reference each other. Normal
    application reads now use the normalized relationship table exclusively.
    """
    with Session(engine if database_engine is None else database_engine) as session:
        incidents = session.scalars(select(IncidentRow)).all()
        valid_ids = {row.id for row in incidents}
        existing_pairs = {
            (a, b) for a, b in session.execute(
                select(RelationRow.incident_a_id, RelationRow.incident_b_id)
            )
        }
        added = 0
        for incident in incidents:
            try:
                legacy_ids = loads(incident.related or "[]")
            except (TypeError, JSONDecodeError):
                log.warning("skipping invalid legacy relations for incident_id=%s", incident.id)
                continue
            if not isinstance(legacy_ids, list):
                log.warning("skipping non-array legacy relations for incident_id=%s", incident.id)
                continue
            for other_id in legacy_ids:
                if not isinstance(other_id, str) or other_id == incident.id or other_id not in valid_ids:
                    log.warning("skipping dangling or invalid legacy relation for incident_id=%s", incident.id)
                    continue
                pair = tuple(sorted((incident.id, other_id)))
                if pair not in existing_pairs:
                    session.add(RelationRow(incident_a_id=pair[0], incident_b_id=pair[1]))
                    existing_pairs.add(pair)
                    added += 1
        session.commit()
        if added:
            log.info("backfilled %s legacy incident relations", added)


def backfill_evidence(database_engine: Engine | None = None):
    """Give every incident without evidence its submitted log as revision 1.

    Earlier history cannot be reconstructed, so no audit events are written.
    """
    with Session(engine if database_engine is None else database_engine) as session:
        missing = session.scalars(select(IncidentRow).where(
            ~exists().where(EvidenceRow.incident_id == IncidentRow.id)
        )).all()
        for incident in missing:
            add_evidence(session, incident.id, incident.log, kind="submitted_log",
                         submitted_at=incident.created_at)
        session.commit()
        if missing:
            log.info("backfilled evidence for %s incidents", len(missing))


def initialize_database(database_engine: Engine) -> None:
    """Use the same migrations as the operator CLI for the product store."""
    upgrade_database(database_engine)
    # Check the existing index at head too, where Alembic skips old revisions.
    with database_engine.connect() as connection:
        identity_index = next((
            index for index in inspect(connection).get_indexes("incidents")
            if index["name"] == team102_source_index.name
        ), None)
        hidden_index = False
        if identity_index is None and connection.dialect.name == "sqlite":
            # SQLite reflection omits expression indexes; their names still exist.
            hidden_index = any(
                index["name"] == team102_source_index.name
                for index in connection.exec_driver_sql("PRAGMA index_list(incidents)").mappings()
            )
        if hidden_index or (
            identity_index is not None
            and not _valid_team102_identity_index(identity_index, connection.dialect.name)
        ):
            raise ValueError("Cannot start incident API: Team 102 identity index definition differs")
    if identity_index is None:
        raise ValueError("Cannot start incident API: Team 102 identity index is missing")
    backfill_legacy_reviews(database_engine)
    backfill_legacy_relations(database_engine)
    backfill_evidence(database_engine)


def initialize_course_database(database_engine: Engine) -> None:
    """Create the incident schema in a disposable, empty course store."""
    configure_sqlite_foreign_keys(database_engine)
    # The local users table supplies the review foreign key target. Course
    # stores have no role or session tables and never copy product rows.
    names = LEGACY_TABLES | {"auth_users", "incident_evidence", "audit_events"}
    tables = [table for table in Base.metadata.sorted_tables if table.name in names]
    Base.metadata.create_all(database_engine, tables=tables)


@asynccontextmanager
async def lifespan(app):
    database_engine = app.state.database_engine
    initialize_database(database_engine)
    log.info("service ready database=%s", database_engine.dialect.name)
    yield

app = FastAPI(title="SEC Cybersecurity Incident Testing API", version="1.0.0", lifespan=lifespan)
app.state.database_engine = engine


def get_engine(request: Request) -> Engine:
    """Select server-configured storage; request data cannot choose a database."""
    if hasattr(request.state, "system_test_engine"):
        selected = request.state.system_test_engine
        if not isinstance(selected, Engine):
            error("TEST_CONTEXT_ERROR", "Invalid isolated request context", 500)
        return selected
    return request.app.state.database_engine


def get_session(database_engine: Engine = Depends(get_engine)) -> Iterator[Session]:
    """One session per request; close rolls back any uncommitted work.

    Routes own their commits so changes fail before a response is returned.
    Lifespan uses the app's engine directly; dependency overrides affect requests
    only and must prepare any alternate store explicitly.
    """
    with Session(database_engine) as session:
        yield session


# Resolve the incident through the selected request session before validating
# fields in a decoded review/related body. Malformed JSON is still rejected by
# FastAPI's envelope parser before dependencies run.
prepare_review, prepare_related = build_preparation(
    get_session, get_incident, ReviewRequest, LinkRequest,
)

prepare_evidence, _ = build_preparation(get_session, get_incident, EvidenceRequest, LinkRequest)

# Declared responses keep Swagger and downstream schema checks aligned with
# the existing structured-error handler (which returns 400, not FastAPI's 422).
ERROR_400 = {400: {"model": ErrorResponse, "description": "Invalid request"}}
ERROR_404 = {404: {"model": ErrorResponse, "description": "Incident not found"}}
ERROR_409 = {409: {"model": ErrorResponse, "description": "Invalid state or duplicate relation"}}
ERROR_415 = {415: {"model": ErrorResponse, "description": "Unsupported content type"}}
ERROR_500 = {500: {"model": ErrorResponse, "description": "Unexpected server-side error"}}


@app.middleware("http")
async def request_logging(request, call_next):
    response = await call_next(request)
    if getattr(request.app.state, "incident_workflow", False) and (
        "/workflow" in request.url.path and "/api/v1/incidents/" in request.url.path
    ):
        response.headers["Cache-Control"] = "no-store"
    log.info("method=%s path=%s status=%s", request.method, request.url.path, response.status_code)
    return response

@app.exception_handler(HTTPException)
async def http_error(request, exc):
    return JSONResponse(status_code=exc.status_code, content=exc.detail if isinstance(exc.detail, dict) else {"error": "HTTP_ERROR", "message": str(exc.detail)})

@app.exception_handler(RequestValidationError)
async def validation_error(request, exc):
    first = exc.errors()[0]
    field = str(first.get("loc", [""])[-1])
    return JSONResponse(status_code=400, content={"error": "INVALID_REQUEST", "message": first.get("msg", "Invalid request"), "field": field})

@app.exception_handler(Exception)
async def unexpected_error(request, exc):
    # Keep internal exception details out of the public synthetic-data API.
    log.exception("unhandled request error method=%s path=%s", request.method, request.url.path)
    return JSONResponse(status_code=500, content={
        "error": "INTERNAL_ERROR", "message": "Unexpected server-side failure",
    })

@app.middleware("http")
async def require_json(request, call_next):
    path = request.scope.get("path", "")
    root = request.scope.get("root_path", "")
    if root and path.startswith(root) and (path == root or path[len(root):].startswith("/")):
        path = path[len(root):] or "/"
    if request.method == "POST" and path.startswith("/api/v1/incidents") and (path == "/api/v1/incidents" or path.endswith(("/review", "/related", "/evidence"))):
        if request.headers.get("content-type", "").split(";")[0].strip().lower() != "application/json":
            return JSONResponse(status_code=415, content={"error": "UNSUPPORTED_MEDIA_TYPE", "message": "Use application/json"})
    return await call_next(request)

@app.get("/health", responses={503: {"description": "Service temporarily unavailable"}})
@app.get("/api/v1/health", responses={503: {"description": "Service temporarily unavailable"}})
def health():
    return {"status": "ok"}

@app.post("/api/v1/test/reset", dependencies=[Depends(admin_access)], status_code=204, responses=ERROR_500)
def reset(request: Request, session: Session = Depends(get_session)):
    # Product reset requires administrator authorization; isolated course reset remains compatible.
    if getattr(request.app.state, "incident_workflow", False) and not hasattr(request.state, "system_test_engine"):
        workflow.clear_product_rows(session)
    session.execute(delete(AuditEventRow))
    session.execute(delete(EvidenceRow))
    session.execute(delete(DisclosureRow))
    session.execute(delete(RelationRow))
    session.execute(delete(ReviewRow))
    session.execute(delete(IncidentRow))
    seed = getattr(request.state, "system_test_seed", None)
    if seed is not None:
        seed(session)
    session.commit()
    return Response(status_code=204)

@app.post("/api/v1/incidents", dependencies=[Depends(submit_access)], status_code=201, response_model=IncidentResponse, responses={
    200: {"model": IncidentResponse, "description": "Existing Team 102 report incident"},
    **ERROR_400, **ERROR_415, **ERROR_500,
})
def create_incident(data: CreateIncident, response: Response, request: Request, background: BackgroundTasks,
                    session: Session = Depends(get_session), actor=Depends(submit_access)):
    try:
        row, created = save_incident(session, data)
    except InvalidIncidentError as exc:
        error("INVALID_REQUEST", str(exc), 400)
    if created:
        username = actor.username if actor is not None else None
        evidence = add_evidence(session, row.id, row.log, kind="submitted_log",
                                actor=username, submitted_at=row.created_at)
        record_event(session, "incident.created", row.id, entity_id=evidence.id, actor=username,
                     source=row.source, contentSha256=evidence.content_sha256)
        workflow.queue_automatic_analysis(request, session, background, row.id, evidence.revision, actor)
    session.commit()
    session.refresh(row)
    if not created:
        response.status_code = 200
    return serialize(row, session)

STATES = {"RECEIVED", "UNDER_REVIEW", "POTENTIALLY_MATERIAL", "NOT_MATERIAL", "MATERIAL_CONFIRMED", "CLOSED"}

@app.get("/api/v1/incidents", dependencies=[Depends(read_access)], response_model=list[IncidentResponse], responses={**ERROR_400, **ERROR_500})
def list_incidents(state: str | None = None, session: Session = Depends(get_session)):
    if state is not None and state not in STATES:
        error("INVALID_REQUEST", "Unknown incident state", 400, "state")
    query = select(IncidentRow).order_by(IncidentRow.created_at, IncidentRow.id)
    if state is not None:
        query = query.where(IncidentRow.state == state)
    return [serialize(row, session) for row in session.scalars(query)]

@app.get("/api/v1/incidents/{incidentId}", dependencies=[Depends(read_access)], response_model=IncidentResponse, responses={**ERROR_404, **ERROR_500})
def get_one(incident_id: str = PathParam(alias="incidentId"), session: Session = Depends(get_session)):
    return serialize(get_incident(session, incident_id), session)

@app.post("/api/v1/incidents/{incidentId}/assessment", dependencies=[Depends(review_access)], response_model=AssessmentResponse, responses={**ERROR_404, **ERROR_409, **ERROR_500})
def assess(request: Request, incident_id: str = PathParam(alias="incidentId"), session: Session = Depends(get_session), actor=Depends(review_access)):
    if actor is not None and getattr(request.app.state, "incident_workflow", False):
        row = workflow.lock_incident(session, incident_id)
        revision = current_revision(session, row.id)
        if row.state == "CLOSED" or workflow.assessment_revision(session, row.id) == revision:
            error("INVALID_STATE", "Incident cannot be assessed in its current state and evidence revision", 409)
        value = workflow.save_assessment(session, row, revision, actor.username)
        session.commit()
        return value
    row = get_incident(session, incident_id)
    if row.state != "RECEIVED":
        error("INVALID_STATE", "Incident cannot be assessed in its current state", 409)
    value = assess_log(row.log)
    new_state = "POTENTIALLY_MATERIAL" if value["potentiallyMaterial"] else "UNDER_REVIEW"
    result = session.execute(
        update(IncidentRow).where(
            IncidentRow.id == row.id, IncidentRow.state == "RECEIVED",
        ).values(
            assessment=dumps(value), state=new_state,
        ).execution_options(synchronize_session=False)
    )
    if result.rowcount != 1:
        error("INVALID_STATE", "Incident cannot be assessed in its current state", 409)
    record_event(session, "incident.assessed", row.id, actor=actor.username if actor is not None else None,
                 fromState="RECEIVED", toState=new_state,
                 potentiallyMaterial=value["potentiallyMaterial"])
    session.commit()
    return value

# Phase 2 state machine: assessments are advisory; human review is final.
# NOT_MATERIAL may later escalate to MATERIAL. Confirmed material cannot be
# downgraded and a closed or unassessed incident cannot be reviewed.
ALLOWED_REVIEW_DECISIONS = {
    "UNDER_REVIEW": frozenset({"MATERIAL", "NOT_MATERIAL"}),
    "POTENTIALLY_MATERIAL": frozenset({"MATERIAL", "NOT_MATERIAL"}),
    "NOT_MATERIAL": frozenset({"MATERIAL"}),
}


def serialize_review(row):
    return {"id": row.id, "decision": row.decision, "reviewer": row.reviewer,
            "rationale": row.rationale, "reviewedAt": stamp(row.reviewed_at)}


@app.post("/api/v1/incidents/{incidentId}/review", response_model=IncidentResponse, responses={**ERROR_400, **ERROR_404, **ERROR_409, **ERROR_415, **ERROR_500})
def review(request: Request, actor=Depends(review_access), prepared=Depends(prepare_review), session: Session = Depends(get_session)):
    row, data = prepared
    reviewer = actor.username if actor is not None else data.reviewer
    if not reviewer.strip():
        error("INVALID_REQUEST", "reviewer must not be blank", 400, "reviewer")
    product = actor is not None and getattr(request.app.state, "incident_workflow", False)
    if product:
        row = workflow.lock_incident(session, row.id)
    evidence_revision = current_revision(session, row.id)
    if data.evidenceRevision is not None and product and data.evidenceRevision != evidence_revision:
        error("STALE_EVIDENCE", "Evidence changed since you opened this incident. Refresh and review again.", 409)
    same_decision = {"MATERIAL_CONFIRMED": "MATERIAL", "NOT_MATERIAL": "NOT_MATERIAL"}
    reaffirm = (product and data.decision == same_decision.get(row.state)
                and data.evidenceRevision == evidence_revision
                and workflow.review_is_stale(session, row.id, evidence_revision))
    if data.decision not in ALLOWED_REVIEW_DECISIONS.get(row.state, ()) and not reaffirm:
        error("INVALID_STATE", "Review is not permitted in current state", 409)
    if data.determinedAt is not None and (not product or data.decision != "MATERIAL"):
        error("INVALID_DETERMINATION_TIME", "A determination time belongs to the first material review", 400)
    if product and workflow.assessment_revision(session, row.id) != evidence_revision:
        error("SCREENING_REQUIRED", "Screen the current evidence before recording a review", 409)

    reviewed_at = datetime.now(timezone.utc)
    snapshot = {"decision": data.decision, "reviewer": reviewer,
                "rationale": data.rationale, "reviewedAt": stamp(reviewed_at)}
    # Apply the transition only if the state read above is still current. On
    # PostgreSQL a competing update is rechecked after its transaction finishes.
    # The accepted decision and history insert share this transaction.
    result = session.execute(
        update(IncidentRow).where(
            IncidentRow.id == row.id, IncidentRow.state == row.state,
        ).values(
            review=dumps(snapshot),
            state="MATERIAL_CONFIRMED" if data.decision == "MATERIAL" else "NOT_MATERIAL",
        ).execution_options(synchronize_session=False)
    )
    if result.rowcount != 1:
        error("INVALID_STATE", "Review is not permitted in current state", 409)
    review_id = str(uuid4())
    evidence_revision = current_revision(session, row.id)
    if data.evidenceRevision is not None and data.evidenceRevision != evidence_revision:
        error("STALE_EVIDENCE", "Evidence changed since you opened this incident. Refresh and review again.", 409)
    deadline, timing = workflow.record_deadline(session, row, review_id, reviewed_at, data.determinedAt) if (
        product and data.decision == "MATERIAL"
    ) else (None, {})
    review_record = ReviewRow(id=review_id, incident_id=row.id, decision=data.decision,
                              reviewer=reviewer, reviewer_user_id=actor.id if actor is not None else None,
                              rationale=data.rationale, reviewed_at=reviewed_at)
    session.add(review_record)
    if deadline is not None:
        session.flush()
        session.add(deadline)
    record_event(session, "review.recorded", row.id, entity_id=review_id,
                 actor=actor.username if actor is not None else None,
                 decision=data.decision, submittedReviewer=reviewer,
                 fromState=row.state, toState=snapshot["decision"] == "MATERIAL" and "MATERIAL_CONFIRMED" or "NOT_MATERIAL",
                 evidenceRevision=evidence_revision, **timing)
    incident_id = row.id
    session.commit()  # Record the decision and new state in one transaction.
    provider = getattr(request.app.state, "incident_analysis_provider", None)
    if product and data.decision == "MATERIAL" and callable(getattr(provider, "draft", None)):
        try:
            workflow.generate(session, request, incident_id, evidence_revision, actor, provider)
        except HTTPException as exc:
            if exc.status_code != 409:
                raise
            # A concurrent evidence write can stale auto-generation. The
            # committed review remains visible and the workspace offers retry.
            session.rollback()
    return serialize(row, session)


@app.get("/api/v1/incidents/{incidentId}/reviews", dependencies=[Depends(read_access)], response_model=list[ReviewHistoryResponse], responses={**ERROR_404, **ERROR_500})
def list_reviews(incident_id: str = PathParam(alias="incidentId"), session: Session = Depends(get_session)):
    """Optional read-only history endpoint; original Incident response is unchanged."""
    get_incident(session, incident_id)
    reviews = session.scalars(
        select(ReviewRow).where(ReviewRow.incident_id == incident_id)
        .order_by(ReviewRow.reviewed_at, ReviewRow.id)
    )
    return [serialize_review(item) for item in reviews]

@app.post("/api/v1/incidents/{incidentId}/related", dependencies=[Depends(review_access)], response_model=IncidentResponse, responses={**ERROR_400, **ERROR_404, **ERROR_409, **ERROR_415, **ERROR_500})
def relate(prepared=Depends(prepare_related), session: Session = Depends(get_session), actor=Depends(review_access)):
    row, data = prepared
    other = get_incident(session, data.relatedIncidentId)
    if row.state == "CLOSED" or other.state == "CLOSED":
        error("INVALID_STATE", "Closed incidents cannot be modified", 409)
    if row.id == other.id:
        error("DUPLICATE_RELATION", "Relation already exists or relates incident to itself", 409)
    a, b = sorted((row.id, other.id))
    if session.get(RelationRow, (a, b)) is not None:
        error("DUPLICATE_RELATION", "Relation already exists or relates incident to itself", 409)
    session.add(RelationRow(incident_a_id=a, incident_b_id=b))
    for this, that in ((row.id, other.id), (other.id, row.id)):
        record_event(session, "relation.added", this, entity_id=that, actor=actor.username if actor is not None else None,
                     otherIncidentId=that)
    try:
        session.commit()
    except IntegrityError:
        # Unique composite key protects against simultaneous duplicate links.
        session.rollback()
        error("DUPLICATE_RELATION", "Relation already exists or relates incident to itself", 409)
    return serialize(row, session)

def serialize_disclosure(row):
    """Preserve the shared four-field DisclosureDraft response format."""
    return {"incidentId": row.incident_id, "draft": row.draft,
            "generatedAt": stamp(row.generated_at), "final": False}


@app.post("/api/v1/incidents/{incidentId}/disclosure", dependencies=[Depends(review_access)], response_model=DisclosureResponse, responses={**ERROR_404, **ERROR_409, **ERROR_500})
def disclosure(request: Request, incident_id: str = PathParam(alias="incidentId"), session: Session = Depends(get_session), actor=Depends(review_access)):
    if actor is not None and getattr(request.app.state, "incident_workflow", False):
        revision = current_revision(session, incident_id)
        draft = workflow.generate(session, request, incident_id, revision, actor, None,
                                  template=True, reuse_existing=True)
        return serialize_disclosure(draft)
    row = get_incident(session, incident_id)
    if row.state != "MATERIAL_CONFIRMED" or not row.review:
        error("INVALID_STATE", "A material human review is required before drafting", 409)
    # Human review is submitted evidence, not verified identity or legal approval.
    review_data = loads(row.review)
    if review_data.get("decision") != "MATERIAL":
        error("INVALID_STATE", "A material human review is required before drafting", 409)
    draft = build_draft(
        incident_id=row.id, title=row.title, log=row.log,
        occurred_at=stamp(row.occurred_at), created_at=stamp(row.created_at),
        source=row.source, review=review_data,
    )
    record = DisclosureRow(
        id=str(uuid4()), incident_id=row.id, draft=draft,
        generated_at=datetime.now(timezone.utc), final=False,
    )
    session.add(record)
    record_event(session, "disclosure.generated", row.id, entity_id=record.id, actor=actor.username if actor is not None else None,
                 evidenceRevision=current_revision(session, row.id))
    session.commit()
    return serialize_disclosure(record)


@app.get("/api/v1/incidents/{incidentId}/disclosures", dependencies=[Depends(read_access)], response_model=list[DisclosureHistoryResponse], responses={**ERROR_404, **ERROR_500})
def list_disclosures(incident_id: str = PathParam(alias="incidentId"), session: Session = Depends(get_session)):
    """Optional history endpoint; not part of the common pod contract."""
    get_incident(session, incident_id)
    drafts = session.scalars(
        select(DisclosureRow).where(DisclosureRow.incident_id == incident_id)
        .order_by(DisclosureRow.generated_at, DisclosureRow.id)
    )
    return [{"id": d.id, **serialize_disclosure(d)} for d in drafts]


def serialize_evidence(row, superseded_by=None):
    return {"id": row.id, "revision": row.revision, "kind": row.kind, "content": row.content,
            "contentSha256": row.content_sha256, "sourceSnapshotId": row.source_snapshot_id,
            "supersedesEvidenceId": row.supersedes_id, "supersededByEvidenceId": superseded_by,
            "reason": row.reason, "submittedBy": row.submitted_by,
            "submittedAt": stamp(row.submitted_at)}


@app.post("/api/v1/incidents/{incidentId}/evidence", status_code=201, response_model=EvidenceResponse, responses={**ERROR_400, **ERROR_404, **ERROR_409, **ERROR_415, **ERROR_500})
def add_incident_evidence(request: Request, background: BackgroundTasks, actor=Depends(submit_access),
                          prepared=Depends(prepare_evidence), session: Session = Depends(get_session)):
    """Extension: append a note, or a correction that supersedes earlier evidence."""
    row, data = prepared
    if not data.content.strip():
        error("INVALID_REQUEST", "content must not be blank", 400, "content")
    target = None
    if data.supersedesEvidenceId is not None:
        if not (data.reason or "").strip():
            error("INVALID_REQUEST", "reason is required when correcting evidence", 400, "reason")
        target = session.get(EvidenceRow, data.supersedesEvidenceId)
        if target is None or target.incident_id != row.id:
            error("EVIDENCE_NOT_FOUND", "No evidence with that identifier exists for this incident", 404)
    if row.state == "CLOSED":
        error("INVALID_STATE", "Closed incidents cannot be modified", 409)
    if target is not None and successor_id(session, target.id) is not None:
        error("EVIDENCE_SUPERSEDED", "Evidence was already corrected; correct the latest version", 409)
    username = actor.username if actor is not None else None
    try:
        # Serialize evidence appends against the review state transition.
        session.execute(update(IncidentRow).where(IncidentRow.id == row.id).values(title=IncidentRow.title))
        session.refresh(row)
        if row.state == "CLOSED":
            error("INVALID_STATE", "Closed incidents cannot be modified", 409)
        evidence = add_evidence(session, row.id, data.content, supersedes=target,
                                reason=data.reason, actor=username)
        record_event(session, "evidence.corrected" if target else "evidence.added", row.id,
                     entity_id=evidence.id, actor=username, revision=evidence.revision,
                     supersedesEvidenceId=evidence.supersedes_id,
                     contentSha256=evidence.content_sha256)
        workflow.queue_automatic_analysis(request, session, background, row.id, evidence.revision, actor)
        session.commit()
    except IntegrityError:
        # A concurrent write took this revision number or corrected the same row.
        session.rollback()
        if target is not None and successor_id(session, target.id) is not None:
            error("EVIDENCE_SUPERSEDED", "Evidence was already corrected; correct the latest version", 409)
        error("EVIDENCE_CONFLICT", "Evidence changed concurrently; reload and retry", 409)
    return serialize_evidence(evidence)


@app.get("/api/v1/incidents/{incidentId}/evidence", dependencies=[Depends(read_access)], response_model=list[EvidenceResponse], responses={**ERROR_404, **ERROR_500})
def list_evidence(incident_id: str = PathParam(alias="incidentId"), session: Session = Depends(get_session)):
    """Extension: every evidence revision, oldest first; supersededByEvidenceId null means current."""
    get_incident(session, incident_id)
    rows = session.scalars(
        select(EvidenceRow).where(EvidenceRow.incident_id == incident_id).order_by(EvidenceRow.revision)
    ).all()
    successors = {item.supersedes_id: item.id for item in rows if item.supersedes_id}
    return [serialize_evidence(item, successors.get(item.id)) for item in rows]


@app.get("/api/v1/incidents/{incidentId}/audit", dependencies=[Depends(read_access)], response_model=list[AuditEventResponse], responses={**ERROR_404, **ERROR_500})
def list_audit(incident_id: str = PathParam(alias="incidentId"), session: Session = Depends(get_session)):
    """Extension: every recorded write for this incident, oldest first."""
    get_incident(session, incident_id)
    events = session.scalars(
        select(AuditEventRow).where(AuditEventRow.incident_id == incident_id)
        .order_by(AuditEventRow.recorded_at, AuditEventRow.id)
    )
    return [{"id": e.id, "incidentId": e.incident_id, "recordedAt": stamp(e.recorded_at),
             "action": e.action, "entityId": e.entity_id, "actor": e.actor, "detail": loads(e.detail)} for e in events]


# FastAPI automatically documents validation as 422 even with a custom 400
# handler. The API has never returned 422 for these request-model errors.
# Remove that misleading default from generated OpenAPI without affecting
# runtime request/response behavior.
def contract_openapi(application=None):
    application = app if application is None else application
    if application.openapi_schema is None:
        schema = get_openapi(title=application.title, version=application.version, routes=application.routes, servers=application.servers)
        for path in schema["paths"].values():
            for operation in path.values():
                if isinstance(operation, dict) and "responses" in operation:
                    operation["responses"].pop("422", None)
        application.openapi_schema = schema
    return application.openapi_schema


app.openapi = contract_openapi

# The independent tester schema is available at /tester/openapi.json. Its
# default configuration has no outbound gateway or project suite and cannot
# prepare or execute a target until those adapters are explicitly supplied.
app.mount("/tester", create_tester_app())
if auth_origin := os.environ.get("AUTH_ORIGIN"):
    mount_auth(app, engine, auth_origin)


_CONFIGURED_PROVIDER = object()


def create_incident_app(database_engine=None, *, auth_origin=None, workflow_provider=_CONFIGURED_PROVIDER,
                        workflow_auto_analysis=None):
    """Build an independent facade over the same incident routes.

    Each facade has its own state, middleware, OpenAPI cache and dependency
    override provider. Mounted tester apps are not copied or recursively shared.
    A course wrapper must supply its trusted request store before any API call;
    it deliberately does not run this facade's normal-store lifespan.
    """
    application = FastAPI(title=app.title, version=app.version, lifespan=lifespan)
    application.state.database_engine = engine if database_engine is None else database_engine
    incident_routes = APIRouter()
    incident_routes.routes.extend(route for route in app.routes if isinstance(route, APIRoute))
    application.include_router(incident_routes)
    application.exception_handlers.update(app.exception_handlers)
    for middleware in reversed(app.user_middleware):
        application.add_middleware(middleware.cls, *middleware.args, **middleware.kwargs)
    application.openapi = lambda: contract_openapi(application)
    if auth_origin is not None:
        mount_auth(application, application.state.database_engine, auth_origin)
        mount_dashboard(application)
        provider = configured_provider() if workflow_provider is _CONFIGURED_PROVIDER else workflow_provider
        auto = automatic_analysis_enabled() if workflow_auto_analysis is None else workflow_auto_analysis
        workflow.mount_workflow(application, get_session, provider, auto_analysis=auto)
        from auth.admin_web import mount_admin
        mount_admin(application, application.state.database_engine)
    return application
