from types import SimpleNamespace

from course_coverage_plan import measure_plan
from phase2_schema import operation_inventory, load_contract
from testing_protocol import SuiteCoverage


def test_only_distinct_passing_checks_credit_coverage():
    operation = ("GET", "/api/v1/health", 200)
    cases = [
        SimpleNamespace(test_id="health.ok", operation=operation),
        SimpleNamespace(test_id="duplicate", operation=operation),
        SimpleNamespace(test_id="create.primary", operation=("POST", "/api/v1/incidents", 201)),
        SimpleNamespace(test_id="get.primary-stored", operation=("GET", "/api/v1/incidents/{incidentId}", 200)),
    ]
    results = [
        SimpleNamespace(test_id="health.ok", outcome="pass"),
        SimpleNamespace(test_id="duplicate", outcome="pass"),
        SimpleNamespace(test_id="create.primary", outcome="fail"),
        SimpleNamespace(test_id="get.primary-stored", outcome="skip"),
    ]
    measured = measure_plan(cases, results)
    assert measured["component"].covered == 1
    assert measured["system"].covered == 1
    assert measured["system"].total == sum(
        len(row["successStatuses"]) + len(row["errorStatuses"])
        for row in operation_inventory(load_contract())
    )
    assert measured["model"].covered == 0
    assert measured["model"].total == 9


def test_legacy_coverage_payload_still_round_trips():
    unknown = {"covered": None, "total": None, "basis": "unavailable"}
    payload = dict(code=unknown, component=unknown, system=unknown)
    assert SuiteCoverage.model_validate(payload).model_dump() == payload
    payload["model"] = {"covered": 1, "total": 9, "basis": "model edges"}
    assert SuiteCoverage.model_validate(payload).model_dump() == payload
