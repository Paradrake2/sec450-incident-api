# System models (Phase 6 release)

These models describe the Phase 6 delivery composition: the product API with accounts, role-based access, the review dashboard, evidence revisions and audit trail, provider-assisted analysis, the Form 8-K filing deadline and versioned drafts, the scheduled Team 102 sync, and the isolated system and configured incident tester. The end-to-end business workflow is in [incident-to-disclosure.mmd](models/incident-to-disclosure.mmd) and [product-workflow.md](product-workflow.md). They describe implemented components; release identity and live acceptance evidence are maintained separately.

AI analysis is advisory and optional (`PRODUCT_AI_ENABLED`); a human records every materiality decision. A closing operation and SEC filing are not implemented; filing and amendments happen outside the system. The implemented assessment is the deterministic advisory screening in `triage.py`.

## Component and deployment model

The standalone diagram is [architecture.mmd](models/architecture.mmd).

```mermaid
flowchart TB
    subgraph product["Product (root facade)"]
        browser["Reviewer / contributor browser"] --> dashboard["/dashboard\nStatic review UI"]
        browser --> auth["/auth login, logout, me\n/accounts admin routes\nArgon2id hashes, HttpOnly session cookie, CSRF"]
        caller["Product API caller"] --> root["Incident routes /api/v1\n+ evidence and audit extensions\nRBAC: contributor, reviewer, administrator"]
        dashboard --> root
        dashboard --> workflow["Workflow routes /api/v1/incidents/{id}/workflow\nAnalysis runs, filing deadline,\nForm 8-K drafts, versions and PDF"]
        workflow --> normal
        auth --> normal
        root --> normal[("Product PostgreSQL database\nIncidents, reviews, relations, drafts,\nevidence revisions, audit events, accounts,\nanalysis runs, deadlines, draft versions,\nsource snapshots and observations")]
    end
    subgraph intake["Team 102 intake"]
        cron["Render cron job every 30 min\npython -m team102_sync\n48-hour lookback"] --> source["Team 102 read-only Query API\nAPI key SEC450_KEY"]
        manual["Operator CLI\nteam102_import --create-incident"] --> source
    end
    workflow --> ai["Gemini API, or OpenAI Responses API\nOptional; PRODUCT_AI_ENABLED\nRule-based screening without it"]
    cron --> normal
    manual --> normal
    subgraph course["Course testing (isolated)"]
        runner["External test runner"] --> system["Isolated system at /system\n/test/setup and /test/report"]
        runner --> tester["Configured tester at /tester\n/test/setup, /test/run, /test/report"]
        system --> registry["SystemSessionRegistry\nUp to 256 retained stores, optional session header"]
        fixtures["team105-incident-v1\nCandidate synthetic fixtures\nNot pod approved"] --> registry
        registry --> scoped[("One generated PostgreSQL schema per session\nLocal mode can use disposable SQLite")]
        system --> isolated["Incident facade\nSame incident handlers, trusted request store\nNo product auth: server-installed context only"]
        isolated --> scoped
        tester --> coordinator["TesterCoordinator\nOne run and immutable report per session\nUp to 256 sessions, measured coverage"]
        coordinator --> suite["46-case incident suite\n41 executable checks + 5 explicit gaps"]
        suite --> gateway["HttpTargetGateway\nExact approved bases, bounded HTTPS requests"]
        gateway --> system
    end
    gateway --> peer["Team 102 approved system base\nRead-only peer acceptance checks\nNo reset or incident writes"]
```

`delivery_app:create_app` composes three facades. The product facade serves the root incident API, `/auth`, `/accounts` and `/dashboard`, and enforces roles on every incident route (`auth/permissions.py`): any signed-in role can read and submit, only `REVIEWER` or `ADMINISTRATOR` can assess, review, relate and draft, and only `ADMINISTRATOR` can reset. Anonymous product requests return `401`; `/system` exposes course controls and the same incident handlers with isolated storage; `/tester` exposes the configured HTTP runner. Product docs remain `/docs`, isolated incident docs are `/system/docs`, system-control docs are `/system/test/docs`, and tester docs are `/tester/docs`. `main:app` remains an independently usable product entry point; it does not select this delivery composition automatically.

The public factory requires an explicit `COURSE_TEST_DATABASE_URL`. Each course session owns a generated `sec450_course_*` schema with no `public` search-path fallback. Sharing the same physical database as the product store requires the explicit trusted `COURSE_TEST_ALLOW_SHARED_DATABASE=1` opt-in. This is storage isolation within our service, not an agreement to share a database with Team 102. Local mode may instead use disposable SQLite files.

