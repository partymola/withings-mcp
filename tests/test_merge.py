"""A previous install's cache merged into the one already at its new path.

Plans are made from trees fabricated under tmp_path, as in `test_migrate.py`;
the autouse `tripwire` fixture fails any mover call that leaves the temp dir.
"""

import json
import os
import sqlite3
import subprocess
import sys
import threading
from datetime import date, timedelta
from pathlib import Path
from urllib.parse import quote

import pytest

from tests.fixtures import (
    fake_activity_db_row,
    fake_body_db_row,
    fake_sleep_db_row,
    fake_workout_db_row,
)
from tests.layouts import fake_env, install_copy, purelib, run_child
from withings_mcp import config, db, migrate

_POSIX = sys.platform != "win32"
_UID = os.getuid() if _POSIX else None
skip_non_posix = pytest.mark.skipif(not _POSIX, reason="POSIX links")

_OLD_OK = "2026-09-01T10:00:00+00:00"
_NEW_OK = "2026-11-05T10:00:00+00:00"
_MERGED = "merged the previous install's cache into the one in ~/.local/share/withings-mcp"
_CHANGED = (
    "merged the cache from the previous install's location, but it changed meanwhile, so it "
    "stays there and the next start adds what is new"
)


def _merge_failure(step, error):
    return (
        f"could not merge the cache from the previous install's location ({step}: {error}); "
        "it stays there and the next start tries again"
    )


def _cache(path, activities=(), body=(), sleep=(), workouts=(), synced=None):
    """A cache with this release's schema, holding the rows given and one ok sync per type."""
    conn = db.get_db(path)
    for row in activities:
        db.save_activity(conn, row)
    for row in body:
        db.save_body_measurement(conn, row)
    for row in sleep:
        db.save_sleep_summary(conn, row)
    for row in workouts:
        db.save_workout(conn, row)
    if synced:
        for data_type in ("activity", "body", "sleep", "workouts"):
            conn.execute(
                "INSERT INTO sync_log (synced_at, data_type, status, records_added, notes) "
                "VALUES (?, ?, 'ok', 0, '')",
                (synced, data_type),
            )
    conn.commit()
    conn.close()


