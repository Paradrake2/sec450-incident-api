"""Baseline SEC Form 8-K Item 1.05 clock for the protected workspace."""

from calendar import MONDAY, SATURDAY, SUNDAY, THURSDAY
from datetime import date, datetime, time, timedelta, timezone
from functools import lru_cache
from zoneinfo import ZoneInfo


EASTERN = ZoneInfo("America/New_York")
DAY = timedelta(days=1)
BUSINESS_DAYS = 4
# Same-day EDGAR filing date for an accepted Form 8-K transmission.
# https://www.ecfr.gov/current/title-17/chapter-II/part-232/section-232.13
FILING_CUTOFF = time(17, 30)

# Published extra closures since Item 1.05 went into effect. Future one-off
# closures, early cutoffs, and statutory delays require separate review.
EXTRA_EDGAR_CLOSURES = frozenset({
    # https://www.sec.gov/newsroom/whats-new/edgar-closed-24-25-december-2024
    date(2024, 12, 24),
    # https://www.sec.gov/newsroom/whats-new/edgar-closed-january-9-2025
    date(2025, 1, 9),
    # https://www.sec.gov/newsroom/whats-new/edgar-will-be-closed-december-24-2025-through-december-26-2025
    date(2025, 12, 24),
    date(2025, 12, 26),
})


def _observed(day: date) -> date:
    if day.weekday() == SATURDAY:
        return day - DAY
    if day.weekday() == SUNDAY:
        return day + DAY
    return day


def _nth_weekday(year: int, month: int, weekday: int, n: int) -> date:
    first = date(year, month, 1)
    return first + timedelta(days=(weekday - first.weekday()) % 7 + 7 * (n - 1))


@lru_cache(maxsize=8)
def _edgar_holidays(year: int) -> frozenset[date]:
    """Recurring EDGAR holidays plus declared closures in the calendar year."""
    # https://www.sec.gov/submit-filings/filer-support-resources/edgar-calendar
    end_of_may = date(year, 5, 31)
    days = {
        _observed(date(year, 1, 1)),  # New Year's Day
        _nth_weekday(year, 1, MONDAY, 3),  # Martin Luther King Jr. Day
        _nth_weekday(year, 2, MONDAY, 3),  # Washington's Birthday
        end_of_may - timedelta(days=end_of_may.weekday()),  # Memorial Day
        _observed(date(year, 7, 4)),  # Independence Day
        _nth_weekday(year, 9, MONDAY, 1),  # Labor Day
        _nth_weekday(year, 10, MONDAY, 2),  # Columbus Day
        _observed(date(year, 11, 11)),  # Veterans Day
        _nth_weekday(year, 11, THURSDAY, 4),  # Thanksgiving Day
        _observed(date(year, 12, 25)),  # Christmas Day
    }
    if year >= 2021:
        days.add(_observed(date(year, 6, 19)))  # Juneteenth
    # Saturday January 1 is observed the preceding Friday, in this year.
    if year < date.max.year:
        days.add(_observed(date(year + 1, 1, 1)))
    return frozenset(day for day in days | EXTRA_EDGAR_CLOSURES if day.year == year)


def _business_day(day: date) -> bool:
    return day.weekday() < SATURDAY and day not in _edgar_holidays(day.year)


def _as_utc(value: datetime) -> datetime:
    # SQLite's timezone-aware columns round-trip as naive UTC datetimes.
    if value.utcoffset() is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def item_105_due_at(determined_at: datetime) -> datetime:
    """Return the ordinary fourth business-day cutoff in Eastern time."""
    # General Instruction B.1 counts from the day after determination. When
    # that determination is on a closure, the next business day is day one.
    # https://www.sec.gov/files/form8-k.pdf#page=3
    day = _as_utc(determined_at).astimezone(EASTERN).date()
    days_left = BUSINESS_DAYS
    while days_left:
        day += DAY
        if _business_day(day):
            days_left -= 1
    return datetime.combine(day, FILING_CUTOFF, tzinfo=EASTERN)


def deadline_view(determined_at: datetime, due_at: datetime, *, as_of: datetime) -> dict:
    """Describe a stored cutoff and count remaining business days after today."""
    determined, due, observed = map(_as_utc, (determined_at, due_at, as_of))
    due_date = due.astimezone(EASTERN).date()
    today = observed.astimezone(EASTERN).date()
    remaining = 0
    if observed > due:
        status = "OVERDUE"
    elif today == due_date:
        status = "DUE_TODAY"
    else:
        status = "UPCOMING"
        day = max(today, determined.astimezone(EASTERN).date())
        while day < due_date:
            day += DAY
            if _business_day(day):
                remaining += 1
    return {
        "determinedAt": determined.isoformat(),
        "dueAt": due.isoformat(),
        "dueDate": due_date.isoformat(),
        "timeZone": EASTERN.key,
        "status": status,
        "businessDaysRemaining": remaining,
    }
