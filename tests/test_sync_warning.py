"""A cached answer says when the sync before it failed.

Without that, an old cache reads as current, and an empty one as a period in
which nothing was measured.
"""

import asyncio
import contextlib
import json
import sqlite3
from datetime import datetime, timedelta, timezone

import pytest

from tests.fixtures import (
    fake_activity_db_row,
    fake_body_db_row,
    fake_sleep_db_row,
    fake_workout_db_row,
)
from withings_mcp import api, db, helpers
from withings_mcp.mcp_instance import mcp
from withings_mcp.tools import (  # noqa: F401 - importing a module registers its tools
    activity_tools,
    analysis_tools,
    body_tools,
    sleep_tools,
    sync_tools,
)

_REFUSED = "Could not obtain an access token. Run: withings-mcp auth"
_LAST_OK = "2026-01-20T09:30:15.123456+00:00"
_JANUARY = {"start_date": "2026-01-01", "end_date": "2026-01-31"}

_READS = {
    "body": ("withings_get_body", _JANUARY),
    "sleep": ("withings_get_sleep", _JANUARY),
    "activity": ("withings_get_activity", _JANUARY),
    "workouts": ("withings_get_workouts", _JANUARY),
    "trends": ("withings_trends", {"data_type": "activity", **_JANUARY}),
    "compare": ("withings_trends", {"data_type": "activity", "compare": "2026-01 vs 2025-12"}),
}


@pytest.fixture
def cache(tmp_path, monkeypatch):
    """A cache with one row of each type and no sync recorded."""

    class _Exists:
        def exists(self):
            return True

    monkeypatch.setattr(helpers, "WITHINGS_CLIENT_PATH", _Exists())
    monkeypatch.setattr(helpers, "WITHINGS_TOKENS_PATH", _Exists())
    path = tmp_path / "withings.db"
    monkeypatch.setattr(db, "DB_PATH", path)
    with contextlib.closing(db.get_db()) as conn:
        db.save_body_measurement(conn, fake_body_db_row())
        db.save_sleep_summary(conn, fake_sleep_db_row())
        db.save_activity(conn, fake_activity_db_row())
        db.save_workout(conn, fake_workout_db_row())
        conn.commit()
    return path


def _synced(path, when, status="ok"):
    with contextlib.closing(sqlite3.connect(path)) as conn:
        conn.executemany(
            "INSERT INTO sync_log (synced_at, data_type, status) VALUES (?, ?, ?)",
            [(when, t, status) for t in ("body", "sleep", "activity", "workouts")],
        )
        conn.commit()


def _failing(monkeypatch, error):
    def post(url, params):
        raise error

    monkeypatch.setattr(api, "post", post)


def _ask(name, args):
    (content,) = asyncio.run(mcp.call_tool(name, args)).content
    return json.loads(content.text)


@pytest.mark.parametrize("read", _READS)
def test_every_cached_read_says_its_sync_failed_and_still_answers(cache, monkeypatch, read):
    _synced(cache, _LAST_OK)
    _failing(monkeypatch, api.WithingsAuthError(_REFUSED))
    name, args = _READS[read]
    out = _ask(name, args)
    assert out.pop("sync_warning") == (
        "This answer comes from the cache, and the sync just before it failed. "
        f"Last successful sync: 2026-01-20 09:30 UTC. {_REFUSED}"
    )
    assert "message" not in out and len(out) >= 2


@pytest.mark.parametrize("read", _READS)
def test_an_empty_answer_says_it_too(cache, monkeypatch, read):
    """Alone, "No ... found" reads as a period in which nothing was measured."""
    with contextlib.closing(sqlite3.connect(cache)) as conn:
        for table in ("body_measurements", "sleep_summaries", "activities", "workouts"):
            conn.execute(f"DELETE FROM {table}")
        conn.commit()
    _synced(cache, _LAST_OK)
    _failing(monkeypatch, api.WithingsAuthError(_REFUSED))
    name, args = _READS[read]
    assert "the sync just before it failed" in _ask(name, args)["sync_warning"]


@pytest.mark.parametrize(
    "error",
    [
        api.WithingsAPIError("Withings API error (status 503)."),
        api.WithingsRateLimitError("slow down"),
        KeyError("a-value-from-the-reply"),
    ],
    ids=["api", "rate-limit", "unplanned"],
)
def test_a_failure_that_does_not_judge_the_credentials_never_advises_auth(
    cache, monkeypatch, error
):
    """`auth` rewrites a token file that other hosts may share."""
    _synced(cache, _LAST_OK)
    _failing(monkeypatch, error)
    warning = _ask("withings_get_activity", _JANUARY)["sync_warning"]
    assert "auth" not in warning
    assert "a-value-from-the-reply" not in warning
    reason = {"WithingsAPIError": "(status 503)", "WithingsRateLimitError": "Rate limited"}
    assert reason.get(type(error).__name__, "unexpected error (KeyError)") in warning


def test_with_no_good_sync_yet_it_says_so(cache, monkeypatch):
    _synced(cache, _LAST_OK, "auth_error")
    _failing(monkeypatch, api.WithingsAuthError(_REFUSED))
    warning = _ask("withings_get_activity", _JANUARY)["sync_warning"]
    assert "failed. No successful sync is recorded. " in warning


def test_a_cache_that_cannot_be_checked_says_so(cache, monkeypatch):
    def fail(*args):
        raise sqlite3.OperationalError("a fictional failure")

    monkeypatch.setattr(db, "get_last_sync", fail)
    assert "(OperationalError)" in sync_tools.auto_sync_if_stale("activity")["sync_warning"]


@pytest.mark.parametrize("read", _READS)
def test_a_current_cache_and_a_sync_that_works_carry_no_warning(cache, monkeypatch, read):
    name, args = _READS[read]
    monkeypatch.setattr(api, "post", lambda url, params: {})
    assert "sync_warning" not in _ask(name, args), "after a sync that worked"
    _failing(monkeypatch, AssertionError("synced again the same day"))
    assert "sync_warning" not in _ask(name, args), "with today's sync already done"


def test_a_live_answer_carries_no_warning_about_the_cache(cache, monkeypatch):
    _synced(cache, (datetime.now(timezone.utc) - timedelta(days=9)).isoformat())
    monkeypatch.setattr(api, "post", lambda url, params: {})
    for name in ("body", "sleep", "activity", "workouts"):
        tool, args = _READS[name]
        assert "sync_warning" not in _ask(tool, {**args, "live": True})
