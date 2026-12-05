"""Which files from a previous install are moved, from where, and when not at all.

Every tree here is fabricated under tmp_path and handed to the planner with its
roots explicit, so nothing depends on where this checkout lives.
"""

import contextlib
import os
import sqlite3
import stat
import sys
import threading
from pathlib import Path

import pytest

from tests.layouts import fake_env as _env
from withings_mcp import config

_POSIX = sys.platform != "win32"
# Everyone's primary group there is `staff`, so a group-writable source is refused.
_MACOS = sys.platform == "darwin"
_UID = os.getuid() if _POSIX else None
skip_non_posix = pytest.mark.skipif(not _POSIX, reason="POSIX ownership, modes and links")
skip_as_root = pytest.mark.skipif(_POSIX and os.geteuid() == 0, reason="root ignores modes")

_REL = {
    "db": Path("withings.db"),
    "client": Path("config") / "withings_client.json",
    "token": Path("config") / "withings_tokens.json",
}
_CACHE_TAG = "Signature: 8a477f597d28d172789f06886806bc55\n"


def _old(module_file):
    return Path(module_file).resolve().parent.parent.parent


def _plant(module_file, names=("db", "client", "token"), mtime=None, label="old"):
    """Old files carrying `label`; the database is one SQLite can read."""
    root = _old(module_file)
    for name in names:
        path = root / _REL[name]
        path.parent.mkdir(parents=True, exist_ok=True)
        if name == "db":
            _database(path, [f"{label}-db"])
        else:
            path.write_text(f"{label}-{name}")
        if mtime is not None:
            os.utime(path, (mtime, mtime))
    return root


def _new(home):
    data = home / ".local" / "share" / "withings-mcp"
    return {
        "db": data / "withings.db",
        "client": home / ".config" / "withings-mcp" / "withings_client.json",
        "token": home / ".config" / "withings-mcp" / "withings_tokens.json",
        "config_marker": home / ".config" / "withings-mcp" / ".migrated",
        "data_marker": data / ".migrated",
    }


def _plan(module_file, home, environ=None, uid=_UID):
    layout = config.resolve_layout(module_file, home, environ or {})
    return config.plan_migration(module_file, layout, uid)


def _parts(plan):
    """{part name: (status, reason)}, or {} for no plan."""
    return {} if plan is None else {p.name: (p.status, p.reason) for p in plan.parts}


def _moves(plan):
    return [move for part in plan.parts if part.status == "move" for move in part.moves]


def _labels(plan):
    """What each move carries, read from the source file's contents."""
    return [
        _rows(source)[0] if kind == "db" else Path(source).read_text()
        for kind, source, _ in _moves(plan)
    ]


def _rows(path):
    conn = sqlite3.connect(path)
    try:
        return [row[0] for row in conn.execute("SELECT v FROM activities")]
    finally:
        conn.close()


@pytest.fixture
def home(tmp_path):
    path = tmp_path / "home"
    path.mkdir()
    return path


def _cache(tmp_path):
    cache = tmp_path / "uv-cache"
    (cache / "archive-v0").mkdir(parents=True)
    (cache / "CACHEDIR.TAG").write_text(_CACHE_TAG)
    return cache


def _database(path, rows, attempts=()):
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path)
    conn.execute("CREATE TABLE sync_log (v TEXT)")
    conn.execute("CREATE TABLE activities (v TEXT)")
    conn.executemany("INSERT INTO activities VALUES (?)", [(r,) for r in rows])
    conn.executemany("INSERT INTO sync_log VALUES (?)", [(a,) for a in attempts])
    conn.commit()
    conn.close()


# --- What a plan holds -----------------------------------------------------


@pytest.mark.parametrize("scheme", ["posix_venv", "nt_venv", "posix_user", "nt_user"])
def test_a_previous_install_in_the_same_environment_is_moved_whole(tmp_path, home, scheme):
    module_file = _env(tmp_path / "env", scheme)
    root = _plant(module_file)
    new = _new(home)

    plan = _plan(module_file, home)

    assert [(p.name, p.status, p.moves, p.marker) for p in plan.parts] == [
        ("cache", "move", (("db", root / _REL["db"], new["db"]),), new["data_marker"]),
        (
            "sign-in",
            "move",
            (
                ("client", root / _REL["client"], new["client"]),
                ("token", root / _REL["token"], new["token"]),
            ),
            new["config_marker"],
        ),
    ]
    assert plan.uid == _UID


