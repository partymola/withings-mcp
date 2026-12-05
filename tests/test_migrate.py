"""Moving a previous install's files, and what is true at every step of it.

In process, plans are made from trees fabricated under tmp_path; the autouse
`tripwire` fixture fails any mover call that leaves pytest's temp dir. The
real start-up path runs in a child process importing a copy of the package
from a fake installed tree.
"""

import contextlib
import errno
import json
import os
import sqlite3
import stat
import subprocess
import sys
import tempfile
import threading
import time
import types
from pathlib import Path
from urllib.parse import quote

import pytest

from tests.layouts import fake_env, install_copy, purelib, run_child
from withings_mcp import config, db, migrate

_POSIX = sys.platform != "win32"
_UID = os.getuid() if _POSIX else None
skip_non_posix = pytest.mark.skipif(not _POSIX, reason="POSIX modes and links")
skip_as_root = pytest.mark.skipif(_POSIX and os.geteuid() == 0, reason="root ignores modes")

_CLIENT = '{"client_id": "fictional-id", "client_secret": "fictional-secret"}'
_TOKEN = json.dumps(
    {
        "access_token": "fictional-access",
        "refresh_token": "fictional-refresh",
        "expires_at": time.time() + 30 * 86400,
    }
)
_ROW = "a fictional cached row"
_EXPECTED = {"db": [_ROW], "client": _CLIENT, "token": _TOKEN}
_PARTS = {"cache": ("db",), "sign-in": ("client", "token")}
_LINK_UNSUPPORTED = OSError(errno.EPERM, "hard links are not supported here")
_ROUTES = pytest.mark.parametrize("route", ["link", "copy"], ids=["hard-link", "no-hard-links"])


def _make_db(path):
    conn = sqlite3.connect(path)
    conn.execute("CREATE TABLE t (v TEXT)")
    conn.execute("INSERT INTO t VALUES (?)", (_ROW,))
    conn.commit()
    conn.close()


def _old_files(module_file):
    root = Path(module_file).resolve().parent.parent.parent
    return {
        "db": root / "withings.db",
        "client": root / "config" / "withings_client.json",
        "token": root / "config" / "withings_tokens.json",
    }


def _new_files(home):
    return {
        "db": home / ".local" / "share" / "withings-mcp" / "withings.db",
        "client": home / ".config" / "withings-mcp" / "withings_client.json",
        "token": home / ".config" / "withings-mcp" / "withings_tokens.json",
    }


def _plant(module_file, names=("db", "client", "token")):
    old = _old_files(module_file)
    old["client"].parent.mkdir(parents=True, exist_ok=True)
    if "db" in names:
        _make_db(old["db"])
    if "client" in names:
        old["client"].write_text(_CLIENT)
    if "token" in names:
        old["token"].write_text(_TOKEN)
    return old


def _read(name, path):
    if name != "db":
        return Path(path).read_text()
    if not os.path.isfile(path):
        raise FileNotFoundError(path)
    conn = sqlite3.connect(f"file:{quote(os.fsencode(path))}?mode=ro", uri=True)
    try:
        return [row[0] for row in conn.execute("SELECT v FROM t")]
    finally:
        conn.close()


def _complete(files, names=("db", "client", "token")):
    try:
        return all(_read(name, files[name]) == _EXPECTED[name] for name in names)
    except (OSError, sqlite3.Error):
        return False


def _plan(module_file, home, uid=_UID):
    return config.plan_migration(module_file, config.resolve_layout(module_file, home, {}), uid)


def _start(module_file, home, uid=_UID):
    """What a start does, the lock included. Returns the last plan made."""
    plans = []

    def planner():
        plans.append(_plan(module_file, home, uid))
        return plans[-1]

    migrate.move(planner)
    return plans[-1]


@contextlib.contextmanager
def _lock_held(folder):
    """Hold the move lock in `folder` through a descriptor of the test's own."""
    folder.mkdir(parents=True, exist_ok=True)
    fd = os.open(folder / ".move.lock", os.O_RDWR | os.O_CREAT, 0o600)
    try:
        if sys.platform == "win32":
            import msvcrt

            msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
            try:
                yield
            finally:
                msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
        else:
            import fcntl

            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            yield
    finally:
        os.close(fd)


def _tree(*roots):
    """Every path under the roots with its kind, mode and contents."""
    found = {}
    for root in roots:
        for path in sorted(Path(root).rglob("*")):
            info = os.lstat(path)
            if stat.S_ISLNK(info.st_mode):
                found[path] = ("link", os.readlink(path))
            elif stat.S_ISDIR(info.st_mode):
                found[path] = ("dir", stat.S_IMODE(info.st_mode))
            else:
                found[path] = ("file", stat.S_IMODE(info.st_mode), path.read_bytes())
    return found


def _logged(caplog):
    return [r.getMessage() for r in caplog.records]


def _raises(error):
    def raising(*args, **kwargs):
        raise error

    return raising


def _temporary_names(folder):
    """The hidden names a move gives its copies before placing them."""
    return [p.name for p in Path(folder).iterdir() if p.name.startswith(".withings")]


def _failure(part, step, error):
    return (
        f"could not move the {part} from the previous install's location ({step}: {error}); "
        "it stays there and the next start tries again"
    )


_MOVED_BOTH = (
    "moved the cache and the sign-in from the previous install's location to "
    "~/.local/share/withings-mcp and ~/.config/withings-mcp"
)
_MOVED_CACHE = "moved the cache from the previous install's location to ~/.local/share/withings-mcp"
_MOVED_SIGN_IN = "moved the sign-in from the previous install's location to ~/.config/withings-mcp"
_PLACED_NOTHING = (
    "did not move the {part} from the previous install's location, because something else put "
    "files at its new location meanwhile; the next start looks again"
)


@pytest.fixture
def home(tmp_path):
    path = tmp_path / "home"
    path.mkdir()
    return path


@pytest.fixture
def env(tmp_path):
    return fake_env(tmp_path / "env")


@pytest.fixture
def capture(caplog):
    caplog.set_level("INFO", logger="withings_mcp.migrate")
    return caplog


# --- Outcome ---------------------------------------------------------------


def test_a_first_start_moves_the_whole_set_and_leaves_nothing_else(env, home):
    old = _plant(env)
    _start(env, home)

    new = _new_files(home)
    assert _complete(new)
    assert not os.path.lexists(old["db"])
    assert {p.name for p in new["token"].parent.iterdir()} == {
        "withings_client.json",
        "withings_tokens.json",
        ".migrated",
        ".move.lock",
    }
    in_data_folder = {p.name for p in new["db"].parent.iterdir()}
    assert in_data_folder == {"withings.db", ".migrated", ".move.lock"}
    left = {"withings_client.json", "withings_tokens.json"} if _POSIX else set()
    assert {p.name for p in old["token"].parent.iterdir()} == left


# --- One start moves at a time ---------------------------------------------------


@pytest.mark.parametrize("folder", ["db", "token"], ids=["cache-folder", "sign-in-folder"])
def test_a_start_while_another_holds_the_lock_moves_nothing(env, home, folder):
    old = _plant(env)
    new = _new_files(home)
    with _lock_held(new[folder].parent):
        _start(env, home)
        assert _complete(old)
        assert not any(path.exists() for path in new.values())
    _start(env, home)
    assert _complete(new)


_HOLD = """
import os, sys
fd = os.open(sys.argv[1], os.O_RDWR | os.O_CREAT, 0o600)
if sys.platform == "win32":
    import msvcrt
    msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
else:
    import fcntl
    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
print("held", flush=True)
sys.stdin.read()
"""


def test_a_start_while_another_process_holds_the_lock_returns_at_once(env, home):
    old = _plant(env)
    folder = _new_files(home)["db"].parent
    folder.mkdir(parents=True)
    holder = subprocess.Popen(
        [sys.executable, "-c", _HOLD, str(folder / ".move.lock")],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
    )
    try:
        assert holder.stdout.readline().strip() == "held"
        mover = threading.Thread(target=_start, args=(env, home), daemon=True)
        mover.start()
        mover.join(timeout=30)
        assert not mover.is_alive(), "the start waited for the lock"
        assert _complete(old)
    finally:
        holder.stdin.close()
        holder.wait(timeout=30)
    _start(env, home)
    assert _complete(_new_files(home))


def test_a_start_while_another_is_moving_plans_once_and_never_under_the_lock(env, home, tripwire):
    """So it can neither mark a part from the other's copies nor replace a cache twice."""
    _plant(env)
    new = _new_files(home)
    second = []

    def planner():
        second.append(_plan(env, home))
        return second[-1]

    def meanwhile(index, name, args, kwargs):
        if name == "link" and Path(args[1]) == new["token"]:
            tripwire.after = None
            migrate.move(planner)

    tripwire.after = meanwhile
    _start(env, home)
    tripwire.after = None

    assert len(second) == 1, "the second start planned while the first held the lock"
    assert _complete(new)