The delivery uses **one worker**. It retains up to **256 system sessions and 256 tester sessions** (`delivery_app.MAX_SESSIONS`) in process memory; capacity rejects further setup rather than evicting stores or saved reports. System stores are retained until graceful shutdown. Reports and session routing do not survive a restart, and abrupt termination may leave course schemas requiring operator cleanup. One headerless suite may use the newest prepared session; explicit `X-Test-Session-Id` selects an older retained store. A store permits one active incident request, and setup is rejected while any incident request is active. These are documented local adapter choices, not a confirmed pod-wide session agreement.

Only the exact configured own `/system` base is authorized for reset and subsequent incident writes by this suite. An approved peer base permits transport access but does not grant permission for destructive tests. The current Team 102 target therefore receives read-only incident compatibility probes; its different logs/report API cannot be declared interchangeable with the nine-operation incident contract.

## Incident state model

The standalone diagram is [incident-state.mmd](models/incident-state.mmd).

```mermaid
stateDiagram-v2
    [*] --> RECEIVED: create incident
    RECEIVED --> POTENTIALLY_MATERIAL: assess, advisory flag true
    RECEIVED --> UNDER_REVIEW: assess, advisory flag false
    POTENTIALLY_MATERIAL --> MATERIAL_CONFIRMED: review MATERIAL
    POTENTIALLY_MATERIAL --> NOT_MATERIAL: review NOT_MATERIAL
    UNDER_REVIEW --> MATERIAL_CONFIRMED: review MATERIAL
    UNDER_REVIEW --> NOT_MATERIAL: review NOT_MATERIAL
    NOT_MATERIAL --> MATERIAL_CONFIRMED: later review MATERIAL
    MATERIAL_CONFIRMED --> MATERIAL_CONFIRMED: generate non-final draft, append version
    note right of RECEIVED
        Assessment only in RECEIVED.
        Review requires an assessed state.
        State violations return 409.
    end note
    note right of MATERIAL_CONFIRMED
        Product review requires a REVIEWER or ADMINISTRATOR session
        and screening of the current evidence (409 SCREENING_REQUIRED).
        Stale evidenceRevision returns 409 STALE_EVIDENCE.
        First MATERIAL starts the 4-business-day filing deadline.
        No downgrade or filing transition exists.
    end note
    state "CLOSED" as CLOSED
    note right of CLOSED
        Accepted enum / legacy state only.
        No public operation enters CLOSED.
        Review and related writes reject CLOSED.
    end note
```

Assessment is advisory: a false flag still enters `UNDER_REVIEW`. A human decision is required to reach either `MATERIAL_CONFIRMED` or `NOT_MATERIAL`; the latter can later escalate. Reassessment, repeated negative review, and a material downgrade are rejected. Assessment and review use conditional state updates so competing stale transitions return `409`; a successful review and its appended history record commit in one transaction. Disclosure creates another non-final draft without changing state. Related links do not change incident state.

`CLOSED` remains in the contract enum and list filter but has no implemented public transition. The model deliberately does not invent a close endpoint. On the product API the reviewer is the signed-in user (`reviewer_user_id`); a review that sends an outdated `evidenceRevision` returns `409 STALE_EVIDENCE`. Under `/system` the reviewer is submitted text, as in the historical contract. A stored material decision is not legal approval or an SEC filing.

## Persistent data model

The standalone diagram is [data.mmd](models/data.mmd).

