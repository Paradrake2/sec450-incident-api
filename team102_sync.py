"""Automatic pull of new Team 102 reports (Phase 6).

Run once and exit, so it can be scheduled (Render cron job or a GitHub
Actions schedule):

    python -m team102_sync

Each run lists Team 102's reports for a recent time window, skips the ones
we already have an incident for, and imports the rest one at a time with the
existing import_incident(). That function is already safe to retry (one
incident per team102:report:<id>), so overlapping windows or a rerun after a
crash can't create duplicates.

A report that fails to import is just left out; since it still has no
incident it gets tried again on the next run.
"""

import argparse
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
import json
import logging
import os
from pathlib import Path
import sys

from dotenv import dotenv_values
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session

from incident_analysis import automatic_analysis_enabled, configured_provider
from incident_store import IncidentRow
from team102_client import Team102Client
from team102_contract import SourceApiError
from team102_import import import_incident

log = logging.getLogger("team102_sync")

# Team 102 allows 60 requests a minute per key, so keep each run well under it.
DEFAULT_MAX_IMPORTS = 40
DEFAULT_LOOKBACK_HOURS = 48
WINDOW_HOURS = 6  # list in 6 hour chunks so one list call never gets too big
LIST_LIMIT = 100

# these mean "stop this run", trying more reports would just fail the same way
STOP_KINDS = {"authentication", "rate_limit", "configuration", "timeout", "transport"}


@dataclass
class SyncResult:
    listed: int = 0
    skipped: int = 0  # already had an incident
    imported: list = field(default_factory=list)  # report ids that made a new incident
    failed: list = field(default_factory=list)  # (report id, error kind)
    stopped_early: str | None = None
    truncated_windows: int = 0

    def summary(self):
        return {
            "listed": self.listed,
            "skipped": self.skipped,
            "imported": len(self.imported),
            "failed": [{"reportId": rid, "error": kind} for rid, kind in self.failed],
            "stoppedEarly": self.stopped_early,
            "truncatedWindows": self.truncated_windows,
        }


def list_recent_ids(client, now, lookback_hours=DEFAULT_LOOKBACK_HOURS):
    """All report ids from the last lookback_hours, oldest window first, no repeats."""
    ids = []
    seen = set()
    truncated = 0
    start = now - timedelta(hours=lookback_hours)
    while start < now:
        end = min(start + timedelta(hours=WINDOW_HOURS), now)
        window_ids = client.list_report_ids(start, end, limit=LIST_LIMIT)
        if len(window_ids) >= LIST_LIMIT:
            # the list is capped and newest-first, so older ones in this window could be missing
            truncated += 1
            log.warning("report list for %s - %s hit the limit, some reports may be skipped", start, end)
        for rid in reversed(window_ids):  # oldest first
            if rid not in seen:
                seen.add(rid)
                ids.append(rid)
        start = end
    return ids, truncated


def already_imported(engine, report_ids):
    """Report ids that already have a team102:report:<id> incident."""
    if not report_ids:
        return set()
    sources = [f"team102:report:{rid}" for rid in report_ids]
    with Session(engine) as session:
        found = session.scalars(select(IncidentRow.source).where(IncidentRow.source.in_(sources))).all()
    return {int(s.rsplit(":", 1)[1]) for s in found}


def sync_once(engine, client, *, now=None, lookback_hours=DEFAULT_LOOKBACK_HOURS,
              max_imports=DEFAULT_MAX_IMPORTS, dry_run=False, analysis_provider=None):
    """One pull. Never raises for a single bad report, only for setup problems."""
    now = now or datetime.now(timezone.utc)
    result = SyncResult()
    try:
        ids, result.truncated_windows = list_recent_ids(client, now, lookback_hours)
    except SourceApiError as err:
        result.stopped_early = err.kind
        log.error("could not list Team 102 reports: %s", err.kind)
        return result
    result.listed = len(ids)
    have = already_imported(engine, ids)
    todo = [rid for rid in ids if rid not in have]
    result.skipped = len(ids) - len(todo)
    if dry_run:
        result.imported = []
        log.info("dry run: would import %s", todo[:max_imports])
        return result

    for rid in todo[:max_imports]:
        try:
            receipt = import_incident(engine, rid, client=client, analysis_provider=analysis_provider)
        except SourceApiError as err:
            result.failed.append((rid, err.kind))
            log.warning("report %s failed: %s", rid, err.kind)
            if err.kind in STOP_KINDS:
                result.stopped_early = err.kind
                break
            continue
        if receipt.created:
            result.imported.append(rid)
        else:
            # someone else imported it between our check and now, that's fine
            result.skipped += 1
    if len(todo) > max_imports and result.stopped_early is None:
        log.info("%s reports left for the next run", len(todo) - max_imports)
    return result


def _setting(name, file_values):
    return os.environ[name] if name in os.environ else file_values.get(name)


def main(argv=None):
    parser = argparse.ArgumentParser(description="Pull new Team 102 reports into incidents (runs once)")
    parser.add_argument("--lookback-hours", type=int, default=DEFAULT_LOOKBACK_HOURS)
    parser.add_argument("--max-imports", type=int, default=DEFAULT_MAX_IMPORTS)
    parser.add_argument("--dry-run", action="store_true", help="only list what would be imported")
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    if args.lookback_hours < 1 or args.max_imports < 1:
        parser.error("--lookback-hours and --max-imports must be at least 1")

    file_values = dotenv_values(Path(__file__).resolve().with_name(".env"))
    db_url = _setting("DATABASE_URL", file_values)
    api_key = _setting("SEC450_KEY", file_values)
    if not db_url or not api_key:
        print(json.dumps({"status": "error", "error": "DATABASE_URL and SEC450_KEY must be set"}))
        return 2
    ai_settings = {name: value for name, value in file_values.items() if value is not None} | dict(os.environ)
    try:
        provider = configured_provider(ai_settings) if not args.dry_run and automatic_analysis_enabled(ai_settings) else None
    except ValueError:
        print(json.dumps({"status": "error", "error": "Automatic incident analysis configuration is invalid"}))
        return 2
    if db_url.startswith("postgres://"):
        db_url = "postgresql://" + db_url[len("postgres://"):]
    engine = create_engine(db_url, pool_pre_ping=True)
    try:
        with Team102Client(api_key) as client:
            result = sync_once(engine, client, lookback_hours=args.lookback_hours,
                               max_imports=args.max_imports, dry_run=args.dry_run, analysis_provider=provider)
    finally:
        engine.dispose()
    out = result.summary()
    out["status"] = "dry_run" if args.dry_run else ("stopped" if result.stopped_early else "ok")
    print(json.dumps(out))
    # nonzero only when the whole run had a problem, so the scheduler shows it as failed
    return 1 if result.stopped_early else 0


if __name__ == "__main__":
    sys.exit(main())