def test_a_checkout_plans_nothing_whatever_files_exist(tmp_path, home):
    repo = tmp_path / "repo"
    (repo / "src" / "withings_mcp").mkdir(parents=True)
    (repo / "pyproject.toml").write_text("")
    module_file = repo / "src" / "withings_mcp" / "config.py"
    _plant(module_file)
    assert _plan(module_file, home) is None


def test_the_planner_itself_moves_nothing_for_a_checkout(tmp_path, home):
    """Its own guard, not the layout's paths: these destinations differ from the old ones."""
    module_file = _env(tmp_path / "env")
    _plant(module_file)
    new = _new(home)
    checkout = config.Layout(False, new["token"].parent, new["db"], True, True, False, False)
    installed = checkout._replace(installed=True)
    assert config.plan_migration(module_file, checkout, _UID) is None
    assert config.plan_migration(module_file, installed, _UID) is not None


def test_nothing_anywhere_plans_nothing(tmp_path, home):
    assert _plan(_env(tmp_path / "env"), home) is None


@skip_as_root
@skip_non_posix
def test_a_path_that_fell_back_to_the_old_location_is_not_moved(tmp_path, home):
    module_file = _env(tmp_path / "env")
    _plant(module_file)
    os.chmod(home, 0o500)
    try:
        assert _plan(module_file, home) is None
    finally:
        os.chmod(home, 0o700)


# --- Variables -------------------------------------------------------------


@pytest.mark.parametrize("value", ["", "set"], ids=["empty", "a-path"])
@pytest.mark.parametrize(
    "variable, kept",
    [("WITHINGS_MCP_CONFIG_DIR", ["cache"]), ("WITHINGS_MCP_DB_PATH", ["sign-in"])],
    ids=["config-dir-set", "db-path-set"],
)
def test_a_path_set_by_a_variable_is_never_a_source_or_a_destination(
    tmp_path, home, variable, kept, value
):
    module_file = _env(tmp_path / "env")
    _plant(module_file)
    chosen = tmp_path / "chosen"
    chosen.mkdir()

    plan = _plan(module_file, home, {variable: str(chosen) if value else ""})

    root = _old(module_file)
    assert [p.name for p in plan.parts] == kept
    assert all(source.is_relative_to(root) for _, source, _ in _moves(plan))
    assert all(dst.is_relative_to(home) for _, _, dst in _moves(plan))
    assert all(p.marker.is_relative_to(home) for p in plan.parts)


def test_with_both_variables_set_nothing_is_planned(tmp_path, home):
    module_file = _env(tmp_path / "env")
    _plant(module_file)
    environ = {"WITHINGS_MCP_CONFIG_DIR": "a", "WITHINGS_MCP_DB_PATH": "b"}
    assert _plan(module_file, home, environ) is None


# --- Markers ---------------------------------------------------------------


def test_after_the_marker_nothing_is_moved_again(tmp_path, home):
    module_file = _env(tmp_path / "env")
    _plant(module_file)
    new = _new(home)
    for marker in (new["config_marker"], new["data_marker"]):
        marker.parent.mkdir(parents=True, exist_ok=True)
        marker.write_text("")
    assert _plan(module_file, home) is None


def test_each_marker_covers_only_its_own_directory(tmp_path, home):
    module_file = _env(tmp_path / "env")
    _plant(module_file)
    new = _new(home)
    new["config_marker"].parent.mkdir(parents=True)
    new["config_marker"].write_text("")
    assert _parts(_plan(module_file, home)) == {"cache": ("move", None)}