def test_the_plan_applied_is_the_one_made_under_the_lock(env, home, capture):
    """Another start finished between the first look and the lock, so nothing is left to do."""
    _plant(env)
    plans = []

    def planner():
        plan = _plan(env, home)
        if not plans:
            migrate.apply(plan)
            capture.clear()
        plans.append(plan)
        return plan

    migrate.move(planner)

    assert len(plans) == 2 and plans[1] is None
    assert _logged(capture) == []
    assert _complete(_new_files(home))


def test_a_part_that_appears_under_the_lock_waits_for_the_next_start(env, home):
    """Its folder's lock was never taken, so this start leaves it alone."""
    _plant(env)
    new = _new_files(home)
    marker = new["token"].parent / ".migrated"
    marker.parent.mkdir(parents=True)
    marker.write_text("")
    calls = []

    def planner():
        plan = _plan(env, home)
        if not calls:
            marker.unlink()
        calls.append(plan)
        return plan

    migrate.move(planner)

    assert [p.name for p in calls[1].parts] == ["cache", "sign-in"]
    assert _complete(new, _PARTS["cache"])
    assert not new["token"].exists()
    _start(env, home)
    assert _complete(new)


_LOCK_FAILED = (
    "could not take the lock to move files from the previous install's location (OSError); "
    "the next start tries again"
)
_NO_LOCKS_HERE = (
    "this filesystem cannot lock files, so the files from the previous install's location "
    "are moved without the lock"
)


@pytest.mark.parametrize(
    "error, moved",
    [
        (errno.ENOLCK, True),
        (errno.ENOSYS, True),
        (getattr(errno, "EOPNOTSUPP", errno.ENOSYS), True),
        (getattr(errno, "ENOTSUP", errno.ENOSYS), True),
        (errno.EIO, False),
    ],
    ids=["ENOLCK", "ENOSYS", "EOPNOTSUPP", "ENOTSUP", "EIO"],
)
def test_a_filesystem_that_cannot_lock_still_lets_the_move_happen(
    env, home, capture, monkeypatch, error, moved
):
    """Some network and FUSE home folders refuse every lock; any other error stops the move."""
    old = _plant(env)

    def flock(fd, operation):
        raise OSError(error, "refused")

    monkeypatch.setattr(migrate, "fcntl", types.SimpleNamespace(flock=flock, LOCK_EX=2, LOCK_NB=4))
    _start(env, home)

    if moved:
        assert _logged(capture) == [_NO_LOCKS_HERE, _MOVED_BOTH]
        assert _complete(_new_files(home))
    else:
        assert _logged(capture) == [_LOCK_FAILED]
        assert _complete(old)


@skip_non_posix
def test_a_lock_path_that_is_a_link_is_not_followed(env, home, tmp_path, capture):
    old = _plant(env, ("client", "token"))
    folder = _new_files(home)["token"].parent
    folder.mkdir(parents=True)
    elsewhere = tmp_path / "elsewhere"
    (folder / ".move.lock").symlink_to(elsewhere)

    _start(env, home)

    assert not elsewhere.exists()
    assert _logged(capture) == [_LOCK_FAILED]
    assert _complete(old, _PARTS["sign-in"])


def test_a_sync_turned_away_by_the_lock_does_not_strand_the_old_cache(env, home):
    """Without a token it creates the cache and logs its failure there, which is not data."""
    old = _plant(env)
    new = _new_files(home)
    with _lock_held(new["db"].parent):
        _start(env, home)
        conn = db.get_db(new["db"])
        db.log_sync(conn, "body", "auth_error", notes="no token")
        conn.close()

    _start(env, home)

    assert _complete(new)
    assert not os.path.lexists(old["db"])
    conn = sqlite3.connect(new["db"])
    try:
        tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master")}
    finally:
        conn.close()
    assert "sync_log" not in tables, "the failed attempt was kept"


@pytest.mark.parametrize(
    "fell_back, named, variable",
    [
        ("config", "~/.config/withings-mcp", "WITHINGS_MCP_CONFIG_DIR"),
        ("db", "~/.local/share/withings-mcp", "WITHINGS_MCP_DB_PATH"),
    ],
    ids=["config-folder", "data-folder"],
)
def test_the_fallback_line_names_only_the_folder_that_fell_back(
    capture, monkeypatch, fell_back, named, variable
):
    monkeypatch.setattr(config, "FELL_BACK", True)
    monkeypatch.setattr(config, "CONFIG_DIR_FELL_BACK", fell_back == "config")
    monkeypatch.setattr(config, "DB_PATH_FELL_BACK", fell_back == "db")
    monkeypatch.setattr(config, "pending_migration", lambda: None)
    migrate.run()
    assert _logged(capture) == [
        f"could not use {named}, so the old location in this environment is used this time; "
        f"set {variable} to choose another"
    ]


def test_a_deleted_token_is_not_brought_back_from_an_older_uv_environment(tmp_path):
    cache = tmp_path / "uv-cache"
    (cache / "archive-v0").mkdir(parents=True)
    (cache / "CACHEDIR.TAG").write_text("Signature: 8a477f597d28d172789f06886806bc55\n")
    running = fake_env(cache / "archive-v0" / "running")
    _plant(fake_env(cache / "archive-v0" / "newer"))
    older = _plant(fake_env(cache / "archive-v0" / "older"))
    for path in older.values():
        os.utime(path, (1_000, 1_000))
    home = tmp_path / "home"
    home.mkdir()
    new = _new_files(home)

    _start(running, home)
    assert _complete(new)
    new["token"].unlink()

    assert _start(running, home) is None
    assert not new["token"].exists()
    assert not older["token"].is_symlink() and older["token"].read_text() == _TOKEN


@skip_non_posix
def test_the_old_client_and_token_paths_become_links_to_the_new_files(env, home):
    old = _plant(env)
    _start(env, home)
    for name in ("client", "token"):
        assert old[name].is_symlink()
        assert old[name].resolve() == _new_files(home)[name].resolve()


@skip_non_posix
def test_an_older_release_still_finds_its_client_file_after_the_move(env, home):
    """Every release's credential gate checks that the client file exists."""
    old = _plant(env)
    _start(env, home)
    assert old["client"].exists() and old["client"].read_text() == _CLIENT


@pytest.mark.skipif(_POSIX, reason="Windows removes the old files instead")
def test_on_windows_the_old_files_are_removed(env, home):
    old = _plant(env)
    _start(env, home)
    assert not any(os.path.lexists(path) for path in old.values())


def test_a_second_start_changes_nothing_and_a_deleted_file_is_not_brought_back(env, home, tmp_path):
    _plant(env)
    _start(env, home)
    after_first = _tree(tmp_path)

    assert _start(env, home) is None
    assert _tree(tmp_path) == after_first

    _new_files(home)["token"].unlink()
    assert _start(env, home) is None
    assert not _new_files(home)["token"].exists()


# --- Each part on its own ---------------------------------------------------


def test_a_database_sqlite_cannot_read_is_left_alone_at_every_start_and_the_sign_in_moves(
    env, home, capture
):
    old = _plant(env, ("client", "token"))
    old["db"].write_bytes(b"this is not a database")
    left = (
        "left the cache in the previous install's location, because SQLite could not read it "
        "or found it damaged"
    )
    _start(env, home)

    assert _logged(capture) == [left, _MOVED_SIGN_IN]
    assert old["db"].read_bytes() == b"this is not a database"
    assert not _new_files(home)["db"].parent.exists()
    assert _complete(_new_files(home), _PARTS["sign-in"])

    capture.clear()
    _start(env, home)
    assert _logged(capture) == [left]


def test_a_cache_that_failed_once_still_arrives_after_the_new_one_was_created(
    env, home, monkeypatch
):
    old = _plant(env)
    with monkeypatch.context() as patched:
        patched.setattr(migrate, "_backup", _raises(OSError(errno.EIO, "transient")))
        _start(env, home)
    assert _complete(_new_files(home), _PARTS["sign-in"])

    db.get_db(_new_files(home)["db"]).close()
    _start(env, home)

    assert _read("db", _new_files(home)["db"]) == [_ROW]
    assert not os.path.lexists(old["db"])


def test_a_cache_that_got_data_after_planning_is_not_replaced(env, home, capture):
    old = _plant(env, ("db",))
    db.get_db(_new_files(home)["db"]).close()
    plan = _plan(env, home)
    assert plan.parts[0].replaces
    conn = sqlite3.connect(_new_files(home)["db"])
    conn.execute("INSERT INTO activities (date) VALUES ('a fictional day')")
    conn.commit()
    conn.close()

    migrate.apply(plan)

    assert _logged(capture) == [_failure("cache", "copying the database", "MoveAbandoned")]
    assert _read("db", old["db"]) == [_ROW]
    conn = sqlite3.connect(_new_files(home)["db"])
    assert conn.execute("SELECT count(*) FROM activities").fetchone()[0] == 1
    conn.close()