```mermaid
erDiagram
    INCIDENTS ||--o{ INCIDENT_REVIEWS : records
    INCIDENTS ||--o{ DISCLOSURE_DRAFTS : generates
    INCIDENTS ||--o{ INCIDENT_RELATIONS : incident_a
    INCIDENTS ||--o{ INCIDENT_RELATIONS : incident_b
    SOURCE_REPORT_SNAPSHOTS ||--o{ SOURCE_REPORT_OBSERVATIONS : observed_as
    INCIDENTS ||--o{ INCIDENT_EVIDENCE : "evidence revisions"
    INCIDENT_EVIDENCE |o--o| INCIDENT_EVIDENCE : supersedes
    SOURCE_REPORT_SNAPSHOTS |o..o{ INCIDENT_EVIDENCE : "source_snapshot_id (logical, no FK)"
    INCIDENTS |o..o{ AUDIT_EVENTS : "incident_id (logical, no FK)"
    AUTH_USERS |o--o{ INCIDENT_REVIEWS : "reviewer_user_id"
    AUTH_USERS ||--o{ AUTH_USER_ROLES : "holds"
    AUTH_ROLES ||--o{ AUTH_USER_ROLES : "granted as"
    AUTH_USERS ||--o{ AUTH_USER_SESSIONS : "signs in"
    INCIDENTS ||--o{ INCIDENT_ANALYSIS_RUNS : "analyzed in"
    INCIDENTS ||--o| INCIDENT_FILING_DEADLINES : "first material determination"
    INCIDENT_REVIEWS ||--o| INCIDENT_FILING_DEADLINES : "starts"
    DISCLOSURE_DRAFTS ||--o| DISCLOSURE_VERSIONS : "versioned as"
    DISCLOSURE_VERSIONS |o--o{ DISCLOSURE_VERSIONS : "parent of"
    INCIDENT_REVIEWS ||--o{ DISCLOSURE_VERSIONS : "based on"
    INCIDENT_REVIEWS ||--o| DISCLOSURE_GENERATION_ATTEMPTS : "generation for"
    INCIDENTS {
        string id PK
        string title
        text log
        datetime occurred_at
        datetime created_at
        string source "nullable"
        string state
        text assessment "nullable JSON snapshot"
        text review "nullable latest JSON snapshot"
        text related "legacy JSON; not authoritative"
    }
    INCIDENT_REVIEWS {
        string id PK
        string incident_id FK
        string decision
        text reviewer "username, or submitted text on /system"
        uuid reviewer_user_id FK "nullable; null for historical reviews"
        text rationale "nullable"
        datetime reviewed_at
    }
    INCIDENT_RELATIONS {
        string incident_a_id PK,FK
        string incident_b_id PK,FK
    }
    DISCLOSURE_DRAFTS {
        string id PK
        string incident_id FK
        text draft
        datetime generated_at
        boolean final "false in application responses"
    }
    SOURCE_REPORT_SNAPSHOTS {
        string id PK
        string source_system
        string source_report_id
        string canonical_sha256
        string raw_sha256
        bytes original_content
        datetime imported_at
    }
    SOURCE_REPORT_OBSERVATIONS {
        string id PK
        string snapshot_id FK
        datetime fetched_at
        text source_url
        text request_id "nullable"
        string retrieval_method
        string raw_sha256
    }
    INCIDENT_EVIDENCE {
        string id PK
        string incident_id FK "UNIQUE with revision"
        int revision "per-incident, starts at 1"
        string kind "submitted_log | source_report | note"
        text content
        string content_sha256
        string source_snapshot_id "nullable"
        string supersedes_id FK "nullable; UNIQUE"
        text reason "nullable; set on corrections"
        text submitted_by "nullable actor"
        datetime submitted_at
    }
    AUDIT_EVENTS {
        string id PK
        datetime recorded_at
        string action
        string incident_id "nullable, indexed"
        string entity_id "nullable"
        text actor "nullable"
        text detail "JSON; no raw evidence"
    }
    AUTH_USERS {
        uuid id PK
        string username "unique, lowercase"
        string email "unique, lowercase"
        text password_hash "Argon2id"
        string display_name
        boolean is_active
        boolean must_change_password
        datetime created_at
        datetime updated_at
    }
    AUTH_ROLES {
        int id PK
        string name "CONTRIBUTOR | REVIEWER | ADMINISTRATOR"
        text description
    }
    AUTH_USER_ROLES {
        int id PK
        uuid user_id FK
        int role_id FK
        uuid granted_by FK "nullable"
        datetime granted_at
        text grant_reason
        uuid revoked_by FK "nullable"
        datetime revoked_at "nullable; one unrevoked grant per user and role"
        text revocation_reason "nullable"
    }
    AUTH_USER_SESSIONS {
        uuid id PK
        uuid user_id FK
        string token_hash "SHA-256 digest, unique"
        datetime created_at
        datetime expires_at "8 hours"
        datetime revoked_at "nullable"
    }
    INCIDENT_ANALYSIS_RUNS {
        string id PK
        string incident_id FK "indexed"
        int revision "evidence revision analyzed"
        string engine "provider, e.g. gemini or openai"
        string model
        text result "nullable JSON"
        string error_code "nullable"
        string error_message "nullable"
        datetime created_at
    }
    INCIDENT_FILING_DEADLINES {
        string incident_id PK,FK
        string review_id FK
        datetime determined_at
        datetime due_at "4 business days, 5:30 pm ET"
        string basis "REVIEW_RECORDED | REVIEWER_SUPPLIED"
    }
    DISCLOSURE_VERSIONS {
        string draft_id PK,FK
        string review_id FK
        string parent_id FK "nullable"
        int revision
        text actor
        string kind
        string engine
        string model "nullable"
        text source_material "nullable"
        text reason "nullable"
        text reviewed_by "nullable"
        datetime reviewed_at "nullable"
        text review_note "nullable"
        text form_data "nullable; Form 8-K fields (0007)"
        bytes form_pdf "nullable; exact PDF bytes (0007)"
    }
    DISCLOSURE_GENERATION_ATTEMPTS {
        string review_id PK,FK
        string attempt_id
        string status "RUNNING | FAILED | COMPLETED | SUPERSEDED"
        datetime lease_until
        string error_code "nullable"
        string error_message "nullable"
    }
```