def test_an_existing_token_at_the_destination_means_the_sign_in_was_considered(tmp_path, home):
    module_file = _env(tmp_path / "env")
    _plant(module_file)
    new = _new(home)
    new["token"].parent.mkdir(parents=True)
    new["token"].write_text("current")
    assert _parts(_plan(module_file, home)) == {"cache": ("move", None), "sign-in": ("done", None)}


def test_a_destination_token_with_nothing_to_move_still_earns_the_marker(tmp_path, home):
    module_file = _env(tmp_path / "env")
    new = _new(home)
    new["token"].parent.mkdir(parents=True)
    new["token"].write_text("current")

    plan = _plan(module_file, home)

    assert [(p.name, p.status, p.marker) for p in plan.parts] == [
        ("sign-in", "done", new["config_marker"])
    ]


def test_a_file_already_at_its_destination_is_left_out(tmp_path, home):
    module_file = _env(tmp_path / "env")
    root = _plant(module_file)
    new = _new(home)
    new["client"].parent.mkdir(parents=True)
    new["client"].write_text("current")

    assert _moves(_plan(module_file, home)) == [
        ("db", root / _REL["db"], new["db"]),
        ("token", root / _REL["token"], new["token"]),
    ]


# --- A cache already at the destination -------------------------------------


@pytest.mark.parametrize(
    "destination_rows, attempts, status, replaces",
    [
        ([], [], "move", True),
        ([], ["a failed sync"], "move", True),
        (["a fictional row"], [], "merge", False),
        (["a fictional row"], ["a failed sync"], "merge", False),
    ],
    ids=["holds-nothing", "holds-only-sync-attempts", "holds-data", "holds-data-and-attempts"],
)
def test_a_cache_at_the_destination_is_filled_when_it_holds_nothing_and_merged_into_otherwise(
    tmp_path, home, destination_rows, attempts, status, replaces
):
    """`sync_log` records attempts, such as a sync turned away by the move lock, not data."""
    module_file = _env(tmp_path / "env")
    root = _plant(module_file, ("db",))
    _database(_new(home)["db"], destination_rows, attempts)

    (part,) = _plan(module_file, home).parts

    assert (part.name, part.status, part.reason) == ("cache", status, None)
    planned = config.identity(os.stat(_new(home)["db"])) if replaces else None
    assert part.replaces == planned, "the plan does not name the file it found empty"
    assert part.moves == (("db", root / _REL["db"], _new(home)["db"]),)


def test_a_cache_at_the_destination_that_sqlite_cannot_read_is_never_replaced(tmp_path, home):
    module_file = _env(tmp_path / "env")
    _plant(module_file, ("db",))
    destination = _new(home)["db"]
    destination.parent.mkdir(parents=True)
    destination.write_bytes(b"this is not a database")
    assert _parts(_plan(module_file, home)) == {"cache": ("waiting", config.CANNOT_READ)}


@skip_non_posix
@pytest.mark.parametrize("through_a_link", [False, True], ids=["pipe", "link-to-a-pipe"])
def test_a_pipe_at_the_cache_path_is_never_opened(tmp_path, home, through_a_link):
    """SQLite would wait on it for a writer, so the planner, and `doctor`, would hang."""
    module_file = _env(tmp_path / "env")
    _plant(module_file, ("db",))
    destination = _new(home)["db"]
    destination.parent.mkdir(parents=True)
    pipe = tmp_path / "a-pipe" if through_a_link else destination
    os.mkfifo(pipe)
    if through_a_link:
        destination.symlink_to(pipe)
    plans = []
    planner = threading.Thread(target=lambda: plans.append(_plan(module_file, home)), daemon=True)
    try:
        planner.start()
        planner.join(timeout=30)
    finally:
        with contextlib.suppress(OSError):
            os.close(os.open(pipe, os.O_WRONLY | os.O_NONBLOCK))

    assert not planner.is_alive(), "the planner hung on a pipe at the cache path"
    assert _parts(plans[0]) == {"cache": ("waiting", config.CANNOT_READ)}


