"""Explicit black-box coverage inventory for the historical nine-operation contract.

A passing case credits its declared operation/status, and only mapped
successful behavioral checks credit components and model transitions.
Unknown peer scope stays unknown. This is not code coverage or a claim
of pod-wide agreement.
"""
from phase2_schema import load_contract, operation_inventory
from testing_protocol import CoverageMeasure

BASE = "/api/v1"
DETAIL = BASE + "/incidents/{incidentId}"

# Every required operation must have a passing successful-response case.
COMPONENTS = {
    "health": {("GET", BASE + "/health")},
    "isolated reset": {("POST", BASE + "/test/reset")},
    "incident storage/retrieval": {
        ("POST", BASE + "/incidents"), ("GET", BASE + "/incidents"), ("GET", DETAIL),
    },
    "assessment": {("POST", DETAIL + "/assessment")},
    "human review": {("POST", DETAIL + "/review")},
    "relationships": {("POST", DETAIL + "/related")},
    "disclosure": {("POST", DETAIL + "/disclosure")},
}

# Every edge in docs/models/incident-state.mmd, including two currently
# untested direct decision branches. Closure has no modeled incoming edge.
MODEL = {
    "creation": {"create.primary", "get.primary-stored"},
    "received to potentially material": {"assessment.primary-advisory", "get.primary-advisory-state"},
    "received to under review": {"assessment.routine-advisory", "get.routine-advisory-state"},
    "potentially material to material": {"review.primary-material"},
    "potentially material to not material": {"model.positive-not-material"},
    "under review to material": {"model.negative-material"},
    "under review to not material": {"review.routine-not-material"},
    "not material to material": {"review.routine-escalation"},
    "material disclosure self-loop": {"disclosure.nonfinal-draft"},
}


def measure_plan(cases, results):
    passed = {result.test_id for result in results if result.outcome == "pass"}
    declared = {
        (row["method"], row["path"], status)
        for row in operation_inventory(load_contract())
        for status in row["successStatuses"] + row["errorStatuses"]
    }
    observed = {
        case.operation for case in cases
        if case.test_id in passed and case.operation is not None
    } & declared
    successful = {(method, path) for method, path, status in observed if 200 <= status < 300}
    return {
        "component": CoverageMeasure(
            covered=sum(required <= successful for required in COMPONENTS.values()),
            total=len(COMPONENTS),
            basis="Functional components of the nine-operation course API; all mapped successful operation checks required per component; excludes product-only authentication, dashboard and importer.",
        ),
        "system": CoverageMeasure(
            covered=len(observed), total=len(declared),
            basis="Distinct method/path/status combinations in contracts/phase2-v1.0.0.openapi.json with passing schema and behavioral cases; untested declared errors remain in denominator.",
        ),
        "model": CoverageMeasure(
            covered=sum(required <= passed for required in MODEL.values()),
            total=len(MODEL),
            basis="Incident-state model transition coverage from passing mapped behavioral checks; all nine edges in docs/models/incident-state.mmd; CLOSED has no incoming transition in that model.",
        ),
    }
