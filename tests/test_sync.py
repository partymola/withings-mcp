"""What a sync asks Withings for, and when it writes what came back."""

import asyncio
import contextlib
import sqlite3
import time
from datetime import date, datetime, timedelta, timezone

import pytest

from tests.fixtures import (
    fake_activity,
    fake_measure_group,
    fake_sleep_summary,
    fake_workout,
    local_noon,
)
from withings_mcp import api, db, helpers
from withings_mcp.errors import InvalidDateError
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
    """The (start, end) days of each request, answered with nothing."""
    asked = []

    def post(url, params):
        if params["action"] == "getmeas":
            # Epochs at midnight UTC, the end being the midnight after the last day.
            first, after = (
                datetime.fromtimestamp(params[k], tz=timezone.utc) for k in ("startdate", "enddate")
            )
            assert first.time() == after.time() == datetime.min.time()
            days = (first.date(), after.date() - timedelta(days=1))
            asked.append(tuple(day.isoformat() for day in days))
        else:
            asked.append((params["startdateymd"], params["enddateymd"]))
        return {}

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


class TestAnIncrementalSyncReachesBackPastTheLast:
    """Withings lists data by the day it was measured, however late the device uploads it."""

    @pytest.mark.parametrize("dtype", _PAGES)
    def test_it_starts_fourteen_days_before_the_last_good_sync(
        self, cache, monkeypatch, ranges, dtype
    ):
        _log(cache, local_noon("2026-03-09"), data_type=dtype)
        _log(cache, local_noon("2026-03-11"), "error", data_type=dtype)
        _today_is(monkeypatch, 2026, 3, 12)
        assert sync_tools.run_sync([dtype])[dtype]["status"] == "ok"
        assert ranges == [("2026-02-23", "2026-03-12")]

    def test_a_day_uploaded_late_is_added_and_a_partial_one_completed(self, cache, monkeypatch):
        days = {"2026-03-08": 1000}

        def post(url, params):
            asked = range_of(params)
            return {
                "activities": [fake_activity(d, steps=n) for d, n in days.items() if d in asked]
            }

        def range_of(params):
            first, last = (date.fromisoformat(params[k]) for k in ("startdateymd", "enddateymd"))
            return {
                date.fromordinal(n).isoformat()
                for n in range(first.toordinal(), last.toordinal() + 1)
            }

        monkeypatch.setattr(api, "post", post)
        _today_is(monkeypatch, 2026, 3, 9)
        sync_tools.run_sync(["activity"])
        with contextlib.closing(sqlite3.connect(cache)) as conn:
            conn.execute("UPDATE sync_log SET synced_at = ?", (local_noon("2026-03-11"),))
            conn.commit()
        days.update({"2026-03-08": 9000, "2026-03-09": 5000})
        _today_is(monkeypatch, 2026, 3, 12)
        sync_tools.run_sync(["activity"])
        with contextlib.closing(sqlite3.connect(cache)) as conn:
            rows = conn.execute("SELECT date, steps FROM activities ORDER BY date").fetchall()
        assert rows == [("2026-03-08", 9000), ("2026-03-09", 5000)]


class TestAValueWithingsNoLongerSends:
    """A plan that lapses can withdraw a value from days the cache already holds."""

    def _answer(self, dtype, value):
        """One record of each type, its sample measurement given, zero or left out."""
        if dtype == "body":
            return {"measuregrps": [fake_measure_group(fat_pct=value)]}
        if dtype == "sleep":
            return {"series": [fake_sleep_summary(sleep_score=value)]}
        return {"activities": [fake_activity(active_calories=value)]}

    _COLUMN = {
        "body": "fat_pct, weight_kg FROM body_measurements",
        "sleep": "sleep_score, total_sleep_sec FROM sleep_summaries",
        "activity": "active_calories, steps FROM activities",
    }

    def _sync(self, cache, monkeypatch, dtype, answer):
        monkeypatch.setattr(api, "post", lambda url, params: answer)
        assert sync_tools.run_sync([dtype])[dtype]["status"] == "ok"
        with contextlib.closing(sqlite3.connect(cache)) as conn:
            (row,) = conn.execute(f"SELECT {self._COLUMN[dtype]}").fetchall()
        return row

    @pytest.mark.parametrize("dtype", _COLUMN)
    def test_it_stays_while_a_zero_or_a_new_value_replaces_it(self, cache, monkeypatch, dtype):
        kept, other = self._sync(cache, monkeypatch, dtype, self._answer(dtype, 20))
        assert (kept, bool(other)) == (20, True)
        for value, then in ((None, 20), (30, 30), (0, 0), (None, 0)):
            row = self._sync(cache, monkeypatch, dtype, self._answer(dtype, value))
            assert row == (then, other)

    def test_a_different_sleep_on_the_same_date_does_not_inherit_it(self, cache, monkeypatch):
        """The date and source are the key, so a nap takes the night's row."""
        night = fake_sleep_summary(startdate=1736899200, sleep_score=80)
        nap = fake_sleep_summary(startdate=1736949600, total_sleep=1800, sleep_score=None)
        self._sync(cache, monkeypatch, "sleep", {"series": [night]})
        assert self._sync(cache, monkeypatch, "sleep", {"series": [night, nap]}) == (None, 1800)

    def test_the_last_sleep_of_a_date_keeps_its_value_when_both_are_read_again(
        self, cache, monkeypatch
    ):
        """Saved over the nap first, the night would leave it nothing to keep."""
        night = fake_sleep_summary(startdate=1736899200, sleep_score=80)
        nap = {"startdate": 1736949600, "total_sleep": 1800}
        for score in (70, None):
            answer = {"series": [night, fake_sleep_summary(**nap, sleep_score=score)]}
            assert self._sync(cache, monkeypatch, "sleep", answer) == (70, 1800)

    def test_one_night_from_two_devices_is_kept_from_both(self, cache, monkeypatch):
        series = [{**fake_sleep_summary(), "model": model} for model in (16, 32)]
        monkeypatch.setattr(api, "post", lambda url, params: {"series": series})
        sync_tools.run_sync(["sleep"])
        with contextlib.closing(sqlite3.connect(cache)) as conn:
            rows = conn.execute("SELECT device_model FROM sleep_summaries ORDER BY 1").fetchall()
        assert rows == [("16",), ("32",)]


