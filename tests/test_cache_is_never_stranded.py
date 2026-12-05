"""A previous install's cache, once found, is never left behind for good."""

import json
import os
import sqlite3
from pathlib import Path

from tests.fixtures import fake_activity_db_row
from tests.layouts import fake_env, install_copy, purelib, run_child
from withings_mcp import config, db, migrate

_ROW = "a fictional cached row"


def _old_cache(module_file):
    old = config.old_root(module_file) / "withings.db"
    conn = sqlite3.connect(old)
    conn.execute("CREATE TABLE t (v TEXT)")
    conn.execute("INSERT INTO t VALUES (?)", (_ROW,))
    conn.commit()
    conn.close()
    return old


def _layout(home):
    return config.Layout(
        True,
        home / ".config" / "withings-mcp",
        home / ".local" / "share" / "withings-mcp" / "withings.db",
        True,
        True,
        False,
        False,
    )


def _rows(path):
    conn = sqlite3.connect(path)
    try:
        return [row[0] for row in conn.execute("SELECT v FROM t")]
    finally:
        conn.close()


def test_a_cache_created_while_planning_is_still_moved(tmp_path, monkeypatch):
    """As a running server's `get_db` can, between the planner's looks at the path."""
    module_file = fake_env(tmp_path / "env")
    old = _old_cache(module_file)
    layout = _layout(tmp_path / "home")
    looks = []
    real_exists = os.path.exists

    def racing_exists(path):
        if Path(path) == layout.db_path:
            looks.append(path)
            if len(looks) == 1:
                layout.db_path.parent.mkdir(parents=True)
                sqlite3.connect(layout.db_path).close()
                return False
        return real_exists(path)

    with monkeypatch.context() as patched:
        patched.setattr(os.path, "exists", racing_exists)
        plan = config.plan_migration(module_file, layout, os.getuid() if os.name != "nt" else None)

    assert looks, "the planner no longer looks at the cache path, so this proves nothing"
    assert [part.status for part in plan.parts] == ["move"]
    migrate.apply(plan)
    assert not (layout.db_path.parent / config.MARKER_NAME).exists()
    assert old.exists()

    migrate.apply(config.plan_migration(module_file, layout, None))
    assert _rows(layout.db_path) == [_ROW]
    assert not old.exists()


_START_SERVER = """
import sys
from withings_mcp import cli
cli.mcp.run = lambda **kwargs: sys.stderr.write("SERVER STARTED\\n")
sys.argv = ["withings-mcp"]
cli.main()
"""
_DOCTOR = """
import sys
from withings_mcp import cli
sys.argv = ["withings-mcp", "doctor"]
cli.main()
"""
_OLD_OK = "2026-09-01T10:00:00+00:00"
_NEW_OK = "2026-11-05T10:00:00+00:00"


def _cache(path, days, synced):
    conn = db.get_db(path)
    for day in days:
        db.save_activity(conn, fake_activity_db_row(date=day))
    db.log_sync(conn, "activity", "ok")
    conn.execute("UPDATE sync_log SET synced_at = ?", (synced,))
    conn.commit()
    conn.close()


def _days(path):
    conn = sqlite3.connect(path)
    try:
        return sorted(row[0] for row in conn.execute("SELECT date FROM activities"))
    finally:
        conn.close()


def test_what_0_12_0_left_is_merged_at_the_first_start_and_nothing_more_at_the_next(tmp_path):
    """The sign-in moved, a cache started at the new path, and the old one in its environment."""
    site = install_copy(purelib(tmp_path / "env", "venv"))
    home = tmp_path / "home"
    home.mkdir()
    old_root = site.parent
    config_dir = home / ".config" / "withings-mcp"
    config_dir.mkdir(parents=True)
    for name, contents in (
        ("withings_client.json", {"client_id": "fictional", "client_secret": "fictional"}),
        ("withings_tokens.json", {"refresh_token": "fictional"}),
    ):
        (config_dir / name).write_text(json.dumps(contents))
        if os.name != "nt":
            (old_root / "config").mkdir(exist_ok=True)
            (old_root / "config" / name).symlink_to(config_dir / name)
    (config_dir / config.MARKER_NAME).write_text("")
    old = old_root / "withings.db"
    new = home / ".local" / "share" / "withings-mcp" / "withings.db"
    _cache(old, ["2026-08-30", "2026-08-31"], _OLD_OK)
    _cache(new, ["2026-11-04", "2026-11-05"], _NEW_OK)
    # 0.12.0 left one at every start that planned the cache.
    (new.parent / ".move.lock").write_text("")

    before = run_child(site, home, _DOCTOR).stdout
    assert "will be merged into this one on the next start" in before
    assert "a start has already tried" not in before

    first = run_child(site, home, _START_SERVER)
    assert first.returncode == 0, first.stderr
    assert first.stderr.splitlines() == [
        "withings_mcp.migrate: merged the previous install's cache into the one in "
        "~/.local/share/withings-mcp",
        "SERVER STARTED",
    ]
    assert _days(new) == ["2026-08-30", "2026-08-31", "2026-11-04", "2026-11-05"]
    assert not old.exists()
    assert not (new.parent / config.TRIED_NAME).exists()
    conn = db.get_db(new)
    try:
        assert db.get_backfill(conn, "activity") == _OLD_OK
    finally:
        conn.close()

    second = run_child(site, home, _START_SERVER)
    assert second.returncode == 0, second.stderr
    assert second.stderr.splitlines() == ["SERVER STARTED"]
    assert _days(new) == ["2026-08-30", "2026-08-31", "2026-11-04", "2026-11-05"]