@pytest.mark.parametrize("rows", [[], ["a fictional row"]], ids=["empty", "holding-data"])
def test_a_cache_in_wal_mode_is_merged_into_and_nothing_is_made_beside_it(tmp_path, home, rows):
    """Filling one could leave a log there that SQLite replays over the next cache."""
    module_file = _env(tmp_path / "env")
    _plant(module_file, ("db",))
    destination = _new(home)["db"]
    _database(destination, rows)
    conn = sqlite3.connect(destination)
    assert conn.execute("PRAGMA journal_mode=WAL").fetchone()[0] == "wal"
    conn.close()

    assert _parts(_plan(module_file, home)) == {"cache": ("merge", None)}
    assert sorted(p.name for p in destination.parent.iterdir()) == ["withings.db"]


def test_a_cache_held_locked_past_the_wait_is_not_said_to_hold_data(tmp_path, home):
    """A sync committing holds it locked; this one holds it past SQLite's default wait."""
    module_file = _env(tmp_path / "env")
    _plant(module_file, ("db",))
    destination = _new(home)["db"]
    _database(destination, [])
    holder = sqlite3.connect(destination, isolation_level=None)
    holder.execute("BEGIN EXCLUSIVE")
    try:
        plan = _plan(module_file, home)
    finally:
        holder.execute("ROLLBACK")
        holder.close()
    assert _parts(plan) == {"cache": ("waiting", config.CANNOT_READ)}


def test_a_cache_that_cannot_be_examined_waits_and_the_rest_is_still_planned(
    tmp_path, home, monkeypatch
):
    """It vanished or turned unreadable after it was seen to exist.

    Refused at the planner's own look, whether or not `os.path.exists` calls
    `os.stat`, which on Windows it does not.
    """
    module_file = _env(tmp_path / "env")
    _plant(module_file)
    destination = _new(home)["db"]
    _database(destination, [])
    cannot_look = _CannotLook(config.os, destination)

    with monkeypatch.context() as patched:
        patched.setattr(config, "os", cannot_look)
        plan = _plan(module_file, home)

    assert cannot_look.seen, "the cache was never examined, so this proves nothing"
    assert _parts(plan) == {"cache": ("waiting", config.CANNOT_READ), "sign-in": ("move", None)}


def test_a_cache_at_the_destination_with_nothing_to_move_earns_the_marker(tmp_path, home):
    module_file = _env(tmp_path / "env")
    _database(_new(home)["db"], ["a fictional row"])
    assert _parts(_plan(module_file, home)) == {"cache": ("done", None)}


# --- The move's own leftover link --------------------------------------------


@skip_non_posix
@pytest.mark.parametrize(
    "points_at, refused", [("destination", False), ("elsewhere", True)], ids=str
)
def test_the_link_a_move_left_behind_is_not_a_planted_file(tmp_path, home, points_at, refused):
    """Deleting the destination later must not make every start refuse the link."""
    module_file = _env(tmp_path / "env")
    root = _plant(module_file, ("client", "token"))
    new = _new(home)
    for name in ("client", "token"):
        target = new[name] if points_at == "destination" else tmp_path / f"elsewhere-{name}"
        (root / _REL[name]).unlink()
        (root / _REL[name]).symlink_to(target)

    plan = _plan(module_file, home)

    if refused:
        assert _parts(plan) == {"sign-in": ("refused", "a file there is a symlink")}
    else:
        assert plan is None


# --- Which source: own environment, then uv cache siblings ----------------


def test_the_own_environment_beats_a_sibling_with_newer_files(tmp_path, home):
    cache = _cache(tmp_path)
    module_file = _env(cache / "archive-v0" / "running")
    _plant(module_file, mtime=1_000, label="own")
    _plant(_env(cache / "archive-v0" / "sibling"), mtime=2_000, label="sibling")

    assert _labels(_plan(module_file, home)) == ["own-db", "own-client", "own-token"]


