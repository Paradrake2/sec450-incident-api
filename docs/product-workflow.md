# Incident review and Form 8-K workflow

Open `/dashboard` on the authenticated product origin. This is the existing team dashboard. The product uses the canonical incident, evidence, account, and audit stores. Team 102 incident imports go into the same product queue when the source sync is configured.

## Architecture

Collected evidence is preserved in the incident record. AI produces evidence-specific findings and an incident-level recommendation before the reviewer decides materiality. New evidence can return a case to review while preserving a previous determination. Only a recorded material determination starts the deadline and unlocks disclosure drafting. The team workflow also shows SEC submission and amendments after review. Those steps take place outside this dashboard. [Incident-to-disclosure diagram](models/incident-to-disclosure.mmd) · [API architecture](models/architecture.mmd) · [Data model](models/data.mmd)

## Walk through a synthetic case

1. Sign in, select an incident in the queue, and inspect its original report and active evidence. Add current investigation or business-impact evidence where needed.
2. Read the analyses tied to the evidence records and the incident-level recommendation. Check **Needs manual verification** for missing, conflicting, or unconfirmed details and use **Open source evidence** to review the underlying reports. With automatic analysis enabled, saving current evidence queues analysis before human review. You can also run or retry analysis in the dashboard. A below-threshold recommendation still needs human review. Rule-based screening remains available without a provider.
3. Sign in with reviewer authority and record the determination against the current evidence revision. Enter the actual determination time if it was earlier. The standard deadline starts from the first material determination. A non-material determination leaves the filing clock idle.
4. A material determination commits with its deadline before generation starts. Review the Form 8-K draft or retry if the provider fails. A template is available for manual drafting. New Item 1.05 drafts suggest the first materiality determination date in Eastern time for the cover. Verify the date against the events reported in the filing.
5. In the Form 8-K editor, complete the registrant, securities, and signing fields. Review or amend the Item 1.05 narrative. Save the changes as a new version with a reason and record review. Download the PDF for the selected version. The audit trail retains the reviewer and version references. New evidence preserves the original deadline and requires renewed review before preparing another current draft.

## Standard deadline and form structure

Domestic registrants generally have four business days after determining materiality to file under Item 1.05. The SEC requires the determination to be made without unreasonable delay following discovery. The dashboard counts weekends and EDGAR holidays as non-business days and shows the ordinary 5:30 p.m. Eastern cutoff on day four. The rule provides specific delayed-disclosure exceptions. Confirm applicable exceptions and extraordinary calendar changes separately. [SEC compliance guide](https://www.sec.gov/resources-small-businesses/small-business-compliance-guides/cybersecurity-risk-management-strategy-governance-incident-disclosure) · [EDGAR calendar](https://www.sec.gov/submit-filings/filer-support-resources/edgar-calendar) · [Electronic filing date rule](https://www.ecfr.gov/current/title-17/chapter-II/part-232/section-232.13)

The paper-style editor and PDF export follow the SEC report cover, Item 1.05 caption, and signature structure. The SEC publishes the 40-page form as a preparation guide. The export includes the applicable report fields and narrative, with the instructional pages omitted. Gemini receives the active evidence and structured Item 1.05 requirements. Active evidence includes the original submitted report or its latest correction. Team 102 imports contribute the converted report text. The application places the validated content into the report layout and leaves registrant and signing details available for the reviewer. Evidence excerpts and review questions stay in the dashboard. Earlier text drafts remain available in their saved form. [Official Form 8-K](https://www.sec.gov/files/form8-k.pdf)

## Configure Gemini

The Gemini request supplies a JSON response schema. The analysis prompt includes a complete fictional example and instructions for reporting uncertainty. The application validates the returned values against the active evidence, including document coverage, cited excerpts, and the screening score. If a completed Gemini analysis response fails validation, the service requests one corrected response. The dashboard offers manual retry and rule-based screening if analysis still fails. [Gemini structured output guidance](https://aistudio.google.com/docs/structured-output#best-practices)

Set `PRODUCT_AI_ENABLED=true`, `PRODUCT_AI_PROVIDER=gemini`, `PRODUCT_AI_MODEL=gemini-3.1-flash-lite`, and `GEMINI_API_KEY` in the server environment or an ignored local `.env` loaded by the server. Keep the key out of source and browser code. An existing OpenAI setup can choose `PRODUCT_AI_PROVIDER=openai`, an appropriate Responses model, and `OPENAI_API_KEY`.

For automatic analysis on new evidence, also set `PRODUCT_AI_AUTO_ANALYSIS=true` on the service handling intake. Manual analysis is available with the provider enabled. Analysis and automatic drafting send the selected incident title and evidence snapshot to the configured provider. The server validates the schema and checks short cited excerpts against that snapshot before accepting the response. The provider checks up to 20 active evidence records and 80 KB per incident snapshot. Rule-based screening remains available for larger cases. Verify the provider's data handling before enabling it on real reports. Google's unpaid service terms exclude sensitive, confidential, and personal information. Use free-tier Gemini with synthetic cases. [Gemini model](https://aistudio.google.com/docs/models/gemini-3.1-flash-lite) · [Gemini terms](https://ai.google.dev/gemini-api/terms)

Use a dedicated UTF-8 PostgreSQL product database for persistent records. Initialize or upgrade it with `python -m migration_tools upgrade`, then follow the existing [account provisioning instructions](authentication.md). The [release checklist](release-candidate-checklist.md) describes operational and cutover steps.

For a loopback product run after setting `DATABASE_URL` and provisioning a local account, start the existing delivery factory.

```powershell
python -m uvicorn delivery_app:create_local_app --factory --env-file .env --host 127.0.0.1 --port 8002
```

Open [the dashboard](http://127.0.0.1:8002/dashboard).
