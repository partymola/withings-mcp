"""What a sync asks Withings for, and when it writes what came back."""

import contextlib
import sqlite3
import time
from datetime import date

import pytest

from tests.fixtures import (
    fake_activity,
    fake_measure_group,
    fake_sleep_summary,
    fake_workout,
)
from withings_mcp import api, db
from withings_mcp.tools import sync_tools


@pytest.fixture
def cache(tmp_path, monkeypatch):
    path = tmp_path / "withings.db"
    db.get_db(path).close()
    monkeypatch.setattr(db, "DB_PATH", path)
    return path


_PAGES = {
    "body": ("measuregrps", [fake_measure_group(grpid=1), fake_measure_group(grpid=2)]),
    "sleep": ("series", [fake_sleep_summary("2026-01-15"), fake_sleep_summary("2026-01-16")]),
    "activity": ("activities", [fake_activity("2026-01-15"), fake_activity("2026-01-16")]),
    "workouts": ("series", [fake_workout(category=1), fake_workout(category=2)]),
}


@pytest.mark.parametrize("dtype", _PAGES)
def test_the_cache_can_be_written_while_a_sync_waits_for_its_next_page(cache, monkeypatch, dtype):
    """A lock held across a request stops every other sync for as long as it takes."""
    key, (first, second) = _PAGES[dtype]

    def post(url, params):
        if not params["offset"]:
            return {key: [first], "more": True, "offset": 1}
        with contextlib.closing(sqlite3.connect(cache, timeout=0)) as other:
            db.log_sync(other, "another", "ok")
        return {key: [second], "more": False}

    monkeypatch.setattr(api, "post", post)
    assert sync_tools.run_sync([dtype])[dtype]["records"] == 2


def _log(path, synced_at, status="ok", data_type="activity"):
    with contextlib.closing(sqlite3.connect(path)) as conn:
        conn.execute(
            "INSERT INTO sync_log (synced_at, data_type, status) VALUES (?, ?, ?)",
            (synced_at, data_type, status),
        )
        conn.commit()


@pytest.fixture
def ranges(monkeypatch):
    """The (start, end) days of each activity request, answered with nothing."""
    asked = []

    def post(url, params):
        asked.append((params["startdateymd"], params["enddateymd"]))
        return {"activities": []}

    monkeypatch.setattr(api, "post", post)
    return asked


def _today_is(monkeypatch, year, month, day):
    class _Today(date):
        @classmethod
        def today(cls):
            return date(year, month, day)

    monkeypatch.setattr(sync_tools, "date", _Today)


@pytest.fixture
def zone(monkeypatch):
    if not hasattr(time, "tzset"):
        pytest.skip("the zone cannot be forced without time.tzset, absent on Windows")

    def force(name):
        monkeypatch.setenv("TZ", name)
        time.tzset()

    yield force
    monkeypatch.undo()
    time.tzset()


class TestTheDailySyncCountsTheMachinesOwnDays:
    """`synced_at` is UTC, so its date is another day from the machine's for part of each day."""

    # 18:00 on Monday 9 March in Los Angeles, already Tuesday in UTC.
    _MONDAY_EVENING = "2026-03-10T01:00:00+00:00"

    def test_west_of_utc_an_evening_sync_does_not_count_for_the_next_day(
        self, cache, monkeypatch, ranges, zone
    ):
        zone("America/Los_Angeles")
        _log(cache, self._MONDAY_EVENING)
        _today_is(monkeypatch, 2026, 3, 9)
        sync_tools.auto_sync_if_stale("activity")
        assert ranges == []
        _today_is(monkeypatch, 2026, 3, 10)
        sync_tools.auto_sync_if_stale("activity")
        assert len(ranges) == 1

    def test_east_of_utc_a_morning_sync_counts_for_that_day(self, cache, monkeypatch, ranges, zone):
        zone("Australia/Sydney")
        _log(cache, "2026-03-08T21:00:00+00:00")  # 08:00 on Monday 9 March
        _today_is(monkeypatch, 2026, 3, 9)
        sync_tools.auto_sync_if_stale("activity")
        assert ranges == []

    def test_a_second_sync_the_same_evening_does_not_ask_for_a_backwards_range(
        self, cache, monkeypatch, ranges, zone
    ):
        zone("America/Los_Angeles")
        _log(cache, self._MONDAY_EVENING)
        _today_is(monkeypatch, 2026, 3, 9)
        sync_tools.run_sync(["activity"])
        ((start, end),) = ranges
        assert start <= end == "2026-03-09"

    def test_a_last_sync_in_the_future_does_not_ask_for_a_backwards_range(
        self, cache, monkeypatch, ranges
    ):
        """As a clock that was ahead and has been put right leaves."""
        _log(cache, "2027-03-09T12:00:00+00:00")
        _today_is(monkeypatch, 2026, 3, 9)
        sync_tools.run_sync(["activity"])
        ((start, end),) = ranges
        assert start <= end == "2026-03-09"
