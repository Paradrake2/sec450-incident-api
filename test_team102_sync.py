"""Tests for the automatic Team 102 pull (team102_sync.py).

Team 102's API is faked with httpx.MockTransport and every test uses its own
throwaway database, so nothing here talks to the real service.
"""

from copy import deepcopy
from datetime import datetime, timedelta, timezone
from urllib.parse import parse_qs

import httpx
import pytest
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from main import IncidentRow
from migration_tools import upgrade_database
from team102_client import Team102Client
from team102_contract import SourceApiError
from team102_sync import LIST_LIMIT, main, sync_once
from test_team102_integration import RANSOMWARE_REPORT
from testing_database import disposable_engine

NOW = datetime(2026, 12, 5, 12, 0, tzinfo=timezone.utc)


@pytest.fixture
def store(tmp_path):
    with disposable_engine(tmp_path) as engine:
        upgrade_database(engine)
        yield engine


def make_report(rid, hours_ago):
    report = deepcopy(RANSOMWARE_REPORT)
    report["report_id"] = rid
    report["body"]["summary"] = f"Synthetic report {rid}"
    report["generated_at"] = (NOW - timedelta(hours=hours_ago)).isoformat()
    return report


class FakeTeam102:
    """Pretend Team 102 API: a list endpoint and a per-report endpoint."""

    def __init__(self, reports, fail_detail=None, fail_list=None):
        self.reports = {r["report_id"]: r for r in reports}
        self.fail_detail = fail_detail or {}  # report id -> status code
        self.fail_list = fail_list
        self.detail_calls = []
        self.list_calls = []

    def __call__(self, request):
        assert request.headers["Authorization"] == "Bearer synthetic-key"
        path = request.url.path
        if path == "/v1/reports":
            self.list_calls.append(request)
            if self.fail_list:
                return httpx.Response(self.fail_list)
            q = parse_qs(request.url.query.decode())
            start = datetime.fromisoformat(q["start"][0].replace("Z", "+00:00"))
            end = datetime.fromisoformat(q["end"][0].replace("Z", "+00:00"))
            limit = int(q["limit"][0])
            hits = [r for r in self.reports.values()
                    if start <= datetime.fromisoformat(r["generated_at"]) < end]
            hits.sort(key=lambda r: r["generated_at"], reverse=True)  # newest first like theirs
            return httpx.Response(200, json={"count": len(hits[:limit]), "reports": hits[:limit]})
        rid = int(path.rsplit("/", 1)[1])
        self.detail_calls.append(rid)
        if rid in self.fail_detail:
            return httpx.Response(self.fail_detail[rid], headers={"Retry-After": "5"})
        if rid not in self.reports:
            return httpx.Response(404)
        return httpx.Response(200, json=self.reports[rid])


def run(store, fake, **kwargs):
    with Team102Client("synthetic-key", transport=httpx.MockTransport(fake)) as client:
        return sync_once(store, client, now=NOW, **kwargs)


def incident_sources(store):
    with Session(store) as session:
        return sorted(session.scalars(select(IncidentRow.source)).all())


def incident_count(store):
    with Session(store) as session:
        return session.scalar(select(func.count()).select_from(IncidentRow))


def test_new_reports_become_one_incident_each(store):
    fake = FakeTeam102([make_report(1, 30), make_report(2, 10), make_report(3, 1)])
    result = run(store, fake)
    assert result.imported == [1, 2, 3]  # oldest first
    assert result.failed == [] and result.stopped_early is None
    assert incident_sources(store) == ["team102:report:1", "team102:report:2", "team102:report:3"]


def test_running_again_does_not_duplicate_or_refetch(store):
    fake = FakeTeam102([make_report(1, 30), make_report(2, 10)])
    run(store, fake)
    fake.detail_calls.clear()
    again = run(store, fake)
    assert again.imported == [] and again.skipped == 2
    assert fake.detail_calls == []  # already imported reports are not fetched again
    assert incident_count(store) == 2


def test_only_the_new_report_is_fetched(store):
    fake = FakeTeam102([make_report(1, 30)])
    run(store, fake)
    fake.reports[2] = make_report(2, 2)
    fake.detail_calls.clear()
    result = run(store, fake)
    assert result.imported == [2] and result.skipped == 1
    assert fake.detail_calls == [2]


def test_bad_report_is_skipped_and_retried_next_run(store):
    broken = make_report(2, 10)
    broken["body"] = {"summary": "no time"}  # can't be converted
    fake = FakeTeam102([make_report(1, 30), broken, make_report(3, 1)])
    result = run(store, fake)
    assert result.imported == [1, 3]
    assert result.failed == [(2, "invalid_report")]
    assert result.stopped_early is None  # one bad report doesn't stop the run
    # Team 102 fixes the report, next run picks it up
    fake.reports[2] = make_report(2, 10)
    assert run(store, fake).imported == [2]
    assert incident_count(store) == 3


