# Measured course coverage (candidate methodology)

The grading report distinguishes code, component, system and model coverage.
The previous report deliberately emitted unknown counts; the new own-system
report includes measured counts. This is a Team 105 methodology pending
confirmation against the course/pod's required inventories. It is not a
measurement of the whole product or the peer's source.

- **Code:** unique executed Python statement lines / all executable statement
  lines (coverage.py analysis) in main.py, incident_store.py, evidence_store.py,
  request_models.py, request_preparation.py, triage.py, disclosure_templates.py,
  contract_schemas.py, auth/permissions.py, course_system.py, system_sessions.py,
  course_fixtures.py. Entire files are counted, not just functions observed.
  Imports/startup/setup are not credited. The tracer runs for the composed
  delivery lifespan, and records only under the selected course request lease.
  ContextVar propagation isolates AnyIO worker requests. Run with one worker
  and without a competing debugger/coverage tracer. Existing worker threads
  predating instrumentation may undercount; no product, other session or
  pytest results are credited. This is line coverage, not branch coverage.
- **Component:** seven functional groups of the nine-operation course API
  (health, reset, storage/retrieval, assessment, human review, relationships,
  disclosure). A group is credited only when every mapped operation has a
  successful-response passing check. Product-only functionality is outside
  this historical contract scope.
- **System:** distinct method/path/status combinations in the checked-in
  Phase 2 contract with a passing case, divided by all declared combinations.
  Untested errors remain in the denominator; repeated cases count once.
- **Model:** the nine edges of docs/models/incident-state.mmd, including
  creation and the disclosure self-loop. Passing mapped behavioral assertions
  are required. Two direct review decision edges are currently untested.
  CLOSED has no incoming edge in that model; do not invent a transition.
  This measures the incident state model, not every architecture/data diagram.

See course_coverage_plan.py for exact mappings. Failed, errored or skipped
cases do not credit component, system or model coverage. Code lines can
execute during a failed case; line coverage is execution, not correctness.
Unknown peer coverage stays unknown; no peer line coverage is inferred
from our code. Old reports without model remain readable.

## Verify locally

Install requirements, run pytest without pytest-cov, then start the composed
local app using python -m delivery_app --local. From another terminal run:

    python -m course_acceptance --local --output .team-local/acceptance/coverage.json

Inspect report.coverage in that JSON. Verify numerical covered/total/basis
entries for all four dimensions, and compare the system code measure with
the tester's code measure for the same session. A fresh system session starts
at zero covered lines. The saved tester report is immutable.

The four ratios, not the pytest pass count, are averaged equally by the rubric.
Do not promise a grade until real measurements and the accepted scope are
confirmed. The grading scope may require additional component/model
inventories; revise the inventory based on explicit course guidance, not the
desired percentage. Deploy the tested version and generate a fresh self-run
before submitting any new coverage evidence.