def test_a_write_to_the_empty_cache_during_its_check_is_kept_and_the_part_waits(
    env, home, capture, monkeypatch, tripwire
):
    """The check takes the write lock, so it waits for the writer and then sees its row."""
    old = _plant(env, ("db",))
    new = _new_files(home)["db"]
    db.get_db(new).close()
    monkeypatch.setattr(migrate, "_BUSY_SECONDS", 3)
    writer = sqlite3.connect(new, isolation_level=None, check_same_thread=False)
    writer.execute("BEGIN")
    writer.execute("INSERT INTO activities (date) VALUES ('a fictional day')")
    target = f"file:{quote(os.fsencode(os.path.realpath(new)))}?mode=rw"
    timeouts, commits = [], []

    def commit_soon(index, name, args, kwargs):
        if name == "connect" and str(args[0]).endswith("?mode=rw"):
            timeouts.append(kwargs.get("timeout"))
            if args[0] == target:
                commits.append(threading.Timer(0.3, writer.execute, ("COMMIT",)))
                commits[-1].start()

    tripwire.after = commit_soon
    try:
        _start(env, home)
    finally:
        tripwire.after = None
        for commit in commits:
            commit.join()
        writer.close()

    assert commits, "the destination was never opened, so this proves nothing"
    assert timeouts == [3, 3], "a database was opened without the move's own busy timeout"
    assert _logged(capture) == [_failure("cache", "copying the database", "MoveAbandoned")]
    conn = sqlite3.connect(new)
    assert conn.execute("SELECT count(*) FROM activities").fetchone()[0] == 1
    conn.close()
    assert _read("db", old["db"]) == [_ROW]
    # Nor is it merged into: the cache lacks the old database's table.
    assert [(p.status, p.reason) for p in _plan(env, home).parts] == [
        ("waiting", config.CANNOT_MERGE)
    ]


@pytest.mark.parametrize("destination", ["absent", "empty"])
def test_an_uncontended_copy_is_never_given_up(env, home, monkeypatch, destination):
    """The deadline is for a database that stays busy, not for one that is only slow."""
    _plant(env, ("db",))
    new = _new_files(home)["db"]
    if destination == "empty":
        db.get_db(new).close()
    monkeypatch.setattr(migrate, "_BUSY_SECONDS", 0)
    _start(env, home)
    assert _read("db", new) == [_ROW]


def test_an_empty_cache_a_reader_holds_is_left_for_the_next_start_without_hanging(
    env, home, capture, monkeypatch
):
    """A reader already holding the destination makes releasing the check's lock fail.

    The part waits for the next start, before any copy is tried.
    """
    old = _plant(env, ("db",))
    new = _new_files(home)["db"]
    db.get_db(new).close()
    monkeypatch.setattr(migrate, "_BUSY_SECONDS", 0.2)
    reader = sqlite3.connect(new, isolation_level=None)
    reader.execute("BEGIN")
    reader.execute("SELECT count(*) FROM sync_log").fetchone()
    try:
        mover = threading.Thread(target=_start, args=(env, home), daemon=True)
        mover.start()
        mover.join(timeout=30)
        assert not mover.is_alive(), "the move hung on a destination a reader holds"
    finally:
        reader.execute("ROLLBACK")
        reader.close()

    assert _logged(capture) == [_failure("cache", "copying the database", "OperationalError")]
    assert _read("db", old["db"]) == [_ROW]
    _start(env, home)
    assert _read("db", new) == [_ROW]


def test_a_reader_arriving_just_before_the_fill_does_not_hang_the_start(
    env, home, capture, monkeypatch
):
    """Between the destination's emptiness check and the copy, its lock is released."""
    old = _plant(env, ("db",))
    new = _new_files(home)["db"]
    db.get_db(new).close()
    monkeypatch.setattr(migrate, "_BUSY_SECONDS", 0.2)
    readers = []

    class ReaderArrivesAfterTheCheck(sqlite3.Connection):
        def execute(self, sql, *args):
            result = super().execute(sql, *args)
            if sql == "COMMIT":
                reader = sqlite3.connect(new, isolation_level=None, check_same_thread=False)
                reader.execute("BEGIN")
                reader.execute("SELECT count(*) FROM sync_log").fetchone()
                readers.append(reader)
            return result

    real_connect = sqlite3.connect

    def connect(database, *args, **kwargs):
        if str(database).startswith("file:") and "withings-mcp" in str(database):
            kwargs["factory"] = ReaderArrivesAfterTheCheck
        return real_connect(database, *args, **kwargs)

    with monkeypatch.context() as patched:
        patched.setattr(sqlite3, "connect", connect)
        try:
            mover = threading.Thread(target=_start, args=(env, home), daemon=True)
            mover.start()
            mover.join(timeout=30)
            assert not mover.is_alive(), "the copy waited on the destination's reader without limit"
        finally:
            for reader in readers:
                reader.execute("ROLLBACK")
                reader.close()

    assert readers, "the reader never arrived, so this proves nothing"
    assert _logged(capture) == [_failure("cache", "copying the database", "TimeoutError")]
    assert _read("db", old["db"]) == [_ROW]
    _start(env, home)
    assert _read("db", new) == [_ROW]


@pytest.mark.parametrize(
    "when, error",
    [
        ("after-planning", "FileNotFoundError"),
        ("after-the-check", "OperationalError"),
        ("after-sqlite-opened-it", "FileNotFoundError"),
        ("just-before-the-fill", "OperationalError"),
        ("just-after-the-copy", "FileNotFoundError"),
    ],
)
def test_an_empty_cache_that_vanishes_is_not_created_again_nor_filled_unseen(
    env, home, capture, tripwire, monkeypatch, when, error
):
    """SQLite would create it with the umask's mode, or fill a file nothing can read.

    Removed after the checks and before the copy, it is refused by SQLite
    itself, which will not write a database that has been removed. Once the
    copy is made, the cache path is looked at again.
    """
    old = _plant(env, ("db",))
    new = _new_files(home)["db"]
    db.get_db(new).close()
    plan = _plan(env, home)
    real = os.path.realpath(new)
    uri = f"file:{quote(os.fsencode(real))}?mode=rw"

    def vanish_after(call):
        def hook(index, name, args, kwargs):
            if name == call and (call == "fchmod" or str(args[0]) in (str(new), real, uri)):
                tripwire.after = None
                new.unlink()

        return hook

    if when == "after-planning":
        new.unlink()
    elif not _POSIX:
        pytest.skip("Windows refuses to delete a file the move holds open")
    elif when == "after-the-check":
        tripwire.after = vanish_after("open")
    elif when == "after-sqlite-opened-it":
        tripwire.after = vanish_after("connect")
    elif when == "just-before-the-fill":
        tripwire.after = vanish_after("fchmod")
    else:
        copy_database = migrate._copy_database

        def copy_then_vanish(reader, target):
            copy_database(reader, target)
            new.unlink()

        monkeypatch.setattr(migrate, "_copy_database", copy_then_vanish)

    migrate.apply(plan)
    tripwire.after = None

    assert _logged(capture) == [_failure("cache", "copying the database", error)]
    assert not new.exists()
    assert _read("db", old["db"]) == [_ROW]


@skip_non_posix
def test_a_start_with_only_a_refused_part_still_says_why(env, home, capture):
    old = _plant(env, ("client", "token"))
    os.chmod(old["client"].parent, 0o777)
    _start(env, home)
    assert _logged(capture) == _REFUSED_SIGN_IN_THEN_MOVED_CACHE[:1]


def test_a_database_that_vanishes_after_planning_is_not_created(env, home, capture):
    old = _plant(env)
    plan = _plan(env, home)
    old["db"].unlink()
    migrate.apply(plan)
    assert _logged(capture) == [
        _failure("cache", "copying the database", "FileNotFoundError"),
        _MOVED_SIGN_IN,
    ]
    assert not old["db"].exists()
    assert not _new_files(home)["db"].exists()


def test_a_locked_database_is_left_for_the_next_start_without_hanging(
    env, home, capture, monkeypatch, tripwire
):
    old = _plant(env)
    monkeypatch.setattr(migrate, "_BUSY_SECONDS", 0.2)
    timeouts = []

    def record(index, name, args, kwargs):
        if name == "connect" and "mode=rw" in str(args[0]):
            timeouts.append(kwargs.get("timeout"))

    tripwire.after = record
    holder = sqlite3.connect(old["db"], isolation_level=None)
    holder.execute("BEGIN EXCLUSIVE")
    try:
        mover = threading.Thread(target=_start, args=(env, home), daemon=True)
        mover.start()
        mover.join(timeout=30)
        assert not mover.is_alive(), "the move hung on a locked database"
    finally:
        holder.execute("ROLLBACK")
        holder.close()
        tripwire.after = None

    assert timeouts == [0.2], "the move did not wait for its own busy timeout"
    assert _logged(capture) == [
        _failure("cache", "copying the database", "OperationalError"),
        _MOVED_SIGN_IN,
    ]
    assert _read("db", old["db"]) == [_ROW]
    assert not _new_files(home)["db"].exists()


_ANOTHER_WRITER = """
import sqlite3, sys
conn = sqlite3.connect(sys.argv[1], timeout=0, isolation_level=None)
try:
    conn.execute("BEGIN IMMEDIATE")
    conn.execute("INSERT INTO t VALUES ('a row another process wrote')")
    conn.execute("COMMIT")
    print("committed")
except sqlite3.OperationalError as e:
    if conn.in_transaction:
        conn.execute("ROLLBACK")
    print(e)
finally:
    conn.close()
"""


