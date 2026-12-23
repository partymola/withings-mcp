"""What a sync asks Withings for, and when it writes what came back."""

import contextlib
import sqlite3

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