The incident, review, relation, draft, evidence and audit tables exist in the normal application store and independently in each course store. `incident_relations` stores each undirected relation once with the composite key `(incident_a_id, incident_b_id)` and check `incident_a_id < incident_b_id`; serialization obtains symmetric related IDs from this table. `incidents.related` is retained for legacy compatibility and backfill. `incidents.review` is the latest review snapshot; `incident_reviews` retains accepted decisions in append order. Old overwritten decisions cannot be reconstructed during legacy backfill.

The source-evidence tables have separate metadata and are managed by the product Alembic migrations. A unique `(source_system, source_report_id, canonical_sha256)` identifies each semantic source snapshot, preserving its first raw representation; every fetch adds an observation with its raw digest and retrieval provenance. Fixture and API sources have separate identities. Snapshot plus observation writes are transactional. No foreign key links snapshots to incidents; the link is the incident's `team102:report:<id>` source (unique index from migration `0003`) and the `source_snapshot_id` on its `source_report` evidence rows. `team102_import --create-incident` and the scheduled `team102_sync` create the incident, its revision 1 evidence and a `report.imported` audit event in one transaction.

`incident_evidence` and `audit_events` are append-only; see [evidence and audit](evidence-audit.md). The account tables (`auth_*`) exist only in the product database; course stores contain an empty user table for the review foreign key.

The incident reset deletes the incident tables, evidence and audit rows in dependency order. Under `/system`, it then reseeds the configured candidate fixtures in the same transaction. Product-root reset remains delete-only and does not delete the source snapshot or observation tables. Candidate fixture labels are synthetic engineering oracles, not agreed materiality labels.

## Request and validation model

The standalone diagram is [request-flow.mmd](models/request-flow.mmd).

```mermaid
flowchart TB
    incoming["Incident request"] --> mounted{"Under /system/api/v1?"}
    mounted -->|yes| lease["Require prepared session\nExplicit X-Test-Session-Id or latest ready store\nNo normal database fallback"]
    mounted -->|no| normal["Normal facade selects configured application engine"]
    lease --> media
    normal --> media
    media{"Create, review, or related POST\nwith application/json?"} -->|wrong media| unsupported["415 structured error"]
    media -->|valid or not applicable| envelope{"JSON envelope parses?"}
    envelope -->|no| syntax["400 syntax error before dependencies"]
    envelope -->|yes| existing{"Review or related operation?"}
    existing -->|yes| lookup["Look up primary incident in selected request session"]
    lookup -->|missing| absent["404 structured error"]
    lookup -->|found| fields["Validate decoded body fields\nRelated extras accepted and ignored"]
    existing -->|no| other["Route dependency / body validation\nAssessment and disclosure look up incident in handler"]
    fields -->|invalid| invalid["400 structured error"]
    fields -->|valid| guards["State and domain guards\nRelated target existence; duplicate link checks"]
    other --> guards
    guards -->|related target missing| absent
    guards -->|invalid transition or duplicate| conflict["409 structured error"]
    guards -->|allowed| transaction["Execute route transaction on selected store\nReview state + history committed together"]
    transaction --> success["Serialize typed response\nRelease request session and course lease"]
```

The precedence shown for primary lookup before field validation applies to **review and related** bodies. FastAPI parses the JSON envelope first, so malformed JSON returns syntax `400` before dependency lookup. Media checks precede those operations. Related-target lookup happens after a valid `relatedIncidentId` body; absence returns `404`. Other routes retain their own declared body/dependency behavior. All operations resolve their SQLAlchemy session from server-owned state; request parameters cannot choose a database.

