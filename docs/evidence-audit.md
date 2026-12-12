# Phase 6: Evidence revisions, corrections and audit trail

These are implementation extensions, like `/reviews` and `/disclosures`. The common contract (OpenAPI 3.1.0, version 1.0.0, nine operations) is unchanged, and `GET /incidents/{id}` still returns the originally submitted `log`.

## Evidence

The `incident_evidence` table is append-only. Every incident starts with revision 1:

| How the incident was created | Revision 1 |
| --- | --- |
| `POST /api/v1/incidents` | `submitted_log`, the submitted log text |
| Team 102 import (`--create-incident`) | `source_report`, the converted log, with `sourceSnapshotId` set |
| Course fixtures, or a database from before this change | `submitted_log`, added by the seed or by the startup backfill |

Every later item takes the incident's next revision number. **The incident's evidence revision is its highest `revision`.** The evidence set as of revision N is: the rows with `revision ≤ N`, minus any row superseded by another row with `revision ≤ N`.

### `POST /api/v1/incidents/{incidentId}/evidence` → 201

```json
{"content": "EDR shows lateral movement to 3 more hosts"}
{"content": "EDR shows 5 more hosts", "supersedesEvidenceId": "<id>", "reason": "Recount after full scan"}
```

The first form adds a `note`. The second adds a correction: a new row that supersedes the old one and keeps its kind. The old row is never changed. Only the latest version of an item can be corrected.

| Status | `error` | When |
| --- | --- | --- |
| 415 | `UNSUPPORTED_MEDIA_TYPE` | Not `application/json` |
| 404 | `INCIDENT_NOT_FOUND` | Unknown incident, checked before body fields |
| 400 | `INVALID_REQUEST` | Blank or over-long `content` (max 100,000 chars); an unknown field; explicit `null`; `reason` missing or blank on a correction |
| 404 | `EVIDENCE_NOT_FOUND` | `supersedesEvidenceId` is not evidence of this incident |
| 409 | `INVALID_STATE` | Incident is `CLOSED` |
| 409 | `EVIDENCE_SUPERSEDED` | The target was already corrected, including by a concurrent request |
| 409 | `EVIDENCE_CONFLICT` | A concurrent write took the same revision number; reload and retry |

Adding evidence does not change the incident's state. Evidence can still be added after `MATERIAL_CONFIRMED`, because later information may require an amended filing.

### `GET /api/v1/incidents/{incidentId}/evidence` → 200

This returns every row, oldest first, with `id`, `revision`, `kind`, `content`, `contentSha256`, `sourceSnapshotId`, `supersedesEvidenceId`, `supersededByEvidenceId`, `reason`, `submittedBy` and `submittedAt`. A row whose `supersededByEvidenceId` is `null` is current.

### Team 102 re-imports

Suppose a re-import fetches **changed** report content, so a new snapshot is stored. The importer then adds a `source_report` correction that links the new snapshot and supersedes the incident's current source evidence. The incident row, its state and its reviews are not touched. A re-import with identical content adds no evidence.

## Audit trail

The `audit_events` table is also append-only. Each accepted write stages one event (two for `/related`, one per incident) in the same transaction as the change. A rejected or rolled-back write therefore leaves no event.

| Write | `action` | `detail` |
| --- | --- | --- |
| Create (new incident only) | `incident.created` | `source`, `contentSha256` |
| Assessment | `incident.assessed` | `fromState`, `toState`, `potentiallyMaterial` |
| Review | `review.recorded` | `decision`, `submittedReviewer`, `fromState`, `toState`, `evidenceRevision` (at submission) |
| Related link | `relation.added` | `otherIncidentId` |
| Disclosure draft | `disclosure.generated` | `evidenceRevision` (at generation) |
| Evidence | `evidence.added` / `evidence.corrected` | `revision`, `supersedesEvidenceId`, `contentSha256` |
| Team 102 import | `report.imported` | `observationId`, `incidentCreated`, `snapshotCreated`, `evidenceId` |

`entityId` holds the id of the review, draft, evidence row, related incident or snapshot. `detail` never contains raw evidence text.

`GET /api/v1/incidents/{incidentId}/audit` returns the events oldest first: `id`, `recordedAt`, `action`, `entityId`, `actor`, `detail`.

**Evidence revision at submission:** `evidenceRevision` is the incident's latest evidence revision when the review was saved or the draft was generated. For a draft, that is exactly the evidence it was built from. For a review, it is **not necessarily the revision the reviewer opened**: if evidence is added after the reviewer loads the incident but before they submit, the event records the newer revision. So a review whose `evidenceRevision` is lower than the current revision is definitely stale, but a matching number doesn't prove the reviewer saw the latest evidence. Issue #19 tracks having the dashboard send the revision it showed the reviewer, and rejecting the review if newer evidence exists.

## Consistency check

`python -m audit_check` reads the configured `DATABASE_URL` and changes nothing. It prints a JSON report and exits with 1 if it finds any of these problems:

| Problem | Meaning |
| --- | --- |
| `missing_revision_one` | An incident has no evidence |
| `revision_gap` | Revisions are not 1, 2, 3, ... |
| `bad_revision_one` | Revision 1 is not the submitted log or source report |
| `content_hash_mismatch` | Content no longer matches its stored SHA-256 |
| `bad_supersedes` / `correction_without_reason` | A correction points at a missing, later or other-incident row, or has no reason |
| `unaudited_evidence` | An evidence row after revision 1 has no audit event |
| `event_evidence_mismatch` | An evidence event's hash or id doesn't match the row |
| `event_without_row` | A review or draft event points at a missing row |
| `event_for_unknown_incident` / `bad_event_detail` | An event names a missing incident, or its detail isn't JSON |

`test_audit_integrity.py` covers the checker. It also checks that every write route is audited, that a write can't commit if its audit event fails, that no event copies raw evidence text, and that isolated course stores keep their own trail.

## Actor

Routes record `request.state.actor` as `actor` and as `submittedBy` on evidence. Authentication middleware should set it to the account id. Until then it is `null`. Imports use `team102-importer`. A review's `submittedReviewer` is the submitted text, not a verified identity.

## Limits

- **Append-only** describes application behavior: no code path updates or deletes these rows except the synthetic `POST /api/v1/test/reset`, which clears everything. A test enforces this. It does not protect against a database owner, and there is no hash chain.
- **Not audited:** reads, and `team102_import` without `--create-incident`. That path already records every fetch as a source observation.
- **Review revision** is recorded at submission, not as opened by the reviewer (#19).
- **History before this change** cannot be reconstructed. The startup backfill adds revision 1 but writes no audit events.
- **Schema:** migration `0004_evidence_audit` creates both tables, or accepts them if startup already created them with matching columns. Run `python -m migration_tools upgrade` before using the Team 102 importer.
