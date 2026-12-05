"""A previous install's cache, once found, is never left behind for good."""

import os
import sqlite3
from pathlib import Path

from tests.layouts import fake_env
from withings_mcp import config, migrate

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