@skip_non_posix
def test_the_database_read_lock_is_held_from_before_the_copy_starts(env, home, tripwire):
    """Taken late, the lock lets a writer in between, and `backup()` then waits on it.

    The writer is another process: SQLite holds off this process's own
    connections by its own bookkeeping, even once the file's locks are gone.
    """
    old = _plant(env, ("db",))
    answers = []

    def try_a_writer(index, name, args, kwargs):
        if name == "connect" and not str(args[0]).startswith("file:"):
            done = subprocess.run(
                [sys.executable, "-I", "-c", _ANOTHER_WRITER, str(old["db"])],
                capture_output=True,
                text=True,
                timeout=60,
                stdin=subprocess.DEVNULL,
            )
            answers.append(done.stdout.strip() or done.stderr)

    tripwire.after = try_a_writer
    _start(env, home)
    tripwire.after = None

    assert answers == ["database is locked"]
    assert _read("db", _new_files(home)["db"]) == [_ROW]


def test_a_part_with_nothing_to_move_is_marked_on_start(env, home):
    new = _new_files(home)
    new["token"].parent.mkdir(parents=True)
    new["token"].write_text(_TOKEN)
    _start(env, home)
    assert (new["token"].parent / ".migrated").exists()


def test_a_part_that_placed_nothing_leaves_no_marker_and_says_so(env, home, capture):
    """Something other than this start put the files there since it planned.

    `doctor` sends the user to the server's log for why, so the log says it.
    """
    _plant(env, ("client", "token"))
    plan = _plan(env, home)
    new = _new_files(home)
    new["token"].parent.mkdir(parents=True)
    for name in ("client", "token"):
        new[name].write_text("another start's copy")

    migrate.apply(plan)

    assert _logged(capture) == [_PLACED_NOTHING.format(part="sign-in")]
    assert not (new["token"].parent / ".migrated").exists()
    for name in ("client", "token"):
        new[name].unlink()
    _start(env, home)
    assert _complete(new, _PARTS["sign-in"])


def test_a_cache_created_during_its_copy_is_kept_and_the_log_says_why(env, home, capture, tripwire):
    """As a sync started meanwhile creates it; the next start merges into it."""
    old = _plant(env, ("db",))
    new = _new_files(home)["db"]

    def arrive(index, name, args, kwargs):
        if name == "mkstemp" and kwargs["prefix"].startswith(f".{new.name}."):
            tripwire.after = None
            db.get_db(new).close()

    tripwire.after = arrive
    _start(env, home)
    tripwire.after = None

    assert _logged(capture) == [_PLACED_NOTHING.format(part="cache")]
    assert _read("db", old["db"]) == [_ROW]
    assert not (new.parent / ".migrated").exists()


@skip_non_posix
def test_a_database_another_process_has_open_still_moves(env, home):
    old = _plant(env)
    reader = sqlite3.connect(old["db"])
    try:
        assert reader.execute("SELECT count(*) FROM t").fetchone()[0] == 1
        _start(env, home)
    finally:
        reader.close()
    assert _complete(_new_files(home))
    assert not os.path.lexists(old["db"])


@pytest.mark.skipif(_POSIX, reason="POSIX removes a database another process has open")
def test_on_windows_a_database_another_process_has_open_stays_and_the_set_arrives(
    env, home, capture
):
    old = _plant(env)
    reader = sqlite3.connect(old["db"])
    try:
        assert reader.execute("SELECT count(*) FROM t").fetchone()[0] == 1
        _start(env, home)
    finally:
        reader.close()
    assert _logged(capture) == [
        "moved the database, but could not take it out of the previous install's location "
        "(PermissionError)",
        _MOVED_BOTH,
    ]
    assert _complete(_new_files(home))


def test_an_empty_cache_a_server_has_open_is_filled_in_place(env, home):
    """Renaming over it would leave the server reading an orphaned, empty inode."""
    old = _plant(env, ("db",))
    new = _new_files(home)["db"]
    db.get_db(new).close()
    inode = os.stat(new).st_ino
    server = sqlite3.connect(new)
    try:
        assert server.execute("SELECT count(*) FROM sync_log").fetchone()[0] == 0
        _start(env, home)
        assert [row[0] for row in server.execute("SELECT v FROM t")] == [_ROW]
    finally:
        server.close()
    assert os.stat(new).st_ino == inode
    assert not os.path.lexists(old["db"])


def _tables(path):
    conn = sqlite3.connect(f"file:{quote(os.fsencode(path))}?mode=ro", uri=True)
    try:
        return {row[0] for row in conn.execute("SELECT name FROM sqlite_master")}
    finally:
        conn.close()


@skip_non_posix
@pytest.mark.parametrize("owner", ["this-user", "another-user"])
def test_an_empty_cache_is_filled_in_place_only_if_it_is_ours_and_made_private(
    env, home, capture, open_umask, monkeypatch, owner
):
    old = _plant(env, ("db",))
    new = _new_files(home)["db"]
    db.get_db(new).close()
    assert stat.S_IMODE(os.stat(new).st_mode) == 0o644
    if owner == "another-user":
        inode, real_fstat = os.stat(new).st_ino, os.fstat

        def fstat(fd):
            result = real_fstat(fd)
            if result.st_ino != inode:
                return result
            values = list(result)
            values[stat.ST_UID] = result.st_uid + 1
            return os.stat_result(values)

        monkeypatch.setattr(os, "fstat", fstat)

    _start(env, home)

    if owner == "this-user":
        assert _read("db", new) == [_ROW]
        assert stat.S_IMODE(os.stat(new).st_mode) == 0o600
    else:
        assert _logged(capture) == [_failure("cache", "copying the database", "MoveAbandoned")]
        assert "t" not in _tables(new)
        assert stat.S_IMODE(os.stat(new).st_mode) == 0o644
        assert _read("db", old["db"]) == [_ROW]


@skip_non_posix
def test_a_planned_inode_number_now_used_by_something_else_is_not_filled(
    env, home, capture, open_umask, monkeypatch
):
    """An inode number can be reused, so what is opened must still be a regular file."""
    old = _plant(env, ("db",))
    new = _new_files(home)["db"]
    db.get_db(new).close()
    inode, real_fstat = os.stat(new).st_ino, os.fstat

    def fstat(fd):
        result = real_fstat(fd)
        if result.st_ino != inode:
            return result
        values = list(result)
        values[stat.ST_MODE] = stat.S_IFIFO | 0o644
        return os.stat_result(values)

    with monkeypatch.context() as patched:
        patched.setattr(os, "fstat", fstat)
        _start(env, home)

    assert _logged(capture) == [_failure("cache", "copying the database", "MoveAbandoned")]
    assert "t" not in _tables(new)
    assert stat.S_IMODE(os.stat(new).st_mode) == 0o644
    assert _read("db", old["db"]) == [_ROW]


def _as_it_is(path):
    info = os.stat(path)
    return stat.S_IMODE(info.st_mode), path.read_bytes() if stat.S_ISREG(info.st_mode) else None


def _release_a_reader(pipe):
    """Open a pipe for writing without waiting, so a reader stuck on it gets free."""
    with contextlib.suppress(OSError):
        os.close(os.open(pipe, os.O_WRONLY | os.O_NONBLOCK))