@pytest.mark.parametrize("status,kind", [(429, "rate_limit"), (401, "authentication")])
def test_rate_limit_or_auth_error_stops_the_run_cleanly(store, status, kind):
    fake = FakeTeam102([make_report(1, 30), make_report(2, 10), make_report(3, 1)],
                       fail_detail={2: status})
    result = run(store, fake)
    assert result.imported == [1]
    assert result.failed == [(2, kind)]
    assert result.stopped_early == kind
    assert 3 not in fake.detail_calls  # stopped instead of hammering their API
    assert incident_sources(store) == ["team102:report:1"]
    # next run after the limit clears finishes the rest
    fake.fail_detail = {}
    assert run(store, fake).imported == [2, 3]


@pytest.mark.parametrize("status,kind", [(401, "authentication"), (500, "upstream")])
def test_list_failure_writes_nothing(store, status, kind):
    fake = FakeTeam102([make_report(1, 30)], fail_list=status)
    result = run(store, fake)
    assert result.stopped_early == kind
    assert fake.detail_calls == []
    assert incident_count(store) == 0


def test_network_failure_on_list_writes_nothing(store):
    def down(request):
        raise httpx.ConnectError("no route", request=request)
    with Team102Client("synthetic-key", transport=httpx.MockTransport(down)) as client:
        result = sync_once(store, client, now=NOW)
    assert result.stopped_early == "transport"
    assert incident_count(store) == 0


def test_max_imports_spreads_work_over_runs(store):
    fake = FakeTeam102([make_report(i, 40 - i) for i in range(1, 6)])
    first = run(store, fake, max_imports=2)
    assert first.imported == [1, 2]
    second = run(store, fake, max_imports=2)
    assert second.imported == [3, 4]
    assert run(store, fake, max_imports=2).imported == [5]


def test_dry_run_writes_nothing(store):
    fake = FakeTeam102([make_report(1, 30), make_report(2, 10)])
    result = run(store, fake, dry_run=True)
    assert result.listed == 2 and result.imported == []
    assert fake.detail_calls == []
    assert incident_count(store) == 0


def test_reports_outside_the_lookback_are_ignored(store):
    fake = FakeTeam102([make_report(1, 100), make_report(2, 5)])
    result = run(store, fake, lookback_hours=48)
    assert result.imported == [2]


def test_full_window_is_reported_as_possibly_truncated(store):
    fake = FakeTeam102([make_report(i, 1) for i in range(1, LIST_LIMIT + 1)])
    result = run(store, fake, dry_run=True)
    assert result.truncated_windows == 1


def test_list_call_sends_the_window_and_limit():
    seen = []

    def capture(request):
        seen.append(request)
        return httpx.Response(200, json={"reports": [{"report_id": 7}, {"report_id": 5}]})
    with Team102Client("synthetic-key", transport=httpx.MockTransport(capture)) as client:
        ids = client.list_report_ids(NOW - timedelta(hours=6), NOW, limit=50)
    assert ids == [7, 5]
    q = parse_qs(seen[0].url.query.decode())
    assert q == {"start": ["2026-12-05T06:00:00Z"], "end": ["2026-12-05T12:00:00Z"], "limit": ["50"]}
    assert seen[0].url.host == "seclog.redinbo.win"


@pytest.mark.parametrize("body", [
    {}, {"reports": "nope"}, {"reports": [{"report_id": "7"}]},
    {"reports": [{"report_id": 0}]}, {"reports": [{}]}, [],
])
def test_bad_list_responses_are_rejected(body):
    with Team102Client("synthetic-key",
                       transport=httpx.MockTransport(lambda r: httpx.Response(200, json=body))) as client:
        with pytest.raises(SourceApiError) as raised:
            client.list_report_ids(NOW - timedelta(hours=6), NOW)
    assert raised.value.kind == "invalid_response"


def test_list_rejects_bad_arguments():
    with Team102Client("synthetic-key", transport=httpx.MockTransport(lambda r: httpx.Response(200))) as client:
        with pytest.raises(ValueError):
            client.list_report_ids(NOW, NOW - timedelta(hours=1))
        with pytest.raises(ValueError):
            client.list_report_ids(NOW - timedelta(hours=1), NOW, limit=5000)


def test_main_needs_database_and_key(monkeypatch, capsys):
    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.delenv("SEC450_KEY", raising=False)
    monkeypatch.setattr("team102_sync.dotenv_values", lambda path: {})
    assert main([]) == 2
    assert "SEC450_KEY" in capsys.readouterr().out