@pytest.mark.parametrize(
    "case, found",
    [
        ("in-a-cache-bucket", True),
        ("bucket-without-cachedir-tag", False),
        ("not-in-a-bucket", False),
        ("sibling-without-our-dist-info", False),
        ("sibling-with-another-package-dist-info", False),
    ],
)
def test_siblings_are_searched_only_inside_a_uv_cache_and_only_for_this_package(
    tmp_path, home, case, found
):
    cache = _cache(tmp_path)
    if case == "bucket-without-cachedir-tag":
        (cache / "CACHEDIR.TAG").unlink()
    bucket = cache / "archive-v0" if case != "not-in-a-bucket" else cache / "envs"
    module_file = _env(bucket / "running")
    dist = {
        "sibling-without-our-dist-info": None,
        "sibling-with-another-package-dist-info": "bosch_flow_mcp-0.9.0.dist-info",
    }.get(case, "withings_mcp-0.10.0.dist-info")
    _plant(_env(bucket / "sibling", dist=dist), label="sibling")

    plan = _plan(module_file, home)

    if found:
        assert _labels(plan) == ["sibling-db", "sibling-client", "sibling-token"]
    else:
        assert plan is None


def _python312_env(root):
    site = root / "lib" / "python3.12" / "site-packages"
    (site / "withings_mcp").mkdir(parents=True)
    (site / "withings_mcp-0.10.0.dist-info").mkdir()
    return site / "withings_mcp" / "config.py"


@pytest.mark.parametrize("where", ["other-python-minor", "other-bucket"])
def test_a_sibling_is_found_on_another_python_and_in_another_bucket(tmp_path, home, where):
    cache = _cache(tmp_path)
    module_file = _env(cache / "archive-v0" / "running")
    if where == "other-python-minor":
        sibling = _python312_env(cache / "archive-v0" / "sibling")
    else:
        sibling = _env(cache / "archive-v1" / "sibling")
    _plant(sibling, label="sibling")

    assert _labels(_plan(module_file, home)) == ["sibling-db", "sibling-client", "sibling-token"]


@skip_non_posix
def test_under_uv_symlink_link_mode_siblings_are_found_from_the_unresolved_path(tmp_path, home):
    cache = _cache(tmp_path)
    wheel = cache / "archive-v0" / "wheel-id" / "withings_mcp"
    wheel.mkdir(parents=True)
    (wheel / "config.py").write_text("")
    site = cache / "archive-v0" / "running" / "lib" / "python3.13" / "site-packages"
    site.mkdir(parents=True)
    (site / "withings_mcp").symlink_to(wheel, target_is_directory=True)
    module_file = site / "withings_mcp" / "config.py"
    _plant(_env(cache / "archive-v0" / "sibling"), label="sibling")

    assert _labels(_plan(module_file, home)) == ["sibling-db", "sibling-client", "sibling-token"]


@pytest.mark.parametrize("scheme", ["posix_venv", "nt_venv"])
def test_the_newest_token_picks_the_sibling_and_the_whole_set_comes_from_it(tmp_path, home, scheme):
    cache = _cache(tmp_path)
    module_file = _env(cache / "archive-v0" / "running", scheme)
    _plant(_env(cache / "archive-v0" / "a", scheme), ("db", "token"), mtime=2_000, label="a")
    _plant(_env(cache / "archive-v0" / "b", scheme), mtime=1_000, label="b")
    _plant(_env(cache / "archive-v0" / "c", scheme), ("client", "db"), mtime=3_000, label="c")

    assert _labels(_plan(module_file, home)) == ["a-db", "a-token"]


@pytest.mark.parametrize(
    "names, expected",
    [(("client", "db"), ["b-db", "b-client"]), (("db",), ["b-db"])],
    ids=["no-token-anywhere", "no-token-or-client-anywhere"],
)
def test_without_tokens_the_newest_client_file_then_the_newest_database_decides(
    tmp_path, home, names, expected
):
    cache = _cache(tmp_path)
    module_file = _env(cache / "archive-v0" / "running")
    _plant(_env(cache / "archive-v0" / "a"), names, mtime=1_000, label="a")
    _plant(_env(cache / "archive-v0" / "b"), names, mtime=2_000, label="b")

    assert _labels(_plan(module_file, home)) == expected