Create timestamps must be timezone-bearing RFC 3339 strings; numeric epochs, dates, and naive timestamps are invalid. Optional input `source` and review `rationale` can be omitted but cannot be explicit `null`; their response fields may be `null`. Create and review bodies reject extra fields, while related bodies accept and ignore extras as the recovered contract specifies. Responses use the typed incident/assessment/disclosure schemas. The original versioned contract remains separate from the generated OpenAPI.

## Tester lifecycle model

The standalone diagram is [tester-lifecycle.mmd](models/tester-lifecycle.mmd).

```mermaid
stateDiagram-v2
    [*] --> PREPARING: POST /test/setup with approved target_url
    PREPARING --> READY: target setup returns 201 with matching session_id
    PREPARING --> [*]: preparation fails; reservation released; no tester session
    READY --> RUNNING: first POST /test/run claims session
    RUNNING --> COMPLETED: all cases attempted and final report stored
    RUNNING --> ABORTED: timeout, cancellation, or unexpected runner failure
    COMPLETED --> COMPLETED: GET /test/report returns detached stored snapshot
    ABORTED --> ABORTED: GET /test/report returns partial report with remaining skips
    note right of READY
        GET report before completion returns 409.
        Unknown session returns 404.
    end note
    note right of RUNNING
        Another run returns 409.
        Case-level target failures are results;
        they need not abort the suite.
    end note
    note right of COMPLETED
        Completed and aborted sessions cannot rerun.
        Session/report retention is process-local.
        Capacity rejects new setup without eviction.
    end note
```

Delivery setup has a 30-second deadline; a suite has a 90-second deadline, with bounded individual HTTP calls. A returned target error is classified as a case result where possible. On runner abort, the active interrupted case becomes an error and unstarted cases become skips; the partial report is retained. Run or report counts do not establish source line coverage. Uninstrumented code coverage and unagreed component/system inventories remain `null` with an explanatory basis.

The 46-case inventory includes five explicit unresolved checks for shared fixture agreement, shared classification labels, closure, failure injection, and disclosure content quality. Those skips remain visible even when every executable self-check passes. Bidirectional deployed testing and pod agreement are separate evidence requirements.

## Consistency and verification references

| Model | Implementation anchor | Verification anchor |
| --- | --- | --- |
| Composition and store isolation | `delivery_app.py`, `course_system.py`, `system_sessions.py`, `main.create_incident_app` | `test_system_sessions.py`, `test_database.py`, delivery integration tests |
| Incident transitions and transaction boundaries | `main.assess`, `main.review`, `main.relate`, `main.disclosure` | `test_api.py`, `test_review.py`, `test_disclosure.py`, `test_concurrency.py` |
| Incident and source data | `main` ORM rows, `report_import_store.py`, `migrations/versions/0002_report_imports.py` | Relationship/history tests and `test_report_import_store.py` |
| Request preparation and wire constraints | `request_models.py`, `request_preparation.py`, `contract_schemas.py` | `test_request_models.py`, `test_request_preparation.py`, `test_request_alignment.py`, `contract_audit.py` |
| Accounts, roles and review attribution | `auth/`, `auth/permissions.py`, `migrations/versions/0004_account_foundation.py` | `test_session_auth.py`, `test_account_service.py`, `test_dashboard_accounts.py`, `test_review_dashboard.py` |
| Evidence revisions and audit trail | `evidence_store.py`, `main.add_incident_evidence`, `audit_check.py`, `migrations/versions/0004_evidence_audit.py` | `test_evidence_audit.py`, `test_audit_integrity.py` |
| Team 102 import and scheduled sync | `team102_import.py`, `team102_sync.py`, `render.yaml` cron job | `test_team102_import.py`, `test_team102_incident_import.py`, `test_team102_sync.py` |
| Analysis, deadline and Form 8-K workflow | `incident_workflow.py`, `incident_analysis.py`, `incident_deadline.py`, `item_105_form.py`, migrations `0006` and `0007` | `test_incident_workflow.py`, `test_incident_analysis.py`, `test_incident_deadline.py`, `test_form8k_document.py`, `test_document_analysis_workflow.py` |
| Tester lifecycle and target access | `tester_core.py`, `tester_http.py`, `tester_targets.py`, `incident_suite.py` | `test_tester_core.py`, `test_tester_http.py`, `test_tester_targets.py`, `test_incident_suite.py` |

Preserve this distinction when preparing the submission: a model documents what the code does; a passing local test documents an observed local behavior; only a run against the identified deployed commit supports a deployed result. Shared fixture approval, the pod's current interface scope, and both directions of cross-team testing remain coordination and evidence work.