@skip_non_posix
@pytest.mark.parametrize(
    "swapped_for, when, outcome",
    [
        ("a-folder", "before-the-check", "abandoned"),
        ("a-pipe", "before-the-check", "abandoned"),
        ("an-empty-file", "before-the-check", "abandoned"),
        ("a-file-with-content", "before-the-check", "abandoned"),
        ("an-empty-file", "after-resolving-it", "abandoned-after-the-fill"),
        ("an-empty-database", "just-for-sqlites-open", "filled"),
        ("an-empty-file", "just-for-sqlites-open", "filled"),
        ("an-empty-file", "after-the-check", "abandoned-after-the-fill"),
        ("an-empty-file", "after-sqlite-opened-it", "abandoned-after-the-fill"),
    ],
)
def test_a_link_at_the_cache_swapped_to_another_file_never_gets_it_filled(
    env, home, tmp_path, capture, tripwire, monkeypatch, swapped_for, when, outcome
):
    """The link is resolved once, and only the file it named then is checked and filled.

    What the link is pointed at never changes, and no pipe is waited on. A link
    pointed elsewhere after it was resolved, and left so, is seen once the copy
    is made, so the old cache stays and the checked file keeps the copy. A link
    pointed back before that look leaves the checked file filled, which is the
    file the link names.
    """
    old = _plant(env, ("db",))
    new = _new_files(home)["db"]
    planned = tmp_path / "planned.db"
    db.get_db(planned).close()
    os.chmod(planned, 0o644)
    new.parent.mkdir(parents=True)
    new.symlink_to(planned)
    plan = _plan(env, home)
    target = tmp_path / "something-else"
    if swapped_for == "a-folder":
        target.mkdir()
    elif swapped_for == "a-pipe":
        os.mkfifo(target)
    elif swapped_for == "an-empty-database":
        conn = sqlite3.connect(target)
        conn.execute("CREATE TABLE notes (v TEXT)")
        conn.close()
    else:
        target.write_text("" if swapped_for == "an-empty-file" else "my own notes\n")
    os.chmod(target, 0o755 if swapped_for == "a-folder" else 0o644)
    before = (_as_it_is(planned), _as_it_is(target))
    source = quote(os.fsencode(old["db"]))

    def point_at(path):
        link = new.with_name("swapping")
        link.symlink_to(path)
        os.replace(link, new)

    def swap_after(call, paths):
        def hook(index, name, args, kwargs):
            if name == call and str(args[0]) in paths:
                tripwire.after = None
                point_at(target)

        return hook

    realpath, real_connect = os.path.realpath, sqlite3.connect

    def resolve_then_swap(path, *args, **kwargs):
        resolved = realpath(path, *args, **kwargs)
        if Path(path) == new and os.readlink(new) == str(planned):
            point_at(target)
        return resolved

    def connect(database, *args, **kwargs):
        if "mode=rw" not in str(database) or source in str(database):
            return real_connect(database, *args, **kwargs)
        point_at(target)
        try:
            return real_connect(database, *args, **kwargs)
        finally:
            point_at(planned)

    with monkeypatch.context() as patched:
        if when == "before-the-check":
            point_at(target)
        elif when == "after-resolving-it":
            patched.setattr(os.path, "realpath", resolve_then_swap)
        elif when == "just-for-sqlites-open":
            patched.setattr(sqlite3, "connect", connect)
        elif when == "after-the-check":
            tripwire.after = swap_after("open", (str(new), str(planned)))
        else:
            uris = {f"file:{quote(os.fsencode(p))}?mode=rw" for p in (new, planned)}
            tripwire.after = swap_after("connect", uris)
        try:
            mover = threading.Thread(target=migrate.apply, args=(plan,), daemon=True)
            mover.start()
            mover.join(timeout=30)
        finally:
            tripwire.after = None
            if swapped_for == "a-pipe":
                _release_a_reader(target)

    assert not mover.is_alive(), "the move hung on what the cache's link points at"
    assert _as_it_is(target) == before[1], "the file the link was pointed at changed"
    if outcome == "filled":
        assert os.readlink(new) == str(planned)
        assert _logged(capture) == [_MOVED_CACHE]
        assert _read("db", planned) == [_ROW]
        assert stat.S_IMODE(os.stat(planned).st_mode) == 0o600
        return
    assert os.readlink(new) == str(target)
    assert _logged(capture) == [_failure("cache", "copying the database", "MoveAbandoned")]
    assert _read("db", old["db"]) == [_ROW]
    if outcome == "abandoned":
        assert _as_it_is(planned) == before[0]
    else:
        assert _read("db", planned) == [_ROW]


@skip_non_posix
@pytest.mark.parametrize("when", ["after-the-check", "after-sqlite-opened-it"])
def test_an_empty_cache_replaced_by_another_file_is_left_alone(
    env, home, tmp_path, capture, tripwire, monkeypatch, when
):
    """No SQL statement runs under the write lock before the path is compared with the file."""
    old = _plant(env, ("db",))
    new = _new_files(home)["db"]
    db.get_db(new).close()
    plan = _plan(env, home)
    replacement = tmp_path / "replacement.db"
    conn = sqlite3.connect(replacement)
    conn.execute("CREATE TABLE notes (v TEXT)")
    conn.close()
    contents = replacement.read_bytes()
    real = os.path.realpath(new)
    uri = f"file:{quote(os.fsencode(real))}?mode=rw"
    statements = []

    class Recorded(sqlite3.Connection):
        def execute(self, sql, *args):
            statements.append(sql)
            return super().execute(sql, *args)

    real_connect = sqlite3.connect

    def connect(database, *args, **kwargs):
        if database == uri:
            kwargs["factory"] = Recorded
        return real_connect(database, *args, **kwargs)

    call, path = ("open", real) if when == "after-the-check" else ("connect", uri)

    def replace(index, name, args, kwargs):
        if name == call and str(args[0]) == path:
            tripwire.after = None
            os.replace(replacement, new)

    tripwire.after = replace
    with monkeypatch.context() as patched:
        patched.setattr(sqlite3, "connect", connect)
        migrate.apply(plan)
    tripwire.after = None

    assert statements == ["BEGIN IMMEDIATE"], statements
    assert _logged(capture) == [_failure("cache", "copying the database", "MoveAbandoned")]
    assert new.read_bytes() == contents
    assert _read("db", old["db"]) == [_ROW]


def test_an_empty_cache_switched_to_wal_mode_is_not_filled(env, home, capture):
    """An abandoned fill in WAL mode would leave a log beside the path.

    SQLite replays such a log over the next database placed there. The file
    is left as it was, its mode included, since it is made private only once
    every check has passed.
    """
    old = _plant(env, ("db",))
    new = _new_files(home)["db"]
    db.get_db(new).close()
    os.chmod(new, 0o644)
    plan = _plan(env, home)
    conn = sqlite3.connect(new)
    assert conn.execute("PRAGMA journal_mode=WAL").fetchone()[0] == "wal"
    conn.close()
    mode = stat.S_IMODE(os.stat(new).st_mode)

    migrate.apply(plan)

    assert _logged(capture) == [_failure("cache", "copying the database", "MoveAbandoned")]
    assert sorted(p.name for p in new.parent.iterdir()) == [config.TRIED_NAME, "withings.db"]
    assert "t" not in _tables(new)
    assert stat.S_IMODE(os.stat(new).st_mode) == mode
    assert _read("db", old["db"]) == [_ROW]


@skip_non_posix
@pytest.mark.parametrize(
    "error, filled",
    [
        (errno.EPERM, True),
        (getattr(errno, "ENOTSUP", errno.EPERM), True),
        (getattr(errno, "EOPNOTSUPP", errno.EPERM), True),
        (errno.EIO, False),
    ],
    ids=["EPERM", "ENOTSUP", "EOPNOTSUPP", "EIO"],
)
def test_a_filesystem_that_refuses_the_chmod_still_lets_the_cache_be_filled(
    env, home, capture, open_umask, monkeypatch, error, filled
):
    """Patched on `os` itself, so the tripwire still watches the call."""
    old = _plant(env, ("db",))
    new = _new_files(home)["db"]
    db.get_db(new).close()

    def fchmod(fd, mode):
        raise OSError(error, "refused")

    monkeypatch.setattr(os, "fchmod", fchmod)
    _start(env, home)

    if filled:
        assert _logged(capture) == [_MOVED_CACHE]
        assert _read("db", new) == [_ROW]
    else:
        assert _logged(capture) == [_failure("cache", "copying the database", "OSError")]
        assert "t" not in _tables(new)
        assert _read("db", old["db"]) == [_ROW]
    assert stat.S_IMODE(os.stat(new).st_mode) == 0o644


@skip_non_posix
def test_an_empty_cache_behind_a_link_is_filled_and_made_private(env, home, tmp_path, open_umask):
    """A link at the cache's path is resolved, and the file it names is filled and made private."""
    _plant(env, ("db",))
    target = tmp_path / "elsewhere.db"
    db.get_db(target).close()
    new = _new_files(home)["db"]
    new.parent.mkdir(parents=True)
    new.symlink_to(target)

    _start(env, home)

    assert new.is_symlink()
    assert _read("db", target) == [_ROW]
    assert stat.S_IMODE(os.stat(target).st_mode) == 0o600


# --- A source that changes or is swapped during the move -------------------


def test_a_token_refreshed_during_the_move_stays_where_it_is(env, home, tripwire, capture):
    old = _plant(env)
    new = _new_files(home)

    def refresh(index, name, args, kwargs):
        if name == "link" and Path(args[1]) == new["token"]:
            old["token"].write_text(_TOKEN + " ")

    tripwire.after = refresh
    _start(env, home)
    tripwire.after = None

    assert _logged(capture) == [
        _failure("sign-in", "checking the token file", "MoveAbandoned"),
        _MOVED_CACHE,
    ]
    assert not old["token"].is_symlink() and old["token"].read_text() == _TOKEN + " "
    assert not old["client"].is_symlink()
    assert not new["token"].exists() and not new["client"].exists()
    assert not (new["token"].parent / ".migrated").exists()

    _start(env, home)
    assert new["token"].read_text() == _TOKEN + " "


@pytest.mark.parametrize("change", ["new-mtime", "new-inode"])
def test_a_source_rewritten_to_the_same_size_is_still_seen_to_change(
    env, home, tripwire, capture, change
):
    old = _plant(env, ("client", "token"))
    new = _new_files(home)
    rewritten = _TOKEN.replace("fictional-access", "fictional-accesz")

    def rewrite(index, name, args, kwargs):
        if name == "link" and Path(args[1]) == new["token"]:
            info = os.stat(old["token"])
            if change == "new-mtime":
                old["token"].write_text(rewritten)
                os.utime(old["token"], ns=(info.st_atime_ns, info.st_mtime_ns + 10**9))
            else:
                other = old["token"].with_name("swapped-in")
                other.write_text(rewritten)
                os.utime(other, ns=(info.st_atime_ns, info.st_mtime_ns))
                os.replace(other, old["token"])

    tripwire.after = rewrite
    _start(env, home)
    tripwire.after = None

    assert _logged(capture) == [_failure("sign-in", "checking the token file", "MoveAbandoned")]
    assert old["token"].read_text() == rewritten
    assert not new["token"].exists()


