"""Tests for the one-time Team 102 duplicate cleanup (team102_dedupe.py)."""

from datetime import datetime, timedelta, timezone
from uuid import uuid4

import httpx
import pytest
from sqlalchemy import select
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
