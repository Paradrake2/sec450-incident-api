"""One-time cleanup of duplicate Team 102 incidents (Phase 6).

Before we switched to pulling, Team 102's forwarder posted incidents with
sources like "sec450 R1 report 1", and some reports got posted more than
once. This script groups those by report id and, for each report:

  * keeps one incident (one that already has workflow history if there is
    one, otherwise the oldest),
  * relabels the kept one to "team102:report:<id>" so the new automatic pull
    sees it as already imported and doesn't make yet another copy,
  * deletes the extra copies, but ONLY ones that are untouched: state
    RECEIVED, no assessment/review/links, no rows in any table that points
    at the incident (reviews, relations, drafts, evidence...), and no audit
    events. Anything with history is left alone and listed for a person to
    decide.

Evidence/audit (Phase 6 evidence-audit change): every incident gets a
revision 1 evidence row (the original log, added by the startup backfill),
so that one row alone doesn't count as history and is deleted along with
the copy. Any other evidence row does count. audit_events has no foreign key
to incidents, so it's checked by name, and any audit event at all keeps the
incident out of automatic deletion.

It is a dry run unless --apply is given:

    python -m team102_dedupe            # print the plan, change nothing
    python -m team102_dedupe --apply    # do it, all in one transaction
"""

import argparse
from collections import defaultdict
import json
import os
from pathlib import Path
import re
import sys

from dotenv import dotenv_values
from sqlalchemy import MetaData, create_engine, delete, func, select, update
from sqlalchemy.orm import Session

from incident_store import IncidentRow

FORWARDER_SOURCE = re.compile(r"sec450 R\d+ report (\d+)\Z")
IMPORTER_SOURCE = re.compile(r"team102:report:(\d+)\Z")


def report_id_for(source):
    """Team 102 report id from either source format, else None."""
    if not source:
        return None
    m = IMPORTER_SOURCE.match(source) or FORWARDER_SOURCE.match(source)
    return int(m.group(1)) if m else None


# revision 1 that every incident gets automatically (not real history)
BASELINE_EVIDENCE_KINDS = ("submitted_log", "source_report")


def dependent_tables(engine):
    """(table, column) for everything that can point at an incident.

    That's every column with a foreign key to incidents.id, plus
    audit_events.incident_id / entity_id, which have no foreign key.
    """
    meta = MetaData()
    meta.reflect(bind=engine)
    found = []
    for table in meta.tables.values():
        for fk in table.foreign_keys:
            if fk.column.table.name == "incidents" and fk.column.name == "id":
                found.append((table, fk.parent))
    audit = meta.tables.get("audit_events")
    if audit is not None:
        for name in ("incident_id", "entity_id"):
            if name in audit.c:
                found.append((audit, audit.c[name]))
    return found


def is_baseline_evidence(table):
    """SQL condition for the automatic revision 1 evidence row."""
    return ((table.c.revision == 1) & table.c.supersedes_id.is_(None)
            & table.c.kind.in_(BASELINE_EVIDENCE_KINDS))


def history_of(session, incident, deps):
    """What's attached to an incident. Empty dict means it's untouched."""
    history = {}
    if incident.state != "RECEIVED":
        history["state"] = incident.state
    if incident.assessment:
        history["assessment"] = True
    if incident.review:
        history["review"] = True
    if incident.related and incident.related.strip() not in ("", "[]"):
        history["legacyRelated"] = True
    for table, column in deps:
        query = select(func.count()).select_from(table).where(column == incident.id)
        if table.name == "incident_evidence":
            query = query.where(~is_baseline_evidence(table))
        n = session.scalar(query)
        if n:
            history[table.name] = history.get(table.name, 0) + n
    return history


def plan_cleanup(engine):
    deps = dependent_tables(engine)
    groups = defaultdict(list)
    with Session(engine) as session:
        for row in session.scalars(select(IncidentRow).order_by(IncidentRow.created_at)):
            rid = report_id_for(row.source)
            if rid is not None:
                groups[rid].append((row, history_of(session, row, deps)))

    plan = {"delete": [], "relabel": [], "needsManualReview": []}
    for rid, rows in sorted(groups.items()):
        importer_copy = [r for r, h in rows if IMPORTER_SOURCE.match(r.source)]
        if importer_copy:
            keeper = importer_copy[0]  # unique index means there's at most one
        else:
            with_history = [r for r, h in rows if h]
            keeper = with_history[0] if with_history else rows[0][0]  # rows are oldest first
        if keeper.source != f"team102:report:{rid}":
            plan["relabel"].append({"incidentId": keeper.id, "reportId": rid,
                                    "from": keeper.source, "to": f"team102:report:{rid}"})
        for row, history in rows:
            if row.id == keeper.id:
                continue
            entry = {"incidentId": row.id, "reportId": rid, "source": row.source,
                     "createdAt": row.created_at.isoformat(), "keptIncidentId": keeper.id}
            if history:
                entry["history"] = history
                plan["needsManualReview"].append(entry)
            else:
                plan["delete"].append(entry)
    return plan


def apply_cleanup(engine, plan):
    """Run a plan in one transaction, re-checking each delete is still untouched."""
    deps = dependent_tables(engine)
    with Session(engine) as session, session.begin():
        for item in plan["delete"]:
            row = session.get(IncidentRow, item["incidentId"])
            if row is None:
                continue
            if history_of(session, row, deps):
                raise RuntimeError(f"incident {row.id} got history since the dry run, stopping")
            # only the automatic revision 1 evidence row can be left at this point
            for table, column in deps:
                if table.name == "incident_evidence":
                    session.execute(delete(table).where(column == row.id))
            session.execute(delete(IncidentRow).where(IncidentRow.id == row.id))
        # delete first so a relabel can't hit the one-per-report unique index
        for item in plan["relabel"]:
            session.execute(update(IncidentRow).where(IncidentRow.id == item["incidentId"])
                            .values(source=item["to"]))


def main(argv=None):
    parser = argparse.ArgumentParser(description="Clean up duplicate Team 102 incidents (dry run by default)")
    parser.add_argument("--apply", action="store_true", help="actually make the changes")
    args = parser.parse_args(argv)
    file_values = dotenv_values(Path(__file__).resolve().with_name(".env"))
    db_url = os.environ.get("DATABASE_URL") or file_values.get("DATABASE_URL")
    if not db_url:
        print(json.dumps({"status": "error", "error": "DATABASE_URL must be set"}))
        return 2
    if db_url.startswith("postgres://"):
        db_url = "postgresql://" + db_url[len("postgres://"):]
    engine = create_engine(db_url, pool_pre_ping=True)
    try:
        plan = plan_cleanup(engine)
        if args.apply:
            apply_cleanup(engine, plan)
    finally:
        engine.dispose()
    print(json.dumps({"status": "applied" if args.apply else "dry_run",
                      "counts": {k: len(v) for k, v in plan.items()}, **plan}, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