def test_the_source_is_chosen_only_by_the_parts_still_open(tmp_path, home):
    """With the sign-in done, a sibling's newer token says nothing about where the cache is."""
    cache = _cache(tmp_path)
    module_file = _env(cache / "archive-v0" / "running")
    _plant(_env(cache / "archive-v0" / "a"), ("token",), mtime=2_000, label="a")
    _plant(_env(cache / "archive-v0" / "b"), ("db",), mtime=1_000, label="b")
    marker = _new(home)["config_marker"]
    marker.parent.mkdir(parents=True)
    marker.write_text("")

    assert _labels(_plan(module_file, home)) == ["b-db"]


def test_a_tie_is_broken_by_the_path(tmp_path, home):
    cache = _cache(tmp_path)
    module_file = _env(cache / "archive-v0" / "running")
    for name in ("a", "b"):
        _plant(_env(cache / "archive-v0" / name), mtime=1_000, label=name)

    assert _labels(_plan(module_file, home))[0] == "b-db"


# --- Sources that are not moved --------------------------------------------


@skip_non_posix
@pytest.mark.parametrize(
    "case, parts",
    [
        ("regular", {"cache": ("move", None), "sign-in": ("move", None)}),
        (
            "token-is-a-symlink",
            {"cache": ("move", None), "sign-in": ("refused", "a file there is a symlink")},
        ),
        (
            "database-is-a-symlink",
            {"cache": ("refused", "a file there is a symlink"), "sign-in": ("move", None)},
        ),
        (
            "token-is-a-directory",
            {"cache": ("move", None), "sign-in": ("refused", "a file there is not a regular file")},
        ),
        (
            "owned-by-another-user",
            {
                "cache": ("refused", "a file there belongs to another user"),
                "sign-in": ("refused", "a file there belongs to another user"),
            },
        ),
        (
            "folder-owned-by-another-user",
            {"cache": ("move", None), "sign-in": ("refused", "its folder belongs to another user")},
        ),
        (
            "folder-writable-by-anyone",
            {
                "cache": ("move", None),
                "sign-in": ("refused", "its folder can be written by any user"),
            },
        ),
        (
            "folder-writable-by-the-group",
            {
                "cache": ("move", None),
                "sign-in": (
                    ("refused", "its folder can be written by others in its group")
                    if _MACOS
                    else ("move", None)
                ),
            },
        ),
        (
            "token-writable-by-anyone",
            {
                "cache": ("move", None),
                "sign-in": ("refused", "a file there can be written by any user"),
            },
        ),
        (
            "folder-writable-by-the-group-on-macos",
            {
                "cache": ("move", None),
                "sign-in": ("refused", "its folder can be written by others in its group"),
            },
        ),
        (
            "token-writable-by-the-group",
            {
                "cache": ("move", None),
                "sign-in": (
                    ("refused", "a file there can be written by others in its group")
                    if _MACOS
                    else ("move", None)
                ),
            },
        ),
        (
            "token-writable-by-the-group-on-macos",
            {
                "cache": ("move", None),
                "sign-in": ("refused", "a file there can be written by others in its group"),
            },
        ),
    ],
)
def test_a_source_that_could_be_planted_is_not_moved_and_only_its_part_stops(
    tmp_path, home, monkeypatch, case, parts
):
    module_file = _env(tmp_path / "env")
    root = _plant(module_file)
    uid = _UID
    if case == "token-is-a-directory":
        (root / _REL["token"]).unlink()
        (root / _REL["token"]).mkdir()
    elif case == "token-is-a-symlink":
        (tmp_path / "elsewhere").write_text("planted")
        (root / _REL["token"]).unlink()
        (root / _REL["token"]).symlink_to(tmp_path / "elsewhere")
    elif case == "database-is-a-symlink":
        (tmp_path / "elsewhere.db").write_text("planted")
        (root / _REL["db"]).unlink()
        (root / _REL["db"]).symlink_to(tmp_path / "elsewhere.db")
    elif case == "owned-by-another-user":
        uid = _UID + 1
    elif case == "folder-owned-by-another-user":
        monkeypatch.setattr(config, "os", _ForeignFolder(config.os, root / "config"))
    elif case == "folder-writable-by-anyone":
        os.chmod(root / "config", 0o777)
    elif case == "folder-writable-by-the-group":
        os.chmod(root / "config", 0o775)
    elif case == "token-writable-by-anyone":
        os.chmod(root / _REL["token"], 0o666)
    elif case == "folder-writable-by-the-group-on-macos":
        # Everyone's primary group there is `staff`.
        monkeypatch.setattr(config, "_GROUP_IS_SHARED", True)
        os.chmod(root / "config", 0o775)
    elif case == "token-writable-by-the-group":
        os.chmod(root / _REL["token"], 0o660)
    elif case == "token-writable-by-the-group-on-macos":
        monkeypatch.setattr(config, "_GROUP_IS_SHARED", True)
        os.chmod(root / _REL["token"], 0o660)

    plan = _plan(module_file, home, uid=uid)

    assert _parts(plan) == parts
    assert all(p.moves == () for p in plan.parts if p.status == "refused")


