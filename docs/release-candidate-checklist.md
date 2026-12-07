# Phase 6 release candidate verification

## Validation record

The operator reported 1,179 passed, 5 skipped, zero failures for the combined
SQLite suite before the final importer locking change. Repeat the regression
suite against the current commit. PostgreSQL concurrency and deployment
validation remain pending. Do not interpret SQLite skips as passes.

## Release gates

- Run the complete SQLite and dedicated local PostgreSQL test suites.
- Verify the dashboard with synthetic data: login/logout, account creation,
  optional role rationale, validation feedback, incident submission,
  assessment, evidence append/correction, review history, related incidents,
  and non-final disclosure generation.
- Open one incident in two authenticated browser sessions. Append evidence
  in one, then submit a review against the old revision in the other.
  Confirm HTTP 409 and no accepted review until refreshed.
- Verify contributor restrictions and reviewer attribution.
- Verify isolated /system and /tester routes and independent product storage.
- Review and reconcile the original team PRs without overwriting the release
  candidate or merging a duplicate set of changes.

## Production cutover (operator approval required)

1. Confirm a restorable PostgreSQL backup and maintenance window. Pause any
   Team 102 writers. Keep the remote forwarder disabled.
2. Verify Render DATABASE_URL, COURSE_TEST_DATABASE_URL,
   COURSE_TEST_ALLOW_SHARED_DATABASE and PUBLIC_BASE_URL settings. Never
   put credentials in tracked files or test against production.
3. Review the final release candidate PR. Deploy only after approval and
   regression verification. Product startup runs migrations; the unified
   Alembic head is 0005_merge_accounts_evidence.
4. Provision the first administrator using python -m create_admin in a
   trusted environment explicitly configured for the migrated product database.
   Do not expose a public bootstrap route or share the password in chat/logs.
5. Confirm /health, /dashboard, anonymous incident requests returning 401,
   authenticated access, and isolated course testing. Never use product
   reset to verify deployment.
6. Run python -m team102_dedupe without --apply and inspect the plan. Do not
   apply cleanup until the backup, proposed deletions, relabeling and
   manual-review cases are approved.
7. Configure SEC450_KEY in the scheduler's secret environment. Run
   python -m team102_sync --dry-run first, then a supervised real import
   after approval. Configure a 30-minute Render cron schedule if the team
   approves the service and cost. The web service and scheduler must use
   the intended product database. Do not enable the remote forwarder.
8. Check import errors, audit integrity and scheduler logs. The sync job
   defaults to a 48-hour lookback and skips known report identities; it is
   not a historical reconciliation or automatic refresh of changed reports.
   Truncated listing windows and failed imports require follow-up.

## Deferred

- Dashboard layout and usability polish (optional, not a deployment gate).
- Automatic refresh of already-imported upstream reports and durable catch-up
  tracking.
- Full product OpenAPI security documentation.
- Review revision remains optional for legacy contract compatibility;
  the dashboard supplies it. Strict revision requirements for all product
  clients need a separately reviewed contract decision.