_LATER_ROW = "a fictional row written after the copy " * 200


def _write_after_the_copy(old_db, new_db):
    """A sync from an older release committing once the copy is placed, as a tripwire hook."""

    def write(index, name, args, kwargs):
        if name == "link" and Path(args[1]) == new_db:
            conn = sqlite3.connect(old_db)
            conn.execute("INSERT INTO t VALUES (?)", (_LATER_ROW,))
            conn.commit()
            conn.close()

    return write


def test_a_database_written_after_its_copy_stays_where_it_is(env, home, tripwire, capture):
    """The row would otherwise go with the old database, which the move removes."""
    old = _plant(env, ("db",))
    new = _new_files(home)
    tripwire.after = _write_after_the_copy(old["db"], new["db"])
    _start(env, home)
    tripwire.after = None

    assert _logged(capture) == [_failure("cache", "checking the database", "MoveAbandoned")]
    assert _read("db", old["db"]) == [_ROW, _LATER_ROW]
    assert not new["db"].exists()
    assert not (new["db"].parent / ".migrated").exists()


def test_a_failed_part_takes_back_only_the_copies_it_placed(env, home, tripwire):
    """A copy placed by a hard link keeps its temporary name until the part is settled.

    Its inode stays in use, so a file created after the copy is deleted cannot
    be given its number, as ext4 can give a freed number to the next new file.
    """
    old = _plant(env, ("client", "token"))
    new = _new_files(home)
    links, calls = [], []

    def meanwhile(index, name, args, kwargs):
        calls.append((name, args))
        if name == "link" and Path(args[1]) == new["token"]:
            links.append(os.stat(new["client"]).st_nlink)
            new["client"].unlink()
            new["client"].write_text("another start's copy")
            old["token"].write_text(_TOKEN + " ")

    tripwire.after = meanwhile
    _start(env, home)
    tripwire.after = None

    assert links == [2], "the placed copy was not still held by its temporary name"
    assert new["client"].read_text() == "another start's copy"
    assert not new["token"].exists()
    unlinked = [Path(args[0]) for name, args in calls if name == "unlink"]
    temps = [i for i, path in enumerate(unlinked) if path.name.startswith(".withings")]
    assert new["token"] in unlinked and temps, unlinked
    assert unlinked.index(new["token"]) < min(temps), "a temporary name went before the copies"
    assert sorted(p.name for p in new["token"].parent.iterdir()) == [
        ".move.lock",
        "withings_client.json",
    ]


@pytest.mark.parametrize("name", ["db", "token"])
def test_a_new_file_that_cannot_be_examined_is_closed_and_removed(
    env, home, capture, monkeypatch, name
):
    """Windows cannot remove a file that is still open."""
    _plant(env, (name,))
    made = []
    real_mkstemp, real_fstat = tempfile.mkstemp, os.fstat

    def mkstemp(*args, **kwargs):
        made.append(real_mkstemp(*args, **kwargs))
        return made[-1]

    def fstat(fd):
        if made and fd == made[0][0]:
            raise OSError(errno.EIO, "injected failure")
        return real_fstat(fd)

    with monkeypatch.context() as patched:
        patched.setattr(tempfile, "mkstemp", mkstemp)
        patched.setattr(os, "fstat", fstat)
        _start(env, home)

    assert len(made) == 1
    fd, temp = made[0]
    try:
        with pytest.raises(OSError):
            os.fstat(fd)
    finally:
        with contextlib.suppress(OSError):
            os.close(fd)
    assert _temporary_names(Path(temp).parent) == []
    part = "cache" if name == "db" else "sign-in"
    assert _logged(capture) == [_failure(part, f"copying the {migrate._WHAT[name]}", "OSError")]


def test_a_file_reads_the_same_stamp_through_its_descriptor_and_its_path(tmp_path):
    path = tmp_path / "a-file"
    path.write_text("contents")
    fd = os.open(path, os.O_RDONLY)
    try:
        through_the_descriptor = os.fstat(fd)
    finally:
        os.close(fd)
    assert migrate._stamp(through_the_descriptor) == migrate._stamp(os.lstat(path)), (
        "fstat and lstat disagree here, so every byte-file move would be abandoned"
    )
    assert config.identity(through_the_descriptor) == config.identity(os.stat(path)), (
        "fstat and stat disagree here, so every cache filled in place would be abandoned"
    )


@skip_non_posix
def test_a_marker_path_that_is_a_link_is_not_followed(env, home, tmp_path, capture):
    _plant(env, ("client", "token"))
    folder = _new_files(home)["token"].parent
    folder.mkdir(parents=True)
    elsewhere = tmp_path / "elsewhere"
    (folder / ".migrated").symlink_to(elsewhere)

    _start(env, home)

    assert not elsewhere.exists()
    assert "could not record that the sign-in was dealt with (OSError)" in _logged(capture)


@skip_non_posix
@pytest.mark.parametrize(
    "error, moved",
    [
        (errno.EINVAL, True),
        (getattr(errno, "EOPNOTSUPP", errno.EINVAL), True),
        (getattr(errno, "ENOTSUP", errno.EINVAL), True),
        (errno.EBADF, True),
        (errno.EIO, False),
    ],
    ids=["EINVAL", "EOPNOTSUPP", "ENOTSUP", "EBADF", "EIO"],
)
def test_a_folder_that_refuses_to_be_synced(env, home, monkeypatch, capture, error, moved):
    """Some network and FUSE filesystems refuse fsync on a folder; that alone is no failure.

    Patched on `os` itself, so the tripwire still watches the call.
    """
    old = _plant(env, ("client", "token"))
    real_fsync = os.fsync

    def fsync(fd):
        if stat.S_ISDIR(os.fstat(fd).st_mode):
            raise OSError(error, "refused")
        return real_fsync(fd)

    monkeypatch.setattr(os, "fsync", fsync)
    _start(env, home)

    if moved:
        assert _logged(capture) == [_MOVED_SIGN_IN]
        assert _complete(_new_files(home), _PARTS["sign-in"])
    else:
        assert _logged(capture) == [_failure("sign-in", "syncing the folder", "OSError")]
        assert _complete(old, _PARTS["sign-in"])


@skip_non_posix
@pytest.mark.parametrize(
    "name, failure",
    [
        ("token", _failure("sign-in", "copying the token file", "OSError")),
        ("db", _failure("cache", "copying the database", "OSError")),
    ],
    ids=["token", "db"],
)
def test_a_source_swapped_for_a_link_after_planning_is_not_followed(
    env, home, tmp_path, capture, name, failure
):
    """Refused at the open, so the file it points at is never read."""
    old = _plant(env)
    plan = _plan(env, home)
    planted = tmp_path / "planted"
    if name == "db":
        _make_db(planted)
    else:
        planted.write_text(_TOKEN)
    old[name].unlink()
    old[name].symlink_to(planted)

    migrate.apply(plan)

    assert old[name].is_symlink() and os.readlink(old[name]) == str(planted)
    assert not _new_files(home)[name].exists()
    assert failure in _logged(capture)


def test_a_database_that_vanishes_during_the_move_is_not_created(env, home, tripwire):
    old = _plant(env, ("db",))

    def vanish(index, name, args, kwargs):
        if name == "mkstemp" and kwargs["prefix"].startswith(".withings.db."):
            old["db"].unlink()

    tripwire.after = vanish
    _start(env, home)
    tripwire.after = None

    assert not old["db"].exists()
    assert not _new_files(home)["db"].exists()


@skip_non_posix
def test_a_source_swapped_for_a_pipe_after_planning_does_not_hang_the_start(env, home):
    old = _plant(env)
    plan = _plan(env, home)
    old["token"].unlink()
    os.mkfifo(old["token"])

    mover = threading.Thread(target=migrate.apply, args=(plan,), daemon=True)
    mover.start()
    mover.join(timeout=30)

    assert not mover.is_alive(), "the move hung on a pipe"
    assert not _new_files(home)["token"].exists()


def test_a_database_replaced_after_it_was_checked_is_not_moved(env, home, tmp_path, tripwire):
    """SQLite opens the path, not the checked descriptor; the inode ties the two."""
    old = _plant(env, ("db",))
    other = tmp_path / "other.db"
    _make_db(other)

    def swap(index, name, args, kwargs):
        if name == "mkstemp" and kwargs["prefix"].startswith(".withings.db."):
            os.replace(other, old["db"])

    tripwire.after = swap
    _start(env, home)
    tripwire.after = None

    assert old["db"].exists()
    assert not _new_files(home)["db"].exists()
    assert not (_new_files(home)["db"].parent / ".migrated").exists()


@skip_non_posix
def test_a_source_owned_by_someone_else_at_copy_time_is_not_moved(env, home, capture):
    _plant(env)
    plan = _plan(env, home)
    migrate.apply(plan._replace(uid=_UID + 1))
    assert _logged(capture) == [
        _failure("cache", "copying the database", "MoveAbandoned"),
        _failure("sign-in", "copying the client file", "MoveAbandoned"),
    ]
    assert not any(path.exists() for path in _new_files(home).values())