class TestAWorkoutReadAgain:
    """The cache stores no workout id, and changing a workout's type changes half of its key."""

    def _sync(self, monkeypatch, *workouts):
        monkeypatch.setattr(api, "post", lambda url, params: {"series": list(workouts)})
        assert sync_tools.run_sync(["workouts"])["workouts"]["status"] == "ok"

    def _cached(self, cache):
        with contextlib.closing(sqlite3.connect(cache)) as conn:
            query = "SELECT startdate, category FROM workouts ORDER BY startdate, category"
            return conn.execute(query).fetchall()

    def test_one_whose_type_was_changed_replaces_the_old_copy(self, cache, monkeypatch):
        before = fake_workout(startdate=1736935200 - 86400, category=3)
        after = fake_workout(startdate=1736935200 + 86400, category=4)
        self._sync(monkeypatch, before, fake_workout(category=1), after)
        self._sync(monkeypatch, fake_workout(category=2))
        assert self._cached(cache) == [
            ("2025-01-14T10:00:00+00:00", 3),
            ("2025-01-15T10:00:00+00:00", 2),
            ("2025-01-16T10:00:00+00:00", 4),
        ]

    def test_two_that_start_together_are_both_kept(self, cache, monkeypatch):
        together = (fake_workout(category=1), fake_workout(category=2))
        for _ in range(2):
            self._sync(monkeypatch, *together)
            assert [category for _, category in self._cached(cache)] == [1, 2]

    def test_a_save_that_fails_leaves_the_old_copy(self, cache, monkeypatch):
        self._sync(monkeypatch, fake_workout(category=1))

        def fail(conn, row):
            raise sqlite3.OperationalError("a fictional failure")

        monkeypatch.setattr(db, "save_workout", fail)
        with pytest.raises(sqlite3.OperationalError):
            self._sync(monkeypatch, fake_workout(category=2))
        assert [category for _, category in self._cached(cache)] == [1]


class TestHowFarBackDaysReaches:
    @pytest.mark.parametrize(
        ("days", "start"),
        [(None, "2026-02-23"), (5, "2026-02-23"), (365, "2025-03-12")],
        ids=["not-given", "inside-the-overlap", "further-back"],
    )
    def test_after_a_sync_it_only_ever_reaches_further(
        self, cache, monkeypatch, ranges, days, start
    ):
        _log(cache, local_noon("2026-03-09"))
        _today_is(monkeypatch, 2026, 3, 12)
        sync_tools.run_sync(["activity"], days)
        assert ranges == [(start, "2026-03-12")]

    @pytest.mark.parametrize(
        ("days", "start"),
        [(None, "2026-02-10"), (1, "2026-03-11"), (365, "2025-03-12")],
        ids=["not-given", "shortest", "longer"],
    )
    def test_on_a_first_sync_it_is_the_whole_range(self, cache, monkeypatch, ranges, days, start):
        _today_is(monkeypatch, 2026, 3, 12)
        sync_tools.run_sync(["activity"], days)
        assert ranges == [(start, "2026-03-12")]

    def test_the_tool_passes_it_on_and_defaults_to_none(self, cache, monkeypatch, ranges):
        """A default that named a count would make every later sync reach that far."""
        monkeypatch.setattr(helpers, "WITHINGS_CLIENT_PATH", cache)
        monkeypatch.setattr(helpers, "WITHINGS_TOKENS_PATH", cache)
        _log(cache, local_noon("2026-03-09"))
        _today_is(monkeypatch, 2026, 3, 12)
        asyncio.run(sync_tools.withings_sync("activity", days=365))
        with contextlib.closing(sqlite3.connect(cache)) as conn:
            conn.execute("DELETE FROM sync_log WHERE id > 1")
            conn.commit()
        asyncio.run(sync_tools.withings_sync("activity"))
        assert [start for start, _ in ranges] == ["2025-03-12", "2026-02-23"]

    @pytest.mark.parametrize("days", [0, -5, 10**6, 10**12])
    def test_a_count_that_names_no_past_day_is_refused_and_leaves_nothing(
        self, cache, ranges, days
    ):
        """Logged as a sync, it would be the first one, and the next would start from it."""
        with pytest.raises(InvalidDateError, match=f"days={days} "):
            sync_tools.run_sync(["activity"], days)
        assert ranges == []
        with contextlib.closing(sqlite3.connect(cache)) as conn:
            assert conn.execute("SELECT * FROM sync_log").fetchall() == []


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