def _rows(path, table, columns="*"):
    conn = sqlite3.connect(f"file:{quote(os.fsencode(path))}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    try:
        return [dict(r) for r in conn.execute(f"SELECT {columns} FROM {table} ORDER BY id")]
    finally:
        conn.close()


def _log(path):
    return [
        (r["data_type"], r["status"], r["synced_at"])
        for r in _rows(path, "sync_log", "data_type, status, synced_at")
    ]


@pytest.fixture
def capture(caplog):
    caplog.set_level("INFO", logger="withings_mcp.migrate")
    return caplog


def _logged(caplog):
    return [r.getMessage() for r in caplog.records]


class _Install:
    """An old cache in a fake environment, and the new paths under a home."""

    def __init__(self, tmp_path):
        self.env = fake_env(tmp_path / "env")
        root = config.old_root(self.env)
        self.old = root / "withings.db"
        self.old_token = root / "config" / "withings_tokens.json"
        self.home = tmp_path / "home"
        self.home.mkdir()
        self.new = self.home / ".local" / "share" / "withings-mcp" / "withings.db"
        self.new.parent.mkdir(parents=True)
        self.token = self.home / ".config" / "withings-mcp" / "withings_tokens.json"
        self.marker = self.new.parent / config.MARKER_NAME

    def plan(self):
        layout = config.resolve_layout(self.env, self.home, {})
        return config.plan_migration(self.env, layout, _UID)

    def start(self):
        plans = []

        def planner():
            plans.append(self.plan())
            return plans[-1]

        migrate.move(planner)
        return plans[-1]


@pytest.fixture
def install(tmp_path):
    return _Install(tmp_path)


_NEW_DAY = fake_activity_db_row(date="2026-11-30", steps=99)


def _two_caches(install, old_rows, new_rows=(_NEW_DAY,)):
    """An old cache, and a new one holding data, so the two are merged."""
    _cache(install.old, activities=old_rows, synced=_OLD_OK)
    _cache(install.new, activities=new_rows, synced=_NEW_OK)


def _days(path):
    return [(r["date"], r["steps"]) for r in _rows(path, "activities", "date, steps")]


# --- What arrives ------------------------------------------------------------


def test_every_old_row_arrives_though_both_caches_number_from_one(install, capture):
    """`id` is left out: copied, the old rows' ids clash with the new ones' and are dropped."""
    old = [fake_activity_db_row(date=f"2026-01-0{i}", steps=i) for i in range(1, 6)]
    new = [fake_activity_db_row(date=f"2026-11-0{i}", steps=10 + i) for i in range(1, 4)]
    _two_caches(install, old, new)

    install.start()

    assert _logged(capture) == [_MERGED]
    assert sorted(_days(install.new)) == sorted(
        [(r["date"], r["steps"]) for r in old] + [(r["date"], r["steps"]) for r in new]
    )
    assert not os.path.lexists(install.old)
    assert install.marker.exists()
    # Its attempts stay with the cache that made them; only the mark is added.
    assert [entry for entry in _log(install.new) if entry[2] == _OLD_OK] == [
        ("activity", "backfill", _OLD_OK)
    ]


def test_a_row_both_caches_hold_keeps_the_new_cache_s_values(install):
    _two_caches(
        install,
        [fake_activity_db_row(date="2026-01-01", steps=1)],
        [fake_activity_db_row(date="2026-01-01", steps=2)],
    )
    install.start()
    assert _days(install.new) == [("2026-01-01", 2)]


@pytest.mark.parametrize(
    "table, writer, old_row, new_row",
    [
        ("activities", "activities", fake_activity_db_row(steps=1), fake_activity_db_row(steps=2)),
        ("body_measurements", "body", fake_body_db_row(weight_kg=1.0), fake_body_db_row()),
        ("sleep_summaries", "sleep", fake_sleep_db_row(sleep_score=1), fake_sleep_db_row()),
        ("workouts", "workouts", fake_workout_db_row(calories=1), fake_workout_db_row()),
        (
            "workouts",
            "workouts",
            fake_workout_db_row(category=None, calories=1),
            fake_workout_db_row(category=None),
        ),
    ],
    ids=["activity", "body", "sleep", "workout", "workout-with-no-category"],
)
def test_a_row_in_both_caches_with_one_column_different_is_stored_once(
    install, table, writer, old_row, new_row
):
    """Keyed as each table's writer keys it. A NULL category is compared with IS,
    since a workout recorded at the same start is the same workout."""
    _cache(install.old, **{writer: [old_row]})
    _cache(install.new, **{writer: [new_row]})
    install.start()
    rows = _rows(install.new, table)
    assert len(rows) == 1
    assert {k: rows[0][k] for k in new_row} == new_row
    assert not install.old.exists() and install.marker.exists(), "the merge did not finish"


def test_body_rows_with_no_group_id_are_kept_as_their_writer_keeps_them(install):
    """A NULL grpid never clashes, in the writer or here, so only an exact copy is one row."""
    same = fake_body_db_row(grpid=None, weight_kg=3.0)
    _cache(install.old, body=[fake_body_db_row(grpid=None, weight_kg=1.0), same])
    _cache(install.new, body=[fake_body_db_row(grpid=None, weight_kg=2.0), same])
    install.start()
    weights = sorted(r["weight_kg"] for r in _rows(install.new, "body_measurements"))
    assert weights == [1.0, 2.0, 3.0]


def test_a_merge_run_again_adds_nothing_and_marks_nothing_again(install):
    old = [fake_activity_db_row(date="2026-01-01", steps=1)]
    _two_caches(install, old, [fake_activity_db_row(date="2026-11-01", steps=2)])
    plan = install.plan()

    migrate.apply(plan)
    first = (_days(install.new), _log(install.new))
    _cache(install.old, activities=old)
    migrate.apply(plan)

    assert (_days(install.new), _log(install.new)) == first


def test_an_old_cache_lacking_a_table_or_a_column_merges_what_it_has(install):
    """Every release has kept one schema, so only a hand-edited cache differs."""
    schema = db.SCHEMA.replace("    steps INTEGER,\n", "")
    assert schema != db.SCHEMA, "the steps column is no longer where this test removes it"
    conn = sqlite3.connect(install.old)
    conn.executescript(schema)
    conn.execute("DROP TABLE workouts")
    conn.execute("INSERT INTO activities (date) VALUES ('2026-01-01')")
    conn.commit()
    conn.close()
    _cache(install.new, activities=[fake_activity_db_row(date="2026-11-01", steps=2)])

    install.start()

    assert sorted(_days(install.new)) == [("2026-01-01", None), ("2026-11-01", 2)]
    assert not install.old.exists() and install.marker.exists()


def test_a_row_that_breaks_a_constraint_fails_the_merge_rather_than_being_dropped(install, capture):
    """Hand-edited, an old table can lack NOT NULL, and its row has nowhere to go."""
    conn = sqlite3.connect(install.old)
    conn.executescript(db.SCHEMA.replace("date TEXT NOT NULL UNIQUE", "date TEXT UNIQUE"))
    conn.execute("INSERT INTO activities (date, steps) VALUES (NULL, 1)")
    conn.execute("INSERT INTO activities (date, steps) VALUES ('2026-01-01', 2)")
    conn.commit()
    conn.close()
    _cache(install.new, activities=[fake_activity_db_row(date="2026-11-01", steps=3)])

    install.start()

    assert _logged(capture) == [_merge_failure("merging the databases", "IntegrityError")]
    assert _days(install.new) == [("2026-11-01", 3)]
    assert install.old.exists() and not install.marker.exists()
    tried = install.new.parent / config.TRIED_NAME
    assert tried.read_bytes() == config.attempt_record("merge", install.old), (
        "doctor cannot tell which start tried"
    )


def test_a_part_planned_done_clears_the_sign_that_a_start_tried(install):
    """As after the user moves the old cache out of the way, the way out doctor gives."""
    _cache(install.new, activities=[_NEW_DAY])
    tried = install.new.parent / config.TRIED_NAME
    tried.write_bytes(config.attempt_record("merge", install.old))
    assert [(p.name, p.status) for p in install.plan().parts] == [("cache", "done")]
    install.start()
    assert install.marker.exists() and not os.path.lexists(tried)


def test_a_move_that_placed_nothing_clears_the_sign_that_a_start_tried(install, capture):
    """Something else put a cache there, which is no failure; the next start merges."""
    _cache(install.old, activities=[fake_activity_db_row(date="2026-01-01", steps=1)])
    plan = install.plan()
    assert [p.status for p in plan.parts] == ["move"]
    _cache(install.new, activities=[_NEW_DAY])
    migrate.apply(plan)
    assert _logged(capture) == [
        "did not move the cache from the previous install's location, because something else "
        "put files at its new location meanwhile; the next start looks again"
    ]
    assert not os.path.lexists(install.new.parent / config.TRIED_NAME)


@skip_non_posix
def test_a_link_where_a_start_notes_its_attempt_is_not_followed(install, tmp_path):
    _two_caches(install, [fake_activity_db_row(date="2026-01-01", steps=1)])
    elsewhere = tmp_path / "elsewhere"
    elsewhere.write_text("my own notes\n")
    (install.new.parent / config.TRIED_NAME).symlink_to(elsewhere)
    install.start()
    assert elsewhere.read_text() == "my own notes\n"
    assert install.marker.exists()


def test_a_merge_that_succeeds_leaves_no_sign_that_a_start_tried(install, monkeypatch):
    _two_caches(install, [fake_activity_db_row(date="2026-01-01")])
    with monkeypatch.context() as patched:
        patched.setattr(migrate, "_add_rows", _raising(sqlite3.OperationalError("fictional")))
        install.start()
    assert (install.new.parent / config.TRIED_NAME).exists()
    install.start()
    assert install.marker.exists()
    assert not (install.new.parent / config.TRIED_NAME).exists()


def test_an_old_cache_that_cannot_be_removed_after_its_merge_says_it_was_merged(
    install, capture, tripwire
):
    _two_caches(install, [fake_activity_db_row(date="2026-01-01")])
    tripwire.errors["unlink"] = PermissionError("fictional")
    install.start()
    del tripwire.errors["unlink"]
    assert _logged(capture) == [
        "merged the database, but could not take it out of the previous install's location "
        "(PermissionError)",
        _MERGED,
    ]


def test_an_old_cache_beside_the_sign_in_this_start_moves_is_merged(install, capture):
    """That token becomes the move's link, which the guard lets through: waiting gains nothing."""
    _two_caches(install, [fake_activity_db_row(date="2026-01-01", steps=1)])
    install.old_token.parent.mkdir(parents=True, exist_ok=True)
    install.old_token.write_text(json.dumps({"refresh_token": "fictional"}))
    client = {"client_id": "fictional", "client_secret": "fictional"}
    (install.old_token.parent / "withings_client.json").write_text(json.dumps(client))
    assert [p.status for p in install.plan().parts] == ["merge", "move"]

    install.start()

    assert _logged(capture) == [
        _MERGED,
        "moved the sign-in from the previous install's location to ~/.config/withings-mcp",
    ]
    assert sorted(_days(install.new)) == [("2026-01-01", 1), ("2026-11-30", 99)]
    assert not install.old.exists() and install.token.exists()


# --- The backfill mark -------------------------------------------------------


def test_each_type_that_gained_rows_reaches_back_to_the_older_last_sync(install):
    _cache(
        install.old,
        activities=[fake_activity_db_row(date="2026-01-01")],
        sleep=[fake_sleep_db_row(date="2026-01-01")],
        synced=_OLD_OK,
    )
    _cache(install.new, sleep=[fake_sleep_db_row(date="2026-01-01")], synced=_NEW_OK)

    install.start()

    marks = [entry for entry in _log(install.new) if entry[1] == "backfill"]
    assert marks == [("activity", "backfill", _OLD_OK)]


def test_the_mark_reaches_back_to_the_old_cache_s_latest_success_not_a_later_failure(install):
    _cache(install.old, activities=[fake_activity_db_row(date="2026-01-01")])
    _cache(install.new, activities=[fake_activity_db_row(date="2026-11-01")], synced=_NEW_OK)
    conn = sqlite3.connect(install.old)
    for synced_at, status in (
        ("2026-08-01T10:00:00+00:00", "ok"),
        (_OLD_OK, "ok"),
        ("2026-10-01T10:00:00+00:00", "error"),
    ):
        conn.execute(
            "INSERT INTO sync_log (synced_at, data_type, status, records_added, notes) "
            "VALUES (?, 'activity', ?, 0, '')",
            (synced_at, status),
        )
    conn.commit()
    conn.close()
    install.start()
    assert [entry for entry in _log(install.new) if entry[1] == "backfill"] == [
        ("activity", "backfill", _OLD_OK)
    ]


def test_with_no_sync_in_the_old_cache_the_mark_is_the_new_cache_s_last(install):
    _cache(install.old, activities=[fake_activity_db_row(date="2026-01-01")])
    _cache(install.new, activities=[fake_activity_db_row(date="2026-11-01")], synced=_NEW_OK)
    install.start()
    assert ("activity", "backfill", _NEW_OK) in _log(install.new)


def test_an_old_cache_with_no_sync_log_still_merges(install):
    conn = sqlite3.connect(install.old)
    conn.executescript(db.SCHEMA)
    conn.execute("DROP TABLE sync_log")
    db.save_activity(conn, fake_activity_db_row(date="2026-01-01", steps=1))
    conn.commit()
    conn.close()
    _cache(install.new, activities=[fake_activity_db_row(date="2026-11-01", steps=2)])

    install.start()

    assert sorted(_days(install.new)) == [("2026-01-01", 1), ("2026-11-01", 2)]
    assert [entry for entry in _log(install.new) if entry[1] == "backfill"] == []


def test_every_cache_table_is_synced_as_a_type_the_backfill_can_mark():
    tables = {
        name
        for (name,) in sqlite3.connect(":memory:")
        .executescript(db.SCHEMA)
        .execute("SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'")
    }
    assert set(migrate.DATA_TYPES) == tables - {"sync_log"}
    assert sorted(migrate.DATA_TYPES.values()) == sorted(["body", "sleep", "activity", "workouts"])


# --- Locks, kills and a busy cache -------------------------------------------


def test_the_write_lock_is_taken_before_the_old_cache_is_attached(install, monkeypatch):
    """In the other order the commit fails while anything reads the old cache."""
    _two_caches(install, [fake_activity_db_row(date="2026-01-01")])
    statements = []
    real_connect = sqlite3.connect

    class Recorded(sqlite3.Connection):
        def execute(self, sql, *args):
            statements.append(sql.split()[0])
            return super().execute(sql, *args)

    def connect(database, *args, **kwargs):
        if "mode=rw" in str(database):
            kwargs["factory"] = Recorded
        return real_connect(database, *args, **kwargs)

    reader = sqlite3.connect(install.old, isolation_level=None)
    reader.execute("BEGIN")
    reader.execute("SELECT count(*) FROM activities").fetchone()
    try:
        with monkeypatch.context() as patched:
            patched.setattr(sqlite3, "connect", connect)
            migrate.apply(install.plan())
    finally:
        reader.execute("ROLLBACK")
        reader.close()

    assert statements[0] == "BEGIN" and "ATTACH" in statements
    assert "COMMIT" in statements
    assert _days(install.new)


def test_a_cache_a_reader_holds_past_the_wait_leaves_both_as_they_were(
    install, capture, monkeypatch
):
    _two_caches(
        install,
        [fake_activity_db_row(date="2026-01-01")],
        [fake_activity_db_row(date="2026-11-01")],
    )
    before = (install.old.read_bytes(), install.new.read_bytes())
    monkeypatch.setattr(migrate, "_BUSY_SECONDS", 0.2)
    timeouts = []
    real_connect = sqlite3.connect

    def connect(database, *args, **kwargs):
        if "mode=rw" in str(database):
            timeouts.append(kwargs.get("timeout"))
        return real_connect(database, *args, **kwargs)

    reader = sqlite3.connect(install.new, isolation_level=None, check_same_thread=False)
    reader.execute("BEGIN")
    reader.execute("SELECT count(*) FROM activities").fetchone()
    try:
        with monkeypatch.context() as patched:
            patched.setattr(sqlite3, "connect", connect)
            mover = threading.Thread(target=install.start, daemon=True)
            mover.start()
            mover.join(timeout=30)
        assert not mover.is_alive(), "the merge waited on the cache's reader without limit"
    finally:
        reader.execute("ROLLBACK")
        reader.close()

    assert timeouts == [0.2], "the merge did not wait for its own busy timeout"
    assert _logged(capture) == [_merge_failure("merging the databases", "OperationalError")]
    assert (install.old.read_bytes(), install.new.read_bytes()) == before
    assert not install.marker.exists()


def test_a_merge_waits_for_another_start_holding_the_cache_folder_s_lock(install):
    _two_caches(install, [fake_activity_db_row(date="2026-01-01", steps=1)])
    fd = os.open(install.new.parent / migrate.LOCK_NAME, os.O_RDWR | os.O_CREAT, 0o600)
    try:
        if _POSIX:
            import fcntl

            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        else:
            import msvcrt

            msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
        install.start()
        assert install.old.exists() and _days(install.new) == [("2026-11-30", 99)]
    finally:
        os.close(fd)
    install.start()
    assert not install.old.exists()


def test_an_old_cache_waiting_on_a_new_path_that_cannot_be_read_is_logged(install, capture):
    _cache(install.old, activities=[fake_activity_db_row(date="2026-01-01")])
    install.new.write_bytes(b"this is not a database")
    install.start()
    assert _logged(capture) == [
        "left the cache in the previous install's location, because " + config.CANNOT_READ
    ]
    assert install.old.exists()


_KILLED = """
import os, sys
from withings_mcp import config, migrate
migrate.{name} = lambda *args, **kwargs: os._exit(0)
migrate.apply(config.pending_migration())
sys.exit("the start was not killed")
"""


_TWO_STARTS = """
import logging, sys
logging.basicConfig(level=logging.INFO, format="%(name)s: %(message)s", stream=sys.stderr)
from withings_mcp import migrate
migrate.run()
migrate.run()
"""


@pytest.mark.parametrize(
    "when, name",
    [("before-the-commit", "_make_private"), ("after-the-commit", "_retire")],
)
def test_a_start_killed_before_or_after_the_commit_leaves_the_next_start_to_finish(
    tmp_path, when, name
):
    site = install_copy(purelib(tmp_path / "env", "venv"))
    home = tmp_path / "home"
    home.mkdir()
    old = site.parent / "withings.db"
    new = home / ".local" / "share" / "withings-mcp" / "withings.db"
    new.parent.mkdir(parents=True)
    _cache(old, activities=[fake_activity_db_row(date=f"2026-01-0{i}") for i in range(1, 4)])
    _cache(new, activities=[fake_activity_db_row(date="2026-11-01")], synced=_NEW_OK)

    killed = run_child(site, home, _KILLED.format(name=name))
    assert killed.returncode == 0, killed.stderr
    journal = Path(f"{new}-journal")
    if when == "before-the-commit":
        assert journal.is_file() and journal.stat().st_size > 0, "it was not killed mid-transaction"
        assert len(_rows(old, "activities")) == 3
    else:
        assert len(_rows(new, "activities")) == 4
    assert old.exists() and not (new.parent / ".migrated").exists()

    finished = run_child(site, home, _TWO_STARTS)
    assert finished.returncode == 0, finished.stderr
    assert finished.stderr.splitlines() == [f"withings_mcp.migrate: {_MERGED}"]
    assert sorted(r["date"] for r in _rows(new, "activities")) == [
        "2026-01-01",
        "2026-01-02",
        "2026-01-03",
        "2026-11-01",
    ]
    assert [entry for entry in _log(new) if entry[1] == "backfill"] == [
        ("activity", "backfill", _NEW_OK)
    ]
    assert not old.exists() and (new.parent / ".migrated").exists()


# --- The old cache, from the check to its retire -----------------------------


@pytest.mark.skipif(not _POSIX, reason="Windows refuses to delete a file the move holds open")
def test_an_old_cache_removed_before_it_is_attached_is_not_created_empty(
    install, capture, tripwire
):
    """Attached by a plain path, it would be created empty and merged as nothing."""
    _two_caches(install, [fake_activity_db_row(date="2026-01-01")])
    plan = install.plan()
    target = f"file:{quote(os.fsencode(install.new))}?mode=rw"

    def remove_the_old_cache(index, name, args, kwargs):
        if name == "connect" and args[0] == target:
            tripwire.after = None
            install.old.unlink()

    tripwire.after = remove_the_old_cache
    migrate.apply(plan)
    tripwire.after = None

    assert _logged(capture) == [_merge_failure("merging the databases", "OperationalError")]
    assert not install.old.exists()
    assert not install.marker.exists()


@pytest.mark.skipif(not _POSIX, reason="Windows has no owners here")
@pytest.mark.parametrize("which", ["old", "new"])
def test_a_cache_owned_by_another_user_at_merge_time_is_left_as_it_was(
    install, capture, monkeypatch, which
):
    _two_caches(install, [fake_activity_db_row(date="2026-01-01")])
    plan = install.plan()
    before = (install.old.read_bytes(), install.new.read_bytes())
    inode, real_fstat = os.stat(getattr(install, which)).st_ino, os.fstat

    def fstat(fd):
        result = real_fstat(fd)
        if result.st_ino != inode:
            return result
        values = list(result)
        values[4] = result.st_uid + 1
        return os.stat_result(values)

    with monkeypatch.context() as patched:
        patched.setattr(os, "fstat", fstat)
        migrate.apply(plan)

    step = "opening the old database" if which == "old" else "merging the databases"
    assert _logged(capture) == [_merge_failure(step, "MoveAbandoned")]
    assert (install.old.read_bytes(), install.new.read_bytes()) == before


@pytest.mark.skipif(not _POSIX, reason="Windows refuses to replace a file the move holds open")
@pytest.mark.parametrize("which", ["old", "new"])
def test_a_cache_replaced_after_it_was_checked_is_left_as_it_was(
    install, tmp_path, capture, tripwire, which
):
    """SQLite opens the path, so the file checked and the file opened are compared."""
    _two_caches(install, [fake_activity_db_row(date="2026-01-01")])
    plan = install.plan()
    replacement = tmp_path / "replacement.db"
    _cache(replacement, activities=[fake_activity_db_row(date="2026-12-01", steps=7)])
    contents = replacement.read_bytes()
    path = getattr(install, which)
    target = f"file:{quote(os.fsencode(install.new))}?mode=rw"

    def replace(index, name, args, kwargs):
        if name == "connect" and args[0] == target:
            tripwire.after = None
            os.replace(replacement, path)

    tripwire.after = replace
    migrate.apply(plan)
    tripwire.after = None

    assert _logged(capture) == [_merge_failure("merging the databases", "MoveAbandoned")]
    assert path.read_bytes() == contents
    assert not install.marker.exists()


def test_an_old_cache_replaced_before_its_stamp_is_opened_is_left_as_it_was(
    install, tmp_path, capture, tripwire
):
    """The stamp's descriptor and the path then agree, so only the inode checked when
    the old cache was opened tells the two files apart."""
    _two_caches(install, [fake_activity_db_row(date="2026-01-01")])
    plan = install.plan()
    replacement = tmp_path / "replacement.db"
    _cache(replacement, activities=[fake_activity_db_row(date="2026-12-01", steps=7)])
    contents = replacement.read_bytes()

    def replace(index, name, args, kwargs):
        if name == "open" and Path(args[0]) == install.new:
            tripwire.after = None
            os.replace(replacement, install.old)

    tripwire.after = replace
    migrate.apply(plan)
    tripwire.after = None

    assert _logged(capture) == [_merge_failure("merging the databases", "MoveAbandoned")]
    assert install.old.read_bytes() == contents
    assert _days(install.new) == [("2026-11-30", 99)]


@pytest.mark.skipif(not _POSIX, reason="Windows has no modes")
def test_a_cache_merged_into_is_made_private(install):
    _two_caches(install, [fake_activity_db_row(date="2026-01-01")])
    os.chmod(install.new, 0o644)
    install.start()
    assert os.stat(install.new).st_mode & 0o777 == 0o600


def _padded(path):
    """Add a table no cache table is in, which only SQLite's quick check reads."""
    conn = sqlite3.connect(path)
    conn.execute("CREATE TABLE padding (v TEXT)")
    conn.executemany("INSERT INTO padding VALUES (?)", [("x" * 500,)] * 200)
    conn.commit()
    conn.close()


def _damage(path):
    """Overwrite the header of the last page, the padding's: no b-tree page has this type."""
    conn = sqlite3.connect(path)
    page = conn.execute("PRAGMA page_size").fetchone()[0]
    conn.close()
    with open(path, "r+b") as damaged:
        damaged.seek(os.path.getsize(path) - page)
        damaged.write(b"\xff" * 8)


def test_a_damaged_old_cache_planned_while_sound_is_not_moved(install, capture):
    """The move checks it under its read lock, as the merge does: a copy would carry the damage."""
    _cache(install.old, activities=[fake_activity_db_row(date="2026-01-01")])
    _padded(install.old)
    plan = install.plan()
    assert [p.status for p in plan.parts] == ["move"]
    _damage(install.old)
    migrate.apply(plan)
    assert not install.new.exists()
    assert install.old.exists() and not install.marker.exists()


def _then(monkeypatch, after_commit):
    real = migrate._merge_into

    def merge_then(*args, **kwargs):
        stamp = real(*args, **kwargs)
        after_commit()
        return stamp

    monkeypatch.setattr(migrate, "_merge_into", merge_then)


def test_a_write_to_the_old_cache_just_after_the_commit_is_seen(install, capture, monkeypatch):
    """The stamp is taken under the old cache's read lock, before the commit releases it."""
    _two_caches(install, [fake_activity_db_row(date="2026-01-01", steps=1)])
    real_connect = sqlite3.connect

    class WriteAfterTheCommit(sqlite3.Connection):
        def execute(self, sql, *args):
            result = super().execute(sql, *args)
            if sql == "COMMIT":
                other = real_connect(install.old)
                db.save_activity(other, fake_activity_db_row(date="2026-01-02", steps=2))
                other.commit()
                other.close()
            return result

    def connect(database, *args, **kwargs):
        if "mode=rw" in str(database):
            kwargs["factory"] = WriteAfterTheCommit
        return real_connect(database, *args, **kwargs)

    with monkeypatch.context() as patched:
        patched.setattr(sqlite3, "connect", connect)
        install.start()

    assert _logged(capture) == [_CHANGED]
    assert install.old.exists() and not install.marker.exists()


_CRASH = """
import os, sqlite3, sys
conn = sqlite3.connect(sys.argv[1], isolation_level=None)
conn.execute("PRAGMA cache_size=1")
conn.execute("BEGIN")
conn.execute("UPDATE activities SET steps = 7")
os._exit(0)
"""


def test_an_old_cache_left_mid_transaction_is_rolled_back_and_merged_as_committed(install):
    """Attached read-write, SQLite rolls its hot journal back; read-only it cannot.

    The cache outgrows SQLite's smallest page cache, so the write reaches the file.
    """
    first = date(2020, 1, 1)
    rows = [
        fake_activity_db_row(date=(first + timedelta(days=i)).isoformat(), steps=1)
        for i in range(2000)
    ]
    _two_caches(install, rows)
    subprocess.run([sys.executable, "-c", _CRASH, str(install.old)], check=True, timeout=120)
    journal = Path(f"{install.old}-journal")
    assert journal.is_file() and journal.stat().st_size > 0, "no hot journal was left"
    as_left = sqlite3.connect(
        f"file:{quote(os.fsencode(install.old))}?mode=ro&immutable=1", uri=True
    )
    try:
        written = as_left.execute("SELECT count(*) FROM activities WHERE steps = 7").fetchone()[0]
    finally:
        as_left.close()
    assert written, "the uncommitted write never reached the file"

    install.start()

    assert install.marker.exists() and not install.old.exists()
    steps = {d: s for d, s in _days(install.new) if d != _NEW_DAY["date"]}
    assert len(steps) == len(rows) and set(steps.values()) == {1}


@pytest.mark.parametrize("change", ["a-row-added", "rewritten-keeping-its-size-and-mtime"])
def test_an_old_cache_written_after_the_commit_stays_and_the_next_start_adds_the_rest(
    install, capture, monkeypatch, change
):
    """As an older release still running can write it. SQLite's change counter
    moves on a commit that leaves the size and the mtime as they were."""
    _two_caches(install, [fake_activity_db_row(date="2026-01-01", steps=1)])

    def write():
        info = os.stat(install.old)
        conn = sqlite3.connect(install.old)
        if change == "a-row-added":
            db.save_activity(conn, fake_activity_db_row(date="2026-01-02", steps=2))
        else:
            conn.execute("UPDATE activities SET steps = 3 WHERE date = '2026-01-01'")
        conn.commit()
        conn.close()
        if change != "a-row-added":
            assert os.stat(install.old).st_size == info.st_size
            os.utime(install.old, ns=(info.st_atime_ns, info.st_mtime_ns))

    with monkeypatch.context() as patched:
        _then(patched, write)
        install.start()

    assert _logged(capture) == [_CHANGED]
    assert install.old.exists() and not install.marker.exists()

    capture.clear()
    install.start()
    assert _logged(capture) == [_MERGED]
    assert not install.old.exists() and install.marker.exists()
    if change == "a-row-added":
        assert sorted(_days(install.new)) == [
            ("2026-01-01", 1),
            ("2026-01-02", 2),
            ("2026-11-30", 99),
        ]


def _free_pages_damaged(path):
    """Free some pages, then overwrite the freelist's first page numbers.

    Every table still reads; only SQLite's quick check walks the free pages.
    """
    _padded(path)
    conn = sqlite3.connect(path)
    conn.execute("DROP TABLE padding")
    conn.commit()
    page = conn.execute("PRAGMA page_size").fetchone()[0]
    conn.close()
    with open(path, "r+b") as damaged:
        trunk = int.from_bytes(damaged.read(36)[32:36], "big")
        assert trunk, "no page was freed, so there is nothing to damage"
        damaged.seek((trunk - 1) * page + 8)
        damaged.write(b"\xff" * 8)


def test_a_damaged_old_cache_is_left_alone_at_planning_and_at_the_merge(install, capture):
    _two_caches(install, [fake_activity_db_row(date="2026-01-01")])
    plan = install.plan()
    assert [p.status for p in plan.parts] == ["merge"]
    _free_pages_damaged(install.old)

    migrate.apply(plan)
    assert _logged(capture) == [_merge_failure("merging the databases", "MoveAbandoned")]
    assert install.old.exists() and not install.marker.exists()
    assert [(p.status, p.reason) for p in install.plan().parts] == [
        ("unreadable", config.UNREADABLE)
    ]


def test_a_damaged_cache_in_use_is_never_merged_into(install, capture):
    """As a copy cut short where hard links are refused leaves it: its rows read
    back, so only SQLite's quick check sees the damage. Merged into, it would stay
    damaged and the old cache, the only sound copy, would be removed."""
    _two_caches(install, [fake_activity_db_row(date="2026-01-01")])
    _padded(install.new)
    _damage(install.new)
    before = (install.old.read_bytes(), install.new.read_bytes())

    assert [(p.status, p.reason) for p in install.plan().parts] == [("waiting", config.CANNOT_READ)]
    install.start()

    assert _logged(capture) == [
        "left the cache in the previous install's location, because " + config.CANNOT_READ
    ]
    assert (install.old.read_bytes(), install.new.read_bytes()) == before
    assert not install.marker.exists()


def test_a_cache_in_use_damaged_after_planning_is_not_merged_into(install, capture):
    _two_caches(install, [fake_activity_db_row(date="2026-01-01")])
    _padded(install.new)
    plan = install.plan()
    assert [p.status for p in plan.parts] == ["merge"]
    _damage(install.new)

    migrate.apply(plan)

    assert _logged(capture) == [_merge_failure("merging the databases", "DatabaseError")]
    assert install.old.exists() and not install.marker.exists()
    assert _days(install.new) == [("2026-11-30", 99)]


def test_an_old_path_linked_to_the_cache_in_use_is_never_merged_into_itself(install):
    """A move never links the database, but a user can. The link names the cache in
    use, so it counts as absent: SQLite cannot merge a file into itself."""
    _cache(install.new, activities=[fake_activity_db_row(date="2026-11-01")])
    if not _POSIX:
        pytest.skip("a symlink needs a privilege on Windows")
    install.old.symlink_to(install.new)
    assert [(p.name, p.status) for p in install.plan().parts] == [("cache", "done")]


@skip_non_posix
def test_an_old_cache_in_wal_mode_is_left_alone(install):
    """Its writes reach the log first, which the check before the retire would not see."""
    _two_caches(install, [fake_activity_db_row(date="2026-01-01")])
    conn = sqlite3.connect(install.old)
    assert conn.execute("PRAGMA journal_mode=WAL").fetchone()[0] == "wal"
    conn.close()
    assert [(p.status, p.reason) for p in install.plan().parts] == [("refused", config.IN_WAL_MODE)]


# --- The account guard, on every route that reaches a merge -------------------


def _signed_in(install, old_token):
    """The sign-in at its new path, and the old environment's token as given."""
    install.token.parent.mkdir(parents=True)
    install.token.write_text(json.dumps({"refresh_token": "fictional"}))
    (install.token.parent / config.MARKER_NAME).write_text("")
    install.old_token.parent.mkdir(parents=True, exist_ok=True)
    if old_token == "the-move-s-link":
        if not _POSIX:
            pytest.skip("Windows removes the old token rather than linking it")
        install.old_token.symlink_to(install.token)
    elif old_token == "its-own":
        install.old_token.write_text(json.dumps({"refresh_token": "another"}))


@pytest.mark.parametrize("old_token", ["the-move-s-link", "absent", "its-own"])
@pytest.mark.parametrize("route", ["0.12.0-left-it", "refused-then-fixed", "a-failed-move"])
def test_the_account_guard_holds_on_every_route_to_a_merge(
    install, capture, monkeypatch, route, old_token
):
    """Each route leaves the sign-in moved and a cache started at the new path."""
    _cache(install.old, activities=[fake_activity_db_row(date="2026-01-01", steps=1)])
    _signed_in(install, old_token)
    if route == "refused-then-fixed":
        if not _POSIX:
            pytest.skip("Windows has no modes to refuse a cache by")
        os.chmod(install.old.parent, 0o777)
        install.start()
        os.chmod(install.old.parent, 0o755)
    elif route == "a-failed-move":
        with monkeypatch.context() as patched:
            patched.setattr(migrate, "_backup", _raising(OSError("a fictional failure")))
            install.start()
    assert install.old.exists()
    _cache(install.new, activities=[fake_activity_db_row(date="2026-11-01", steps=2)])
    capture.clear()

    install.start()

    if old_token == "its-own":
        assert _logged(capture) == [
            "left the cache in the previous install's location, because " + config.ANOTHER_SIGN_IN
        ]
        assert _days(install.new) == [("2026-11-01", 2)]
        assert install.old.exists() and not install.marker.exists()
    else:
        assert _logged(capture) == [_MERGED]
        assert sorted(_days(install.new)) == [("2026-01-01", 1), ("2026-11-01", 2)]
        assert not install.old.exists() and install.marker.exists()


def _raising(error):
    def raising(*args, **kwargs):
        raise error

    return raising


# --- The same file by two names, and a pipe where a start writes -------------


@skip_non_posix
def test_a_cache_folder_linked_to_the_old_one_is_never_merged_into_itself(install):
    """Neither path is a link, but both name one file, which SQLite cannot merge into
    itself: every start would fail, and doctor would report it."""
    install.new.parent.rmdir()
    install.new.parent.symlink_to(install.old.parent, target_is_directory=True)
    _cache(install.old, activities=[fake_activity_db_row(date="2026-01-01", steps=1)])
    assert [(p.name, p.status) for p in install.plan().parts] == [("cache", "done")]
    install.start()
    assert _days(install.new) == [("2026-01-01", 1)]
    assert install.marker.exists()


def _held_open(target, *args):
    """Run `target` in a thread; whether it was still waiting after ten seconds."""
    runner = threading.Thread(target=target, args=args, daemon=True)
    runner.start()
    runner.join(timeout=10)
    return runner.is_alive()


@skip_non_posix
def test_a_pipe_where_a_start_notes_its_attempt_does_not_hold_the_start(install):
    _two_caches(install, [fake_activity_db_row(date="2026-01-01", steps=1)])
    tried = install.new.parent / config.TRIED_NAME
    os.mkfifo(tried)
    assert not _held_open(install.start), "the start waited on the pipe for a reader"
    assert install.marker.exists() and not install.old.exists()
    assert not os.path.lexists(tried)


@skip_non_posix
def test_a_pipe_at_the_marker_does_not_hold_the_start(install, capture):
    _two_caches(install, [fake_activity_db_row(date="2026-01-01", steps=1)])
    plan = install.plan()
    os.mkfifo(install.marker)
    assert not _held_open(migrate.apply, plan), "the start waited on the pipe for a reader"
    assert _logged(capture) == ["could not record that the cache was dealt with (OSError)", _MERGED]


# --- The old cache's write lock, from its last check to its removal ----------


def _try_write(conn):
    """Commit one row on `conn`; SQLite's message if it refuses, else None."""
    try:
        db.save_activity(conn, fake_activity_db_row(date="2026-01-02", steps=2))
        conn.commit()
    except sqlite3.OperationalError as e:
        conn.rollback()
        return str(e)
    return None


def _one_or_two_caches(install, how):
    _cache(install.old, activities=[fake_activity_db_row(date="2026-01-01", steps=1)])
    if how == "merge":
        _cache(install.new, activities=[_NEW_DAY])


_ANOTHER_PROCESS = """
import sqlite3, sys
conn = sqlite3.connect(sys.argv[1], timeout=0, isolation_level=None)
try:
    conn.execute("BEGIN IMMEDIATE")
    conn.execute("INSERT INTO activities (date, steps) VALUES (?, 2)", (sys.argv[2],))
    conn.execute("COMMIT")
    print("committed")
except sqlite3.OperationalError as e:
    if conn.in_transaction:
        conn.execute("ROLLBACK")
    print(e)
finally:
    conn.close()
"""


def _another_process_writes(path, day="2026-01-02"):
    """Commit a row to the cache at `path` from another process; what SQLite answered.

    SQLite holds off this process's own connections by its own bookkeeping, even
    once a descriptor closed here has dropped the file's locks. Only another
    process shows what the locks hold off.
    """
    done = subprocess.run(
        [sys.executable, "-I", "-c", _ANOTHER_PROCESS, str(path), day],
        capture_output=True,
        text=True,
        timeout=60,
        stdin=subprocess.DEVNULL,
    )
    assert done.returncode == 0, done.stderr
    return done.stdout.strip()


@skip_non_posix
@pytest.mark.parametrize("how", ["merge", "move"])
def test_another_process_cannot_write_the_old_cache_as_it_is_removed(install, monkeypatch, how):
    """Its write lock is held from the last look at its stamp to its removal, so no
    commit lands between them to be removed with it."""
    _one_or_two_caches(install, how)
    answers = []
    real_retire = migrate._retire

    def retire(kind, *args, **kwargs):
        if kind == "db":
            answers.append(_another_process_writes(install.old))
        return real_retire(kind, *args, **kwargs)

    with monkeypatch.context() as patched:
        patched.setattr(migrate, "_retire", retire)
        install.start()

    assert answers == ["database is locked"]
    assert not install.old.exists() and install.marker.exists()


@skip_non_posix
@pytest.mark.parametrize("which", ["old", "new"])
def test_another_process_cannot_write_either_cache_while_they_merge(install, monkeypatch, which):
    """The old cache is read-locked, and the cache in use write-locked, to the commit."""
    _two_caches(install, [fake_activity_db_row(date="2026-01-01", steps=1)])
    answers = []
    real_add_rows = migrate._add_rows

    def add_rows(conn):
        answers.append(_another_process_writes(getattr(install, which), day="2026-01-03"))
        return real_add_rows(conn)

    with monkeypatch.context() as patched:
        patched.setattr(migrate, "_add_rows", add_rows)
        install.start()

    assert answers == ["database is locked"]
    assert install.marker.exists() and not install.old.exists()
    assert "2026-01-03" not in [d for d, _ in _days(install.new)]


@skip_non_posix
@pytest.mark.parametrize("destination", ["absent", "an-empty-cache"])
def test_another_process_cannot_write_the_old_cache_while_it_is_copied(
    install, monkeypatch, destination
):
    """Its read lock is held from its quick check through the copy, so the copy is
    one committed state of it."""
    _cache(install.old, activities=[fake_activity_db_row(date="2026-01-01", steps=1)])
    if destination == "an-empty-cache":
        db.get_db(install.new).close()
    answers = []
    real_copy = migrate._copy_database

    def copy(reader, target):
        answers.append(_another_process_writes(install.old))
        return real_copy(reader, target)

    with monkeypatch.context() as patched:
        patched.setattr(migrate, "_copy_database", copy)
        install.start()

    assert answers == ["database is locked"]
    assert _days(install.new) == [("2026-01-01", 1)]
    assert not install.old.exists() and install.marker.exists()


@skip_non_posix
@pytest.mark.parametrize("how", ["merge", "move"])
def test_a_writer_that_had_the_old_cache_open_is_refused_once_it_is_gone(install, how):
    """SQLite sees the file was removed, so the write cannot vanish with it."""
    _one_or_two_caches(install, how)
    writer = sqlite3.connect(install.old, timeout=0)
    try:
        writer.execute("SELECT count(*) FROM activities").fetchone()
        install.start()
        assert not install.old.exists()
        assert _try_write(writer) == "attempt to write a readonly database"
    finally:
        writer.close()


@skip_non_posix
@pytest.mark.parametrize("swap", ["another-file", "a-link-to-it"])
def test_an_old_cache_path_swapped_as_it_is_locked_for_removal_is_left_alone(
    install, tmp_path, capture, monkeypatch, swap
):
    """The stamp is read through a descriptor opened before the lock, so the path is
    looked at too, with lstat: another file or a link there reads as a change."""
    _one_or_two_caches(install, "merge")
    moved = tmp_path / "moved.db"

    def swap_it():
        os.replace(install.old, moved)
        if swap == "a-link-to-it":
            install.old.symlink_to(moved)
        else:
            _cache(install.old, activities=[fake_activity_db_row(date="2026-12-01", steps=7)])

    with monkeypatch.context() as patched:
        _on_the_lock_for_removal(install, patched, "merge", swap_it)
        install.start()

    assert _logged(capture) == [_CHANGED]
    assert os.path.lexists(install.old) and moved.exists()
    assert not install.marker.exists()


def _on_the_lock_for_removal(install, monkeypatch, how, act):
    """Call `act` as the connection that locks the old cache for its removal is opened.

    A move opens the old cache once before, to copy it; a merge attaches it instead.
    """
    old = f"file:{quote(os.fsencode(install.old))}?mode=rw"
    real_connect = sqlite3.connect
    opened = []

    def connect(database, *args, **kwargs):
        if database == old:
            opened.append(database)
            if len(opened) == (1 if how == "merge" else 2):
                act()
        return real_connect(database, *args, **kwargs)

    monkeypatch.setattr(sqlite3, "connect", connect)


@skip_non_posix
@pytest.mark.parametrize("how", ["merge", "move"])
def test_a_write_just_before_the_old_cache_is_locked_for_removal_keeps_it(
    install, capture, monkeypatch, how
):
    """Its stamp is read again under the lock, so a commit just before it is seen."""
    _one_or_two_caches(install, how)

    def write():
        other = sqlite3.connect(install.old)
        db.save_activity(other, fake_activity_db_row(date="2026-01-02", steps=2))
        other.commit()
        other.close()

    with monkeypatch.context() as patched:
        _on_the_lock_for_removal(install, patched, how, write)
        install.start()

    if how == "merge":
        assert _logged(capture) == [_CHANGED]
    else:
        assert _logged(capture) == [
            "could not move the cache from the previous install's location (checking the "
            "database: MoveAbandoned); it stays there and the next start tries again"
        ]
    assert len(_rows(install.old, "activities")) == 2
    assert not install.marker.exists()


_HOLDER = """
import sqlite3, sys
conn = sqlite3.connect(sys.argv[1], isolation_level=None)
conn.execute("BEGIN IMMEDIATE")
print("held", flush=True)
sys.stdin.read()
conn.close()
"""


@skip_non_posix
@pytest.mark.parametrize("how", ["merge", "move"])
def test_an_old_cache_another_process_holds_at_its_removal_stays_for_the_next_start(
    install, capture, monkeypatch, how
):
    """Removed while another process held its write lock, it would take that write with it.

    The holder's lock leaves reads alone, so only the lock for the removal waits on it.
    """
    _one_or_two_caches(install, how)
    monkeypatch.setattr(migrate, "_BUSY_SECONDS", 0.2)
    holder = subprocess.Popen(
        [sys.executable, "-I", "-c", _HOLDER, str(install.old)],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
    )
    try:
        assert holder.stdout.readline().strip() == "held"
        install.start()
    finally:
        holder.stdin.close()
        holder.wait(timeout=30)

    if how == "merge":
        assert _logged(capture) == [
            "merged the cache from the previous install's location, but could not lock it to "
            "remove it (OperationalError); it stays there and the next start tries again"
        ]
    else:
        assert _logged(capture) == [
            "could not move the cache from the previous install's location (checking the "
            "database: OperationalError); it stays there and the next start tries again"
        ]
    assert install.old.exists() and not install.marker.exists()
    install.start()
    assert not install.old.exists() and install.marker.exists()


@skip_non_posix
@pytest.mark.skipif(_POSIX and os.geteuid() == 0, reason="root ignores modes")
@pytest.mark.parametrize("how", ["merge", "move"])
def test_an_old_cache_nobody_can_write_is_still_brought_across_and_removed(install, capture, how):
    """SQLite takes the lock for its removal on a read-only file, as it checks only at a write."""
    _one_or_two_caches(install, how)
    os.chmod(install.old, 0o444)
    install.start()
    assert not install.old.exists() and install.marker.exists()
    assert _logged(capture) == [
        _MERGED
        if how == "merge"
        else "moved the cache from the previous install's location to ~/.local/share/withings-mcp"
    ]


# --- A cache in use that lacks what the old one holds -------------------------


def _new_cache_lacking(install, lacking):
    conn = sqlite3.connect(install.new)
    if lacking == "a-table":
        conn.executescript(db.SCHEMA)
        conn.execute("DROP TABLE workouts")
    else:
        schema = db.SCHEMA.replace("    steps INTEGER,\n", "")
        assert schema != db.SCHEMA, "the steps column is no longer where this test removes it"
        conn.executescript(schema)
    conn.execute("INSERT INTO activities (date) VALUES ('2026-11-01')")
    conn.commit()
    conn.close()


@pytest.mark.parametrize("lacking", ["a-table", "a-column"])
def test_a_cache_in_use_lacking_a_table_or_a_column_the_old_one_has_is_not_merged_into(
    install, capture, lacking
):
    """Merged, what the old cache holds there would be removed with it. A table this
    release keeps comes back the next time the cache is opened; a column never does."""
    _cache(
        install.old,
        activities=[fake_activity_db_row(date="2026-01-01", steps=1)],
        workouts=[fake_workout_db_row()],
    )
    _new_cache_lacking(install, lacking)
    before = (install.old.read_bytes(), install.new.read_bytes())
    assert [(p.status, p.reason) for p in install.plan().parts] == [
        ("waiting", config.CANNOT_MERGE)
    ]

    install.start()

    assert _logged(capture) == [
        "left the cache in the previous install's location, because " + config.CANNOT_MERGE
    ]
    assert (install.old.read_bytes(), install.new.read_bytes()) == before
    assert not install.marker.exists()
    assert not (install.new.parent / config.TRIED_NAME).exists(), "doctor would read a failure"
    if lacking == "a-table":
        db.get_db(install.new).close()
        install.start()
        assert len(_rows(install.new, "workouts")) == 1
        assert not install.old.exists() and install.marker.exists()


def test_a_pair_that_cannot_be_read_together_is_left_to_the_merge_to_judge(install):
    """The planner's look is read-only and may fail; the merge checks again under its lock."""
    _cache(install.old, activities=[fake_activity_db_row(date="2026-01-01", steps=1)])
    install.new.write_bytes(b"this is not a database")
    assert config._lacks(install.new, install.old) is False


def test_a_cache_in_use_that_lost_a_table_after_planning_is_not_merged_into(install, capture):
    _cache(
        install.old,
        activities=[fake_activity_db_row(date="2026-01-01", steps=1)],
        workouts=[fake_workout_db_row()],
    )
    _cache(install.new, activities=[_NEW_DAY])
    plan = install.plan()
    assert [p.status for p in plan.parts] == ["merge"]
    conn = sqlite3.connect(install.new)
    conn.execute("DROP TABLE workouts")
    conn.commit()
    conn.close()

    migrate.apply(plan)

    assert _logged(capture) == [_merge_failure("merging the databases", "MoveAbandoned")]
    assert install.old.exists() and not install.marker.exists()
    assert _days(install.new) == [("2026-11-30", 99)]