# --- Move: never overwrites, modes, durability, the database ---------------


@_ROUTES
def test_a_destination_that_appears_after_planning_is_never_overwritten(env, home, tripwire, route):
    old = _plant(env)
    plan = _plan(env, home)
    new = _new_files(home)
    new["token"].parent.mkdir(parents=True)
    new["token"].write_text("someone else's")
    if route == "copy":
        tripwire.errors["link"] = _LINK_UNSUPPORTED

    migrate.apply(plan)

    assert new["token"].read_text() == "someone else's"
    assert not old["token"].is_symlink() and old["token"].read_text() == _TOKEN
    assert _read("client", new["client"]) == _CLIENT
    assert _read("db", new["db"]) == [_ROW]


@_ROUTES
def test_a_destination_created_while_the_copy_is_made_is_never_overwritten(
    env, home, tripwire, route
):
    old = _plant(env)
    new = _new_files(home)

    def arrive(index, name, args, kwargs):
        if name == "mkstemp" and kwargs["prefix"].startswith(f".{new['token'].name}."):
            new["token"].write_text("someone else's")

    tripwire.after = arrive
    if route == "copy":
        tripwire.errors["link"] = _LINK_UNSUPPORTED
    _start(env, home)
    tripwire.after = None

    assert new["token"].read_text() == "someone else's"
    assert old["token"].read_text() == _TOKEN and not old["token"].is_symlink()
    assert _temporary_names(new["token"].parent) == []


def test_a_planner_that_misses_an_existing_destination_still_cannot_overwrite_it(
    env, home, monkeypatch
):
    """The existence checks stay blind through the move, so a check-then-rename is caught."""
    old = _plant(env)
    new = _new_files(home)
    new["token"].parent.mkdir(parents=True)
    new["token"].write_text("someone else's")
    real_exists, real_lexists, real_path_exists = os.path.exists, os.path.lexists, Path.exists

    def blind(real):
        return lambda path, *args, **kwargs: (
            False if Path(path) == new["token"] else real(path, *args, **kwargs)
        )

    with monkeypatch.context() as patched:
        patched.setattr(os.path, "exists", blind(real_exists))
        patched.setattr(os.path, "lexists", blind(real_lexists))
        patched.setattr(Path, "exists", blind(real_path_exists))
        plan = _plan(env, home)
        assert ("token", old["token"], new["token"]) in plan.parts[1].moves
        migrate.apply(plan)

    assert new["token"].read_text() == "someone else's"
    assert old["token"].read_text() == _TOKEN


@pytest.fixture
def open_umask():
    previous = os.umask(0o022)
    yield
    os.umask(previous)


@skip_non_posix
@_ROUTES
def test_moved_files_are_private_and_the_new_leaf_directories_too(
    env, home, tripwire, open_umask, route
):
    old = _plant(env)
    for path in old.values():
        os.chmod(path, 0o644)
    if route == "copy":
        tripwire.errors["link"] = _LINK_UNSUPPORTED

    _start(env, home)

    new = _new_files(home)
    assert {name: stat.S_IMODE(os.stat(path).st_mode) for name, path in new.items()} == {
        "db": 0o600,
        "client": 0o600,
        "token": 0o600,
    }
    assert stat.S_IMODE(os.stat(new["token"].parent).st_mode) == 0o700
    assert stat.S_IMODE(os.stat(new["db"].parent).st_mode) == 0o700
    for folder in (new["token"].parent, new["db"].parent):
        assert stat.S_IMODE(os.stat(folder / ".migrated").st_mode) == 0o600


@skip_non_posix
def test_an_existing_destination_directory_keeps_its_mode(env, home, open_umask):
    _plant(env)
    existing = _new_files(home)["token"].parent
    existing.mkdir(parents=True)
    os.chmod(existing, 0o755)
    _start(env, home)
    assert stat.S_IMODE(os.stat(existing).st_mode) == 0o755
    assert _complete(_new_files(home))


@skip_non_posix
def test_each_copy_and_its_folder_are_synced_before_any_source_is_retired(env, home, tripwire):
    old = _plant(env, ("client", "token"))
    folder = _new_files(home)["token"].parent
    seen = []
    tripwire.after = lambda index, name, args, kwargs: seen.append((name, args))
    _start(env, home)
    tripwire.after = None

    names = [name for name, _ in seen]
    links = [i for i, name in enumerate(names) if name == "link"]
    temps = [i for i, name in enumerate(names) if name == "mkstemp"]
    for temp, link in zip(temps, links, strict=True):
        assert "fsync" in names[temp:link], "a copy was named before it was synced"
    folder_sync = next(
        i for i, (name, args) in enumerate(seen) if name == "open" and Path(args[0]) == folder
    )
    assert names[folder_sync + 1] == "fsync"
    sources = set(old.values())
    retired = next(
        i for i, (name, args) in enumerate(seen) if name == "replace" and Path(args[1]) in sources
    )
    assert links[-1] < folder_sync < retired


def test_a_copy_made_without_hard_links_is_synced_before_it_counts(env, home, tripwire):
    _plant(env, ("client", "token"))
    tripwire.errors["link"] = _LINK_UNSUPPORTED
    seen = []
    tripwire.after = lambda index, name, args, kwargs: seen.append(name)
    _start(env, home)
    tripwire.after = None

    copies = [i for i, name in enumerate(seen) if name == "copyfileobj"]
    assert len(copies) == 2
    assert all(seen[i + 1] == "fsync" for i in copies)


def test_a_copy_made_without_hard_links_gives_up_its_temporary_name_once_placed(
    env, home, tripwire
):
    """That name holds a second copy of the file, which protects nothing."""
    _plant(env, ("client", "token"))
    new = _new_files(home)
    tripwire.errors["link"] = _LINK_UNSUPPORTED
    beside = []

    def look(index, name, args, kwargs):
        if name == "mkstemp" and kwargs["prefix"].startswith(f".{new['token'].name}."):
            beside.append(_temporary_names(new["token"].parent))

    tripwire.after = look
    _start(env, home)
    tripwire.after = None

    assert len(beside) == 1
    assert [n.startswith(f".{new['token'].name}.") for n in beside[0]] == [True], beside
    assert _complete(new, _PARTS["sign-in"])


# Rewrites committed pages, with a cache too small to hold them, and dies with
# the transaction open. Appending rows instead leaves the committed pages as
# they were, and the file alone still reads as committed.
_CRASH = """
import os, sqlite3, sys
conn = sqlite3.connect(sys.argv[1], isolation_level=None)
conn.execute("PRAGMA journal_mode=DELETE")
conn.execute("PRAGMA cache_size=1")
conn.execute("CREATE TABLE t (v TEXT)")
conn.execute("BEGIN")
conn.executemany("INSERT INTO t VALUES (?)", [(sys.argv[2],)] * 2000)
conn.execute("COMMIT")
conn.execute("BEGIN")
conn.execute("UPDATE t SET v = ?", ("uncommitted" * 40,))
os._exit(0)
"""
_COMMITTED = [_ROW] * 2000


def _crash_mid_transaction(path):
    subprocess.run([sys.executable, "-c", _CRASH, str(path), _ROW], check=True, timeout=120)
    journal = Path(f"{path}-journal")
    assert journal.is_file() and journal.stat().st_size > 0, "no hot journal was left"


def _rows_of_a_bare_copy(db_path, tmp_path):
    copy = tmp_path / "bare-copy.db"
    copy.write_bytes(db_path.read_bytes())
    try:
        return _read("db", copy)
    except sqlite3.Error:
        return "unreadable"


def test_a_database_left_mid_transaction_arrives_as_it_was_last_committed(env, home, tmp_path):
    old = _plant(env, ("client", "token"))
    _crash_mid_transaction(old["db"])
    assert _rows_of_a_bare_copy(old["db"], tmp_path) != _COMMITTED, (
        "a copy of the file alone already reads as committed, so this proves nothing"
    )

    _start(env, home)

    new = _new_files(home)["db"]
    assert _read("db", new) == _COMMITTED
    conn = sqlite3.connect(new)
    try:
        assert conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
    finally:
        conn.close()


# --- At every step, one complete set per part -------------------------------


def _usable_set_at_every_step(tmp_path, tripwire, fail_at):
    """Run a start, failing call `fail_at` if given; report every step a part had no set."""
    case = tmp_path / f"case-{fail_at}"
    module_file = fake_env(case / "env")
    old = _plant(module_file)
    home = case / "home"
    home.mkdir()
    new = _new_files(home)
    broken = []

    def complete_everywhere():
        return all(_complete(old, n) or _complete(new, n) for n in _PARTS.values())

    def check(index, name, args, kwargs):
        if not complete_everywhere():
            broken.append((index, name))

    tripwire.calls.clear()
    tripwire.fail_at = fail_at
    tripwire.after = check
    try:
        _start(module_file, home)
    finally:
        tripwire.fail_at = None
        tripwire.after = None
    if not complete_everywhere():
        broken.append(("end", None))
    return broken, list(tripwire.calls), module_file, home