def test_where_files_have_no_owners_only_what_kind_of_file_it_is_is_checked(tmp_path, home):
    """As on Windows, where the planner is given no uid."""
    module_file = _env(tmp_path / "env")
    root = _plant(module_file)
    (root / _REL["token"]).unlink()
    (root / _REL["token"]).mkdir()

    plan = _plan(module_file, home, uid=None)

    assert plan.uid is None
    assert _parts(plan) == {
        "cache": ("move", None),
        "sign-in": ("refused", "a file there is not a regular file"),
    }


@skip_non_posix
def test_a_part_left_where_it_is_names_its_old_files(tmp_path, home):
    module_file = _env(tmp_path / "env")
    root = _plant(module_file, ("client", "token"))
    os.chmod(root / "config", 0o777)
    _database(root / _REL["db"], ["a fictional row"])
    _database(_new(home)["db"], ["another fictional row"])

    parts = {p.name: p for p in _plan(module_file, home).parts}

    assert parts["sign-in"].status == "refused"
    assert parts["sign-in"].sources == (root / _REL["client"], root / _REL["token"])
    assert (parts["cache"].status, parts["cache"].reason) == ("refused", config.ANOTHER_SIGN_IN)
    assert parts["cache"].sources == (root / _REL["db"],)


# --- An old cache merged into one at the destination -------------------------


@skip_non_posix
def test_a_source_that_could_be_planted_is_refused_before_any_merge(tmp_path, home):
    module_file = _env(tmp_path / "env")
    root = _plant(module_file, ("db",))
    os.chmod(root / _REL["db"], 0o666)
    _database(_new(home)["db"], ["a fictional row"])
    assert _parts(_plan(module_file, home)) == {
        "cache": ("refused", "a file there can be written by any user")
    }


@pytest.mark.parametrize("destination", ["absent", "holding-data"])
def test_an_old_cache_sqlite_cannot_read_is_left_alone_and_the_sign_in_still_moves(
    tmp_path, home, destination
):
    module_file = _env(tmp_path / "env")
    root = _plant(module_file)
    (root / _REL["db"]).write_bytes(b"this is not a database")
    if destination == "holding-data":
        _database(_new(home)["db"], ["a fictional row"])

    plan = _plan(module_file, home)

    assert _parts(plan) == {"cache": ("unreadable", config.UNREADABLE), "sign-in": ("move", None)}
    (cache,) = [p for p in plan.parts if p.name == "cache"]
    assert (cache.moves, cache.sources) == ((), (root / _REL["db"],))


def _merge_beside(tmp_path, home, token):
    """A plan for an old cache beside a new one holding data, its environment's token as given."""
    module_file = _env(tmp_path / "env")
    root = _plant(module_file, ("db",))
    _database(_new(home)["db"], ["a fictional row"])
    live = _new(home)["token"]
    live.parent.mkdir(parents=True)
    live.write_text("current")
    old_token = root / _REL["token"]
    old_token.parent.mkdir(parents=True, exist_ok=True)
    if token == "its-own":
        old_token.write_text("another")
    elif token == "the-move-s-link":
        old_token.symlink_to(live)
    elif token == "a-link-elsewhere":
        (tmp_path / "elsewhere").write_text("another")
        old_token.symlink_to(tmp_path / "elsewhere")
    return _plan(module_file, home), root


