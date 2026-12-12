# Incident-to-disclosure handoff

This release extends the team's authenticated dashboard with evidence-level AI analysis, human materiality review, deadline tracking, and editable Form 8-K Item 1.05 drafts. The review branch combines `main` with `phase6/release-candidate`, which contains the teammate dashboard and its account, evidence and audit foundations.

## Review the workflow

1. Sign in to `/dashboard` with a reviewer account and submit a synthetic incident. Add a second source in **Evidence**, such as a synthetic finance update.
2. In **Analysis**, run Gemini and check that both evidence documents have their own cited summary. The incident-level recommendation supports the business team's review. Rule-based screening is also available.
3. In **Decision**, confirm a synthetic material incident. The current time is the default. Use the earlier-time option for an actual prior determination. The first material determination starts the four-business-day filing clock. A non-material decision leaves it idle.
4. In **Disclosure**, open the draft or retry generation after a provider failure. A manual template is available. The editable cover date is suggested from the first materiality determination in Eastern time. Confirm it for the events reported in the filing.
5. Edit the form, save a new version, record review, and download that version's PDF. Each saved version retains its form fields and exact PDF bytes. Expand a row in **Audit** to find the case ID, event ID, actor, and associated record ID.

## Render handoff

- Review the deployment branch and approval steps in the [release checklist](release-candidate-checklist.md). The web service is `sec450-incident-api`. Its existing build and start commands are in [render.yaml](../render.yaml).
- Verify `DATABASE_URL`, `COURSE_TEST_DATABASE_URL`, and `PUBLIC_BASE_URL` against the intended environment. Product startup upgrades PostgreSQL through Alembic revision `0007_item_105_document`. Operators can explicitly run `python -m migration_tools upgrade` as documented in the release checklist. Retain a restorable database backup for cutover.
- Configure these in the Render **web service** environment for Gemini analysis and drafting.

  | Variable | Value |
  | --- | --- |
  | `PRODUCT_AI_ENABLED` | `true` |
  | `PRODUCT_AI_PROVIDER` | `gemini` |
  | `PRODUCT_AI_MODEL` | `gemini-3.1-flash-lite` |
  | `GEMINI_API_KEY` | Credential stored in Render secret settings |
  | `PRODUCT_AI_AUTO_ANALYSIS` | Optional. Set `true` to queue analysis when evidence is submitted or updated. |

- The Team 102 cron job has a separate environment. Configure AI there only if the team wants the job to auto-analyze approved imported evidence. Its import credential is `SEC450_KEY`.
- The provider receives the incident title and active evidence, including the original submitted text or its latest correction. Use synthetic incidents during free-tier testing. Review provider terms and data handling before enabling AI for real reports. [Gemini API terms](https://ai.google.dev/gemini-api/terms)
- After deploying to a test environment, verify `/health`, the build commit in `/version`, and authenticated access to `/dashboard`. Replay the synthetic workflow above and run `python -m audit_check` against the intended test database.

## Verification and follow-up

- The completed implementation passed 1,271 tests in the full local SQLite run, with five skips. The CI Ruff rules and `pip check` passed. An earlier workflow build passed 77 focused PostgreSQL 17 regressions. Use the PR's PostgreSQL checks to verify the release candidate before deployment.
- Live Gemini tests covered per-document analysis and draft generation with synthetic evidence. Browser testing covered date validation, editable cover-date defaults, draft-save retry, and audit case attribution. A saved PDF was downloaded and checked against its audit hash. The live preview returned 40 case-linked audit operations across four synthetic incidents.
- Follow-up for PDF export. The built-in Times font can replace some Japanese and Cyrillic characters with boxes. The original text is retained in the saved form fields.
- SEC filing and amendments are handled outside the dashboard. The countdown uses the ordinary Item 1.05 rule and the documented EDGAR calendar. [Workflow and SEC references](product-workflow.md)

[Architecture diagram](models/incident-to-disclosure.mmd) · [Evidence and audit guide](evidence-audit.md)
