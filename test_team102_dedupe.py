"""Tests for the one-time Team 102 duplicate cleanup (team102_dedupe.py)."""

from datetime import datetime, timedelta, timezone
from uuid import uuid4

import httpx
import pytest
from sqlalchemy import (
    Column, DateTime, ForeignKey, Integer, MetaData, String, Table, Text, insert, inspect, select,
)
from sqlalchemy.orm import Session

from incident_store import IncidentRow, ReviewRow
from migration_tools import upgrade_database
from team102_client import Team102Client
from team102_dedupe import apply_cleanup, plan_cleanup
from team102_sync import sync_once
from test_team102_sync import NOW, FakeTeam102, make_report
from testing_database import disposable_engine


@pytest.fixture
def store(tmp_path):
    with disposable_engine(tmp_path) as engine:
        upgrade_database(engine)
        yield engine


def add_incident(engine, source, minutes_ago, state="RECEIVED"):
    incident_id = str(uuid4())
    t = NOW - timedelta(minutes=minutes_ago)
    with Session(engine) as session, session.begin():
        session.add(IncidentRow(id=incident_id, title="t", log="ransomware note", occurred_at=t,
                                created_at=t, source=source, state=state, related="[]"))
    return incident_id


def add_review(engine, incident_id):
    with Session(engine) as session, session.begin():
        session.add(ReviewRow(id=str(uuid4()), incident_id=incident_id, decision="MATERIAL",
                              reviewer="legal-1", reviewed_at=datetime.now(timezone.utc)))


# Same columns as Rudra's migration 0004_evidence_audit. checkfirst means the
# real tables are used once that migration is on main.
EVIDENCE_META = MetaData()
Table("incidents", EVIDENCE_META, Column("id", String(36), primary_key=True))
EVIDENCE = Table(
    "incident_evidence", EVIDENCE_META,
    Column("id", String(36), primary_key=True),
    Column("incident_id", String(36), ForeignKey("incidents.id"), nullable=False),
    Column("revision", Integer, nullable=False),
    Column("kind", String(20), nullable=False),
    Column("content", Text, nullable=False),
    Column("content_sha256", String(64), nullable=False),
    Column("source_snapshot_id", String(36)),
    Column("supersedes_id", String(36), ForeignKey("incident_evidence.id")),
    Column("reason", Text),
    Column("submitted_by", Text),
    Column("submitted_at", DateTime(timezone=True), nullable=False),
)
AUDIT = Table(
    "audit_events", EVIDENCE_META,
    Column("id", String(36), primary_key=True),
    Column("recorded_at", DateTime(timezone=True), nullable=False),
    Column("action", String(40), nullable=False),
    Column("incident_id", String(36)),
    Column("entity_id", String(36)),
    Column("actor", Text),
    Column("detail", Text, nullable=False),
)


@pytest.fixture
def audit_store(store):
    EVIDENCE_META.create_all(store, checkfirst=True)
    return store


def add_evidence(engine, incident_id, revision, kind="submitted_log", supersedes=None):
    evidence_id = str(uuid4())
    with engine.begin() as conn:
        conn.execute(insert(EVIDENCE).values(
            id=evidence_id, incident_id=incident_id, revision=revision, kind=kind,
            content="ransomware note", content_sha256="0" * 64, supersedes_id=supersedes,
            submitted_at=NOW))
    return evidence_id


def add_audit_event(engine, action, incident_id=None, entity_id=None):
    with engine.begin() as conn:
        conn.execute(insert(AUDIT).values(
            id=str(uuid4()), recorded_at=NOW, action=action, incident_id=incident_id,
            entity_id=entity_id, detail="{}"))


def evidence_count(engine):
    with engine.connect() as conn:
        return len(conn.execute(select(EVIDENCE.c.id)).all())


def sources(engine):
    with Session(engine) as session:
        return {row.id: row.source for row in session.scalars(select(IncidentRow))}


def test_dry_run_plans_but_changes_nothing(store):
    first = add_incident(store, "sec450 R1 report 1", 30)
    second = add_incident(store, "sec450 R1 report 1", 29)
    third = add_incident(store, "sec450 R1 report 1", 28)
    before = sources(store)
    plan = plan_cleanup(store)
    assert [d["incidentId"] for d in plan["delete"]] == [second, third]
    assert plan["relabel"] == [{"incidentId": first, "reportId": 1,
                                "from": "sec450 R1 report 1", "to": "team102:report:1"}]
    assert plan["needsManualReview"] == []
    assert sources(store) == before  # planning alone writes nothing


def test_copy_with_a_review_is_the_one_kept(store):
    untouched = add_incident(store, "sec450 R1 report 2", 30)
    reviewed = add_incident(store, "sec450 R1 report 2", 20, state="MATERIAL_CONFIRMED")
    add_review(store, reviewed)
    plan = plan_cleanup(store)
    assert plan["relabel"][0]["incidentId"] == reviewed
    assert [d["incidentId"] for d in plan["delete"]] == [untouched]


def test_two_copies_with_history_are_never_deleted(store):
    a = add_incident(store, "sec450 R1 report 3", 30, state="MATERIAL_CONFIRMED")
    b = add_incident(store, "sec450 R1 report 3", 20, state="MATERIAL_CONFIRMED")
    add_review(store, a)
    add_review(store, b)
    plan = plan_cleanup(store)
    assert plan["delete"] == []
    assert [m["incidentId"] for m in plan["needsManualReview"]] == [b]
    assert plan["needsManualReview"][0]["history"]["incident_reviews"] == 1


