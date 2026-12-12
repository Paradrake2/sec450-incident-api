"""Verify the four-business-day EDGAR clock with real calendar boundaries."""

from datetime import datetime, timedelta, timezone

import pytest

from incident_deadline import deadline_view, item_105_due_at


@pytest.mark.parametrize(("determination", "expected"), [
    ("2026-07-02T17:00:00+00:00", "2026-07-09T17:30:00-04:00"),
    ("2026-11-23T17:00:00+00:00", "2026-11-30T17:30:00-05:00"),
    ("2026-11-26T17:00:00+00:00", "2026-12-02T17:30:00-05:00"),
    ("2025-12-23T18:00:00+00:00", "2026-01-02T17:30:00-05:00"),
    ("2026-03-05T18:00:00+00:00", "2026-03-11T17:30:00-04:00"),
    # An early UTC Saturday still falls on Friday in Eastern time.
    ("2026-12-12T01:00:00+00:00", "2026-12-17T17:30:00-05:00"),
])
def test_item_105_business_days(determination, expected):
    assert item_105_due_at(datetime.fromisoformat(determination)).isoformat() == expected


def test_active_countdown_becomes_overdue_after_cutoff():
    determination = datetime(2026, 11, 23, 17, tzinfo=timezone.utc)
    due = item_105_due_at(determination)
    initial = deadline_view(determination, due, as_of=determination)
    assert initial["status"] == "UPCOMING" and initial["businessDaysRemaining"] == 4
    holiday = deadline_view(determination, due, as_of=datetime(2026, 11, 26, 17, tzinfo=timezone.utc))
    assert holiday["status"] == "UPCOMING" and holiday["businessDaysRemaining"] == 2
    assert deadline_view(determination, due, as_of=due)["status"] == "DUE_TODAY"
    assert deadline_view(determination, due, as_of=due + timedelta(microseconds=1))["status"] == "OVERDUE"