@_ROUTES
def test_there_is_a_complete_set_at_every_step_even_when_any_step_fails(
    tmp_path, tripwire, subtests, route
):
    if route == "copy":
        tripwire.errors["link"] = _LINK_UNSUPPORTED
    broken, calls, _, _ = _usable_set_at_every_step(tmp_path, tripwire, None)
    assert broken == []
    assert len(calls) > 10, calls

    for index, name in enumerate(calls):
        with subtests.test(step=index, call=name):
            broken, made, module_file, home = _usable_set_at_every_step(tmp_path, tripwire, index)
            assert len(made) > index, "the failure was never injected"
            assert broken == []
            _start(module_file, home)
            assert _complete(_new_files(home)), "the next start did not finish the move"


# --- What is logged ----------------------------------------------------------


@pytest.mark.parametrize(
    "names, expected",
    [
        (("db", "client", "token"), _MOVED_BOTH),
        (("client", "token"), _MOVED_SIGN_IN),
        (("client",), _MOVED_SIGN_IN),
        (("db",), _MOVED_CACHE),
    ],
    ids=["both", "sign-in", "client-file-alone", "cache"],
)
def test_the_success_line_names_only_what_moved(env, home, capture, names, expected):
    _plant(env, names)
    _start(env, home)
    assert _logged(capture) == [expected]


def test_a_failure_is_one_fixed_line_per_part_naming_the_step_and_the_error_type(
    env, home, tripwire, capture, tmp_path
):
    _plant(env)
    tripwire.errors["mkstemp"] = PermissionError(errno.EACCES, "denied", str(tmp_path))
    _start(env, home)
    assert _logged(capture) == [
        _failure("cache", "copying the database", "PermissionError"),
        _failure("sign-in", "copying the client file", "PermissionError"),
    ]


@skip_non_posix
@pytest.mark.parametrize(
    "error", [PermissionError(errno.EACCES, "denied"), ValueError("unexpected")], ids=repr
)
def test_a_source_that_cannot_be_retired_stays_whole_and_leaves_no_stray_link(
    env, home, tripwire, capture, error
):
    old = _plant(env, ("client", "token"))
    tripwire.errors["replace"] = error
    _start(env, home)
    kind = type(error).__name__
    assert _logged(capture) == [
        f"moved the client file, but could not take it out of the previous install's "
        f"location ({kind})",
        f"moved the token file, but could not take it out of the previous install's "
        f"location ({kind})",
        _MOVED_SIGN_IN,
    ]
    assert not old["token"].is_symlink() and old["token"].read_text() == _TOKEN
    assert {p.name for p in old["token"].parent.iterdir()} == {
        "withings_client.json",
        "withings_tokens.json",
    }
    assert _complete(_new_files(home), _PARTS["sign-in"])


_REFUSED_SIGN_IN_THEN_MOVED_CACHE = [
    "left the sign-in in the previous install's location, because its folder can be "
    "written by any user",
    _MOVED_CACHE,
]


@skip_non_posix
def test_a_refused_part_is_logged_and_left_alone_while_the_other_moves(env, home, capture):
    old = _plant(env)
    os.chmod(old["client"].parent, 0o777)
    before = _tree(old["client"].parent)
    _start(env, home)
    assert _logged(capture) == _REFUSED_SIGN_IN_THEN_MOVED_CACHE
    assert _tree(old["client"].parent) == before
    assert not (home / ".config").exists()
    assert _read("db", _new_files(home)["db"]) == [_ROW]


# --- The tripwire itself ------------------------------------------------------


def _token_only_plan(source, destination):
    move = ("token", source, destination)
    part = config.Part("sign-in", "move", (move,), destination.parent / ".migrated")
    return config.Plan((part,), _UID)


@pytest.mark.parametrize("parent", ["existing", "missing"])
def test_the_tripwire_stops_a_move_that_leaves_the_temp_dir(env, home, parent):
    old = _plant(env, ("token",))
    outside = Path(tempfile.mkdtemp(prefix="withings-mcp-outside-"))
    target = outside if parent == "existing" else outside / "made-by-the-move"
    try:
        with pytest.raises(pytest.fail.Exception, match="outside the test's temp dir"):
            migrate.apply(_token_only_plan(old["token"], target / "withings_tokens.json"))
        assert list(outside.iterdir()) == []
    finally:
        os.rmdir(outside)

    inside = home / "inside" / "withings_tokens.json"
    migrate.apply(_token_only_plan(old["token"], inside))
    assert inside.read_text() == _TOKEN


# --- The real start-up path, in a child --------------------------------------

_START_SERVER = """
import sys
from withings_mcp import cli
cli.mcp.run = lambda **kwargs: sys.stderr.write("SERVER STARTED\\n")
sys.argv = ["withings-mcp"]
cli.main()
"""

_USE_THE_MOVED_FILES = """
import urllib.request
from withings_mcp import auth, db
def no_network(*args, **kwargs):
    raise AssertionError("tried to reach the network")
urllib.request.urlopen = no_network
assert auth.refresh_token() == "fictional-access"
conn = db.get_db()
print([row[0] for row in conn.execute("SELECT v FROM t")])
"""


def _installed(tmp_path):
    site = install_copy(purelib(tmp_path / "env", "venv"))
    home = tmp_path / "home"
    home.mkdir()
    return site, home, site / "withings_mcp" / "config.py"


def test_after_the_first_start_the_server_signs_in_and_reads_the_cache(tmp_path):
    site, home, module_file = _installed(tmp_path)
    _plant(module_file)

    started = run_child(site, home, _START_SERVER)
    assert started.returncode == 0, started.stderr
    assert started.stdout == ""
    assert started.stderr.splitlines() == [f"withings_mcp.migrate: {_MOVED_BOTH}", "SERVER STARTED"]

    used = run_child(site, home, _USE_THE_MOVED_FILES)
    assert used.returncode == 0, used.stderr
    assert used.stdout.strip() == repr([_ROW])


@skip_as_root
@skip_non_posix
def test_a_failed_move_still_starts_the_server_and_says_why_without_a_path(tmp_path):
    site, home, module_file = _installed(tmp_path)
    old = _plant(module_file)
    os.chmod(old["client"], 0o000)
    try:
        started = run_child(site, home, _START_SERVER)
    finally:
        os.chmod(old["client"], 0o600)

    assert started.returncode == 0, started.stderr
    assert started.stdout == ""
    assert started.stderr.splitlines() == [
        "withings_mcp.migrate: "
        + _failure("sign-in", "copying the client file", "PermissionError"),
        f"withings_mcp.migrate: {_MOVED_CACHE}",
        "SERVER STARTED",
    ]
    assert _complete(old, _PARTS["sign-in"])
    assert str(tmp_path) not in started.stderr


def test_under_uvx_a_start_moves_the_files_from_the_previous_version_environment(tmp_path):
    cache = tmp_path / "uv-cache"
    (cache / "archive-v0").mkdir(parents=True)
    (cache / "CACHEDIR.TAG").write_text("Signature: 8a477f597d28d172789f06886806bc55\n")
    site = install_copy(purelib(cache / "archive-v0" / "new-version", "venv"))
    old = _plant(fake_env(cache / "archive-v0" / "old-version", "venv"))
    home = tmp_path / "home"
    home.mkdir()

    started = run_child(site, home, _START_SERVER)
    assert started.returncode == 0, started.stderr
    assert started.stdout == ""
    assert started.stderr.splitlines() == [f"withings_mcp.migrate: {_MOVED_BOTH}", "SERVER STARTED"]
    assert not old["db"].exists()

    used = run_child(site, home, _USE_THE_MOVED_FILES)
    assert used.returncode == 0, used.stderr
    assert used.stdout.strip() == repr([_ROW])


@skip_non_posix
def test_a_start_leaves_files_anyone_could_have_planted(tmp_path):
    site, home, module_file = _installed(tmp_path)
    old = _plant(module_file)
    os.chmod(old["client"].parent, 0o777)
    started = run_child(site, home, _START_SERVER)
    assert started.returncode == 0, started.stderr
    assert started.stderr.splitlines() == [
        f"withings_mcp.migrate: {line}" for line in _REFUSED_SIGN_IN_THEN_MOVED_CACHE
    ] + ["SERVER STARTED"]
    assert _complete(old, _PARTS["sign-in"])
    assert not (home / ".config").exists()


@skip_as_root
@skip_non_posix
def test_an_unusable_home_is_logged_and_the_server_starts_on_the_old_paths(tmp_path):
    site, home, module_file = _installed(tmp_path)
    old = _plant(module_file)
    os.chmod(home, 0o500)
    try:
        started = run_child(site, home, _START_SERVER)
    finally:
        os.chmod(home, 0o700)

    assert started.returncode == 0, started.stderr
    assert started.stderr.splitlines() == [
        "withings_mcp.migrate: could not use ~/.config/withings-mcp or "
        "~/.local/share/withings-mcp, so the old location in this environment is used this "
        "time; set WITHINGS_MCP_CONFIG_DIR and WITHINGS_MCP_DB_PATH to choose another",
        "SERVER STARTED",
    ]
    assert _complete(old)