@pytest.mark.parametrize(
    "token, status",
    [
        ("absent", ("merge", None)),
        pytest.param("the-move-s-link", ("merge", None), marks=skip_non_posix),
        ("its-own", ("refused", config.ANOTHER_SIGN_IN)),
        pytest.param("a-link-elsewhere", ("refused", config.ANOTHER_SIGN_IN), marks=skip_non_posix),
    ],
)
def test_an_old_cache_is_merged_only_where_its_environment_has_no_sign_in_of_its_own(
    tmp_path, home, token, status
):
    """A token file of its own there may be another Withings account's."""
    plan, root = _merge_beside(tmp_path, home, token)
    assert _parts(plan) == {"cache": status, "sign-in": ("done", None)}
    (cache,) = [p for p in plan.parts if p.name == "cache"]
    assert cache.sources == (root / _REL["db"],)
    assert cache.replaces is None


def test_with_the_config_folder_fallen_back_the_token_in_use_is_not_another_sign_in(tmp_path, home):
    """The token in use then sits in the old environment itself."""
    module_file = _env(tmp_path / "env")
    root = _plant(module_file, ("db", "client", "token"))
    _database(_new(home)["db"], ["a fictional row"])
    layout = config.Layout(True, root / "config", _new(home)["db"], True, True, True, False)

    plan = config.plan_migration(module_file, layout, _UID)

    assert _parts(plan) == {"cache": ("merge", None)}


@skip_non_posix
@pytest.mark.parametrize(
    "newest, status",
    [("moved-from", ("merge", None)), ("another-sign-in", ("refused", config.ANOTHER_SIGN_IN))],
)
def test_under_uvx_the_newest_cache_is_the_only_one_considered_for_a_merge(
    tmp_path, home, newest, status
):
    """With the sign-in moved, the sibling holding the newest cache is the source.

    Most often that is the environment the sign-in was moved from, whose token
    is now the move's link. A sibling holding a newer cache beside a token of its
    own is refused, and the other is not looked at.
    """
    cache = _cache(tmp_path)
    module_file = _env(cache / "archive-v0" / "running")
    new = _new(home)
    _database(new["db"], ["a fictional row"])
    new["token"].parent.mkdir(parents=True)
    new["token"].write_text("current")
    new["config_marker"].write_text("")
    times = {"moved-from": 1_000, "another-sign-in": 2_000}
    if newest == "moved-from":
        times = {"moved-from": 2_000, "another-sign-in": 1_000}
    roots = {}
    for label in times:
        roots[label] = _plant(_env(cache / "archive-v0" / label), ("db",), times[label], label)
        token = roots[label] / _REL["token"]
        token.parent.mkdir()
        if label == "moved-from":
            token.symlink_to(new["token"])
        else:
            token.write_text("another")

    plan = _plan(module_file, home)

    assert _parts(plan) == {"cache": status}
    (part,) = plan.parts
    assert part.sources == (roots[newest] / _REL["db"],)


class _ForeignFolder:
    """`os` as the planner sees it, but with one folder owned by somebody else.

    Building that for real needs root.
    """

    def __init__(self, real, folder):
        self._real = real
        self._folder = Path(folder)

    def __getattr__(self, name):
        return getattr(self._real, name)

    def stat(self, path, *args, **kwargs):
        result = self._real.stat(path, *args, **kwargs)
        if Path(path) != self._folder:
            return result
        values = list(result)
        values[stat.ST_UID] = result.st_uid + 1
        return os.stat_result(values)


class _CannotLook:
    """`os` as the planner sees it, but refusing to look at one path."""

    def __init__(self, real, path):
        self._real = real
        self._path = Path(path)
        self.seen = []

    def __getattr__(self, name):
        return getattr(self._real, name)

    def stat(self, path, *args, **kwargs):
        if Path(path) == self._path:
            self.seen.append(path)
            raise PermissionError("denied")
        return self._real.stat(path, *args, **kwargs)
