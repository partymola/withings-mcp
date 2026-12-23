"""A backfill mark in the sync log makes the next sync reach back to it.

A merge writes one for each type it added rows to, at the older of the two
caches' last successful syncs, so the span between the old cache's last sync
and the new cache's first is fetched. A sync starts 14 days before the mark, as
it does before a last successful sync.
"""

import sqlite3
from datetime import date, timedelta
from unittest.mock import patch

import pytest

from tests.fixtures import local_noon
from withings_mcp import db
from withings_mcp.tools import sync_tools

_MARK = local_noon("2026-09-01")
_LAST_OK = local_noon("2026-12-04")


def _log(conn, synced_at, status, data_type="activity"):
    conn.execute(
        "INSERT INTO sync_log (synced_at, data_type, status, records_added, notes) "
        "VALUES (?, ?, ?, 0, '')",
        (synced_at, data_type, status),
    )
    conn.commit()


def _statuses(path, data_type="activity"):
    conn = sqlite3.connect(path)
    try:
        return [
            (row[0], row[1])
            for row in conn.execute(
                "SELECT status, synced_at FROM sync_log WHERE data_type = ? ORDER BY id",
                (data_type,),
            )
        ]
    finally:
        conn.close()


@pytest.fixture
def cache(tmp_path, monkeypatch):
    """A cache file `run_sync` opens, holding an ok sync and a backfill mark."""
    path = tmp_path / "withings.db"
    conn = db.get_db(path)
    _log(conn, _LAST_OK, "ok")
    _log(conn, _MARK, "backfill")
    conn.close()
    monkeypatch.setattr(db, "DB_PATH", path)
    return path


def _sync(starts, effect=None):
    def fake(conn, start_ymd, end_ymd):
        starts.append(start_ymd)
        if effect:
            effect()
        return 0

    return patch.object(sync_tools, "_sync_activity", fake)


def test_a_sync_starts_from_the_backfill_mark_and_clears_it(cache):
    starts = []
    with _sync(starts):
        results = sync_tools.run_sync(["activity"])
    assert starts == ["2026-08-18"]
    assert results["activity"]["range"].startswith("2026-08-18 to ")
    assert [status for status, _ in _statuses(cache)] == ["ok", "ok"]


def test_a_mark_later_than_the_last_sync_does_not_move_the_start(cache):
    conn = sqlite3.connect(cache)
    conn.execute("UPDATE sync_log SET synced_at = ? WHERE status = 'backfill'", (_LAST_OK,))
    conn.execute("UPDATE sync_log SET synced_at = ? WHERE status = 'ok'", (_MARK,))
    conn.commit()
    conn.close()
    starts = []
    with _sync(starts):
        sync_tools.run_sync(["activity"])
    assert starts == ["2026-08-18"]


def test_with_no_successful_sync_the_mark_is_the_start(cache):
    """The cache's first sync would otherwise reach back only the default days."""
    conn = sqlite3.connect(cache)
    conn.execute("DELETE FROM sync_log WHERE status = 'ok'")
    conn.commit()
    conn.close()
    starts = []
    with _sync(starts):
        sync_tools.run_sync(["activity"], days=30)
    assert starts == ["2026-08-18"]


def test_a_recent_mark_does_not_shorten_a_first_sync(cache):
    today = date.today()
    conn = sqlite3.connect(cache)
    conn.execute("DELETE FROM sync_log")
    _log(conn, local_noon(today - timedelta(days=3)), "backfill")
    conn.close()
    starts = []
    with _sync(starts):
        sync_tools.run_sync(["activity"])
    assert starts == [(today - timedelta(days=30)).isoformat()]


def test_a_failed_sync_keeps_the_mark(cache):
    def fail():
        raise sync_tools.api.WithingsAPIError("a fictional failure")

    with _sync([], fail):
        sync_tools.run_sync(["activity"])
    assert [status for status, _ in _statuses(cache)] == ["ok", "backfill", "error"]


def test_a_mark_written_during_a_sync_survives_it_and_the_next_sync_reaches_it(cache):
    """As a merge at another start can, while a sync is in flight from a later date."""
    conn = sqlite3.connect(cache)
    conn.execute("DELETE FROM sync_log WHERE status = 'backfill'")
    conn.commit()
    conn.close()

    def merge_meanwhile():
        other = sqlite3.connect(cache)
        _log(other, _MARK, "backfill")
        other.close()

    starts = []
    with _sync(starts, merge_meanwhile):
        sync_tools.run_sync(["activity"])
    assert starts == ["2026-11-20"]
    assert ("backfill", _MARK) in _statuses(cache)

    with _sync(starts):
        sync_tools.run_sync(["activity"])
    assert starts[-1] == "2026-08-18"
    assert "backfill" not in [status for status, _ in _statuses(cache)]


def test_of_two_marks_the_earlier_is_the_start(cache):
    conn = sqlite3.connect(cache)
    _log(conn, local_noon("2026-10-01"), "backfill")
    _log(conn, local_noon("2026-08-01"), "backfill")
    conn.close()
    starts = []
    with _sync(starts):
        sync_tools.run_sync(["activity"])
    assert starts == ["2026-07-18"]


def test_a_mark_only_clears_its_own_type(cache):
    conn = sqlite3.connect(cache)
    _log(conn, _MARK, "backfill", data_type="body")
    conn.close()
    with _sync([]):
        sync_tools.run_sync(["activity"])
    assert _statuses(cache, "body") == [("backfill", _MARK)]


def test_a_mark_is_not_a_successful_sync(cache):
    conn = db.get_db(cache)
    try:
        assert db.get_last_sync(conn, "activity") == _LAST_OK
    finally:
        conn.close()


def test_a_mark_makes_a_cached_read_sync_even_after_today_s_sync(cache):
    conn = sqlite3.connect(cache)
    _log(conn, local_noon(date.today()), "ok")
    conn.close()
    with patch.object(sync_tools, "run_sync") as run:
        sync_tools.auto_sync_if_stale("activity")
    run.assert_called_once_with(["activity"])

    conn = sqlite3.connect(cache)
    conn.execute("DELETE FROM sync_log WHERE status = 'backfill'")
    conn.commit()
    conn.close()
    with patch.object(sync_tools, "run_sync") as run:
        sync_tools.auto_sync_if_stale("activity")
    run.assert_not_called()