def test_existing_imported_copy_wins_and_is_not_relabelled(store):
    imported = add_incident(store, "team102:report:4", 10)
    forwarded = add_incident(store, "sec450 R2 report 4", 30)
    plan = plan_cleanup(store)
    assert plan["relabel"] == []
    assert [d["incidentId"] for d in plan["delete"]] == [forwarded]
    apply_cleanup(store, plan)
    assert sources(store) == {imported: "team102:report:4"}


def test_unrelated_sources_are_left_alone(store):
    add_incident(store, "Security Operations Center", 30)
    add_incident(store, "sec450 R1 cluster 5", 30)
    add_incident(store, None, 30)
    plan = plan_cleanup(store)
    assert plan == {"delete": [], "relabel": [], "needsManualReview": []}


def test_apply_cleans_up_and_then_the_pull_does_not_reimport(store):
    keep = add_incident(store, "sec450 R1 report 1", 30)
    add_incident(store, "sec450 R1 report 1", 29)
    apply_cleanup(store, plan_cleanup(store))
    assert sources(store) == {keep: "team102:report:1"}
    # the automatic pull now sees report 1 as already imported
    fake = FakeTeam102([make_report(1, 5)])
    with Team102Client("synthetic-key", transport=httpx.MockTransport(fake)) as client:
        result = sync_once(store, client, now=NOW)
    assert result.imported == [] and result.skipped == 1
    assert fake.detail_calls == []


def test_apply_stops_if_a_planned_delete_got_history(store):
    add_incident(store, "sec450 R1 report 6", 30)
    extra = add_incident(store, "sec450 R1 report 6", 29)
    plan = plan_cleanup(store)
    add_review(store, extra)  # someone reviewed it after the dry run
    before = sources(store)
    with pytest.raises(RuntimeError, match="history"):
        apply_cleanup(store, plan)
    assert sources(store) == before  # whole transaction rolled back


def test_revision_1_evidence_alone_is_not_history(audit_store):
    # the startup backfill gives every incident revision 1, so both copies have one
    keep = add_incident(audit_store, "sec450 R1 report 7", 30)
    extra = add_incident(audit_store, "sec450 R1 report 7", 29)
    add_evidence(audit_store, keep, 1)
    add_evidence(audit_store, extra, 1)
    plan = plan_cleanup(audit_store)
    assert [d["incidentId"] for d in plan["delete"]] == [extra]
    assert plan["needsManualReview"] == []
    apply_cleanup(audit_store, plan)
    assert sources(audit_store) == {keep: "team102:report:7"}
    assert evidence_count(audit_store) == 1  # the deleted copy's revision 1 went with it


def test_added_or_corrected_evidence_is_history(audit_store):
    plain = add_incident(audit_store, "sec450 R1 report 8", 30)
    noted = add_incident(audit_store, "sec450 R1 report 8", 29)
    corrected = add_incident(audit_store, "sec450 R1 report 8", 28)
    add_evidence(audit_store, noted, 1)
    add_evidence(audit_store, noted, 2, kind="note")
    first = add_evidence(audit_store, corrected, 1)
    add_evidence(audit_store, corrected, 2, supersedes=first)
    plan = plan_cleanup(audit_store)
    assert plan["relabel"][0]["incidentId"] == noted  # oldest copy with history is kept
    assert plan["delete"][0]["incidentId"] == plain
    manual = plan["needsManualReview"]
    assert [m["incidentId"] for m in manual] == [corrected]
    assert manual[0]["history"] == {"incident_evidence": 1}


def test_any_audit_event_keeps_a_copy_out_of_deletion(audit_store):
    keep = add_incident(audit_store, "sec450 R1 report 9", 30, state="MATERIAL_CONFIRMED")
    add_review(audit_store, keep)
    by_incident = add_incident(audit_store, "sec450 R1 report 9", 29)
    by_entity = add_incident(audit_store, "sec450 R1 report 9", 28)
    plain = add_incident(audit_store, "sec450 R1 report 9", 27)
    add_audit_event(audit_store, "incident.created", incident_id=by_incident)
    add_audit_event(audit_store, "relation.added", incident_id=keep, entity_id=by_entity)
    plan = plan_cleanup(audit_store)
    assert [d["incidentId"] for d in plan["delete"]] == [plain]
    manual = {m["incidentId"]: m["history"] for m in plan["needsManualReview"]}
    assert manual == {by_incident: {"audit_events": 1}, by_entity: {"audit_events": 1}}


def test_apply_stops_if_an_audit_event_appeared(audit_store):
    add_incident(audit_store, "sec450 R1 report 10", 30)
    extra = add_incident(audit_store, "sec450 R1 report 10", 29)
    plan = plan_cleanup(audit_store)
    add_audit_event(audit_store, "evidence.added", incident_id=extra)
    before = sources(audit_store)
    with pytest.raises(RuntimeError, match="history"):
        apply_cleanup(audit_store, plan)
    assert sources(audit_store) == before


def test_audit_tables_are_picked_up_from_the_database(audit_store):
    # sanity check that the fixture made (or found) the evidence-audit tables
    assert {"incident_evidence", "audit_events"} <= set(inspect(audit_store).get_table_names())
