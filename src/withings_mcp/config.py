"""Configuration paths and constants, and how a stored credential is read.

`auth` and `doctor` both judge the token file, and `doctor` may not import `auth`.

Where the files live is decided once, at import, and read-only: every module
binds these paths by value, so a later decision would not reach them all.
"""

import fnmatch
import math
import os
import sqlite3
import stat
import sys
from contextlib import closing
from pathlib import Path
from typing import NamedTuple
from urllib.parse import quote

CONFIG_DIR_VARIABLE = "WITHINGS_MCP_CONFIG_DIR"
DB_PATH_VARIABLE = "WITHINGS_MCP_DB_PATH"
_NAME = "withings-mcp"
_DB_NAME = "withings.db"
_SITE_DIRS = {"site-packages", "dist-packages"}


class Layout(NamedTuple):
    installed: bool
    config_dir: Path
    db_path: Path
    config_dir_is_default: bool
    db_path_is_default: bool
    # An installed default could not be used, so the old location is.
    config_fell_back: bool
    db_fell_back: bool

    @property
    def fell_back(self):
        return self.config_fell_back or self.db_fell_back


def old_root(module_file) -> Path:
    """Where releases up to 0.11.0 kept both files: beside the package's parent."""
    return Path(module_file).resolve().parent.parent.parent


def _in_uv_bucket(path):
    return any(
        fnmatch.fnmatch(p.name, "archive-v*") and os.path.isfile(p.parent / "CACHEDIR.TAG")
        for p in path.parents
    )


def is_installed(module_file) -> bool:
    """Whether the package sits in an installed tree rather than in a checkout.

    Installed needs `site-packages` or `dist-packages` above the package, and
    the resolved package there too, or resolving into a uv cache bucket, which
    is where uv's symlink link mode points. Anything else counts as a checkout,
    so a layout nobody foresaw moves nothing.
    """
    module_file = Path(module_file)
    if module_file.parent.parent.name not in _SITE_DIRS:
        return False
    resolved = module_file.resolve()
    if resolved.parent.parent.name not in _SITE_DIRS and not _in_uv_bucket(resolved):
        return False
    return not os.path.exists(old_root(module_file) / "pyproject.toml")


def _creatable(directory: Path) -> bool:
    """Whether this user can write the directory, or create it.

    Decided on POSIX only: on Windows `os.access` ignores ACLs.
    """
    probe = directory
    while not os.path.exists(probe):
        if probe.parent == probe:
            return False
        probe = probe.parent
    return os.path.isdir(probe) and os.access(probe, os.W_OK | os.X_OK)


def resolve_layout(module_file, home, environ) -> Layout:
    """Where the files live, from explicit roots. `home` is None when unusable.

    A variable counts as set when present, even empty.
    """
    installed = is_installed(module_file)
    root = old_root(module_file)
    old_config, old_db = root / "config", root / _DB_NAME
    config_dir, db_path = old_config, old_db
    config_default = CONFIG_DIR_VARIABLE not in environ
    db_default = DB_PATH_VARIABLE not in environ
    config_fell_back = db_fell_back = False
    if installed and home is None:
        config_fell_back, db_fell_back = config_default, db_default
    elif installed:
        config_dir = home / ".config" / _NAME
        db_path = home / ".local" / "share" / _NAME / _DB_NAME
        if config_default and not _creatable(config_dir):
            config_dir, config_fell_back = old_config, True
        if db_default and not _creatable(db_path.parent):
            db_path, db_fell_back = old_db, True
    return Layout(
        installed,
        config_dir if config_default else Path(environ[CONFIG_DIR_VARIABLE]),
        db_path if db_default else Path(environ[DB_PATH_VARIABLE]),
        config_default,
        db_default,
        config_fell_back,
        db_fell_back,
    )


def _home():
    try:
        home = Path.home()
    except Exception:
        return None
    return home if home.is_absolute() else None


def make_private_dir(path):
    """Create a missing directory 0700, leaving an existing one as it is.

    Windows ignores the mode and governs access by inherited ACLs.
    """
    if not os.path.isdir(path):
        os.makedirs(path, mode=0o700, exist_ok=True)


MARKER_NAME = ".migrated"
# Where each file sat under the old location, in the order a move places them.
_OLD_FILES = {
    "db": Path(_DB_NAME),
    "client": Path("config") / "withings_client.json",
    "token": Path("config") / "withings_tokens.json",
}


class Part(NamedTuple):
    """One of the two things a plan moves, each on its own: the sign-in, or the cache."""

    name: str
    # "move": place `moves`, then write the marker. "done": nothing to move,
    # write the marker. "refused": leave the files found, for `reason`.
    # "waiting": the destination already holds a cache with data, or, when
    # `reason` is CANNOT_FILL, something not read as an empty cache, so the old one
    # stays where it is and no marker is written.
    status: str
    # (kind, source, destination) in the order they are placed; kind is
    # "db", "client" or "token".
    moves: tuple
    marker: Path
    reason: str | None = None
    # The identity of the database found holding nothing at the cache's
    # destination, which is filled in place; None if there was none.
    replaces: tuple | None = None
    # The old files a refused or waiting part leaves where they are.
    sources: tuple = ()


class Plan(NamedTuple):
    parts: tuple
    # The owner the sources must have, or None where files have no owners.
    uid: int | None


def _uv_cache(module_file):
    """The uv cache root, when the package runs from an environment in one of its buckets."""
    lib = Path(module_file).parent.parent.parent
    if lib.name == "Lib":
        env = lib.parent
    elif lib.name.startswith("python") and lib.parent.name == "lib":
        env = lib.parent.parent
    else:
        return None
    cache = env.parent.parent
    if fnmatch.fnmatch(env.parent.name, "archive-v*") and os.path.isfile(cache / "CACHEDIR.TAG"):
        return cache
    return None


def _found(root, wanted):
    """The old files under `root`, for a {name: destination} map.

    The link a move leaves behind, pointing at its destination, is not a file
    to move: otherwise deleting the destination later would make every start
    refuse it as a symlink.
    """
    found = {}
    for name, destination in wanted.items():
        path = root / _OLD_FILES[name]
        moved = os.path.islink(path) and os.path.realpath(path) == os.path.realpath(destination)
        if os.path.lexists(path) and not moved:
            found[name] = path
    return found


def _siblings(module_file, names):
    """The uv cache environments holding this package's old files.

    The running environment is not left out: its own old files, if any, were
    looked for first.
    """
    cache = _uv_cache(module_file)
    if cache is None:
        return []
    candidates = []
    for sibling in sorted(cache.glob("archive-v*/*")):
        for dist in [
            *sibling.glob("lib/python*/site-packages/withings_mcp-*.dist-info"),
            *sibling.glob("Lib/site-packages/withings_mcp-*.dist-info"),
        ]:
            found = _found(dist.parent.parent, names)
            if found:
                candidates.append(found)
    return candidates


def _newest(candidates):
    """The candidate with the newest token, else client file, else database."""
    for name in ("token", "client", "db"):
        holding = [c for c in candidates if name in c]
        if holding:
            return max(holding, key=lambda c: (os.lstat(c[name]).st_mtime, str(c[name])))
    return None


# On macOS everyone's primary group is `staff`, so a group-writable file or
# folder there can be written by every user.
_GROUP_IS_SHARED = sys.platform == "darwin"


def _refusal(paths, uid):
    """Why these files must not be moved, or None. `uid` is None where there are no owners."""
    for path in paths:
        info = os.lstat(path)
        if stat.S_ISLNK(info.st_mode):
            return "a file there is a symlink"
        if not stat.S_ISREG(info.st_mode):
            return "a file there is not a regular file"
        if uid is None:
            continue
        folder = os.stat(path.parent)
        if info.st_uid != uid:
            return "a file there belongs to another user"
        if info.st_mode & stat.S_IWOTH:
            return "a file there can be written by any user"
        if _GROUP_IS_SHARED and info.st_mode & stat.S_IWGRP:
            return "a file there can be written by others in its group"
        if folder.st_uid != uid:
            return "its folder belongs to another user"
        if folder.st_mode & stat.S_IWOTH:
            return "its folder can be written by any user"
        if _GROUP_IS_SHARED and folder.st_mode & stat.S_IWGRP:
            return "its folder can be written by others in its group"
    return None


def holds_no_rows(conn):
    """Whether a database holds no data, as `get_db` leaves a new one.

    `sync_log` does not count: it records attempts, such as the failure a sync
    turned away by the move lock writes there, not anything from Withings.
    """
    tables = conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' "
        "AND name != 'sync_log'"
    ).fetchall()
    for (table,) in tables:
        quoted = '"' + table.replace('"', '""') + '"'
        if conn.execute(f"SELECT 1 FROM {quoted} LIMIT 1").fetchone():
            return False
    return True


CANNOT_FILL = "the file there could not be read as an empty cache"


def identity(info):
    """Which file a stat result describes: its device and inode."""
    return info.st_dev, info.st_ino


def _in_wal_mode(path):
    """Whether the database at `path` is in WAL mode, read from its header.

    Read without SQLite, which would make a log and an index beside it.
    """
    fd = os.open(path, os.O_RDONLY | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_BINARY", 0))
    try:
        return os.read(fd, 20)[18:20] == b"\x02\x02"
    finally:
        os.close(fd)


def _fillable(path):
    """The identity of the database at `path` if it holds no data, else None and why not.

    Read-only. The reason is None when it holds data, and CANNOT_FILL when it
    is not a regular file, as SQLite waits on a pipe for a writer, is in WAL
    mode, where a fill abandoned part-way can leave a log that SQLite replays
    over the next database placed there, or cannot be looked at or read,
    which includes one a sync holds locked past SQLite's wait. A link is
    followed, as SQLite follows it.
    """
    try:
        info = os.stat(path)
        if not stat.S_ISREG(info.st_mode) or _in_wal_mode(path):
            return None, CANNOT_FILL
        uri = f"file:{quote(os.fsencode(path))}?mode=ro"
        with closing(sqlite3.connect(uri, uri=True)) as conn:
            return (identity(info), None) if holds_no_rows(conn) else (None, None)
    except (OSError, sqlite3.Error):
        return None, CANNOT_FILL


def plan_migration(module_file, layout, uid):
    """What to move from a previous install's location, part by part, or None.

    Reads only. `layout` is the one the modules were given at import, so a
    plan never moves files somewhere this run is not reading. A part whose
    marker exists, or whose path a variable sets or fell back, is left out.
    Every file comes from one source, but each part succeeds or fails alone.
    """
    if not layout.installed:
        return None
    root = old_root(module_file)
    destinations = {
        "db": layout.db_path,
        "client": layout.config_dir / _OLD_FILES["client"].name,
        "token": layout.config_dir / _OLD_FILES["token"].name,
    }
    # The last name of each part is the file that decides it.
    db_moves = layout.db_path_is_default and not layout.db_fell_back
    config_moves = layout.config_dir_is_default and not layout.config_fell_back
    candidates = [("cache", db_moves, ("db",)), ("sign-in", config_moves, ("client", "token"))]
    open_parts = []
    for name, eligible, names in candidates:
        marker = destinations[names[-1]].parent / MARKER_NAME
        if eligible and not os.path.exists(marker):
            open_parts.append((name, names, marker))
    if not open_parts:
        return None

    wanted = {n: destinations[n] for _, names, _ in open_parts for n in names}
    source = _found(root, wanted) or _newest(_siblings(module_file, wanted)) or {}
    parts = []
    for name, names, marker in open_parts:
        found = {n: source[n] for n in names if n in source}
        # One look per path: a file appearing between two would make a cache
        # with old files found "done", and its marker would strand the old file.
        present = {n: os.path.exists(destinations[n]) for n in names}
        arrived = present[names[-1]]
        if (arrived and name == "sign-in") or (arrived and not found):
            parts.append(Part(name, "done", (), marker))
            continue
        if not found:
            continue
        replaces, reason = _fillable(destinations["db"]) if arrived else (None, None)
        if arrived and replaces is None:
            left = tuple(found.values())
            parts.append(Part(name, "waiting", (), marker, reason, sources=left))
            continue
        moves = tuple(
            (n, found[n], destinations[n])
            for n in names
            if n in found and (replaces or not present[n])
        )
        reason = _refusal([path for _, path, _ in moves], uid)
        if reason:
            left = tuple(path for _, path, _ in moves)
            parts.append(Part(name, "refused", (), marker, reason, sources=left))
        else:
            parts.append(Part(name, "move" if moves else "done", moves, marker, None, replaces))
    return Plan(tuple(parts), uid) if parts else None


_LAYOUT = resolve_layout(Path(__file__), _home(), os.environ)


def pending_migration():
    """The move this installation would make now, planned against its own layout."""
    return plan_migration(Path(__file__), _LAYOUT, os.getuid() if hasattr(os, "getuid") else None)


INSTALLED = _LAYOUT.installed
# As under uvx: the interpreter sits in a cache a clean deletes.
RUNS_FROM_UV_CACHE = _uv_cache(Path(__file__)) is not None
CONFIG_DIR_FELL_BACK = _LAYOUT.config_fell_back
DB_PATH_FELL_BACK = _LAYOUT.db_fell_back
FELL_BACK = _LAYOUT.fell_back
CONFIG_DIR = _LAYOUT.config_dir
DB_PATH = _LAYOUT.db_path
CONFIG_DIR_IS_DEFAULT = _LAYOUT.config_dir_is_default
DB_PATH_IS_DEFAULT = _LAYOUT.db_path_is_default


def fell_back_folders():
    """Each default folder this run could not use, with the variable that sets it instead."""
    folders = [
        (CONFIG_DIR_FELL_BACK, f"~/.config/{_NAME}", CONFIG_DIR_VARIABLE),
        (DB_PATH_FELL_BACK, f"~/.local/share/{_NAME}", DB_PATH_VARIABLE),
    ]
    return [(folder, variable) for fell_back, folder, variable in folders if fell_back]


# Credential files
WITHINGS_CLIENT_PATH = CONFIG_DIR / "withings_client.json"
WITHINGS_TOKENS_PATH = CONFIG_DIR / "withings_tokens.json"

# Withings API endpoints
WITHINGS_AUTH_URL = "https://account.withings.com/oauth2_user/authorize2"
WITHINGS_TOKEN_URL = "https://wbsapi.withings.net/v2/oauth2"
WITHINGS_MEASURE_URL = "https://wbsapi.withings.net/measure"
WITHINGS_MEASURE_V2_URL = "https://wbsapi.withings.net/v2/measure"
WITHINGS_SLEEP_V2_URL = "https://wbsapi.withings.net/v2/sleep"
WITHINGS_HEART_V2_URL = "https://wbsapi.withings.net/v2/heart"
WITHINGS_USER_V2_URL = "https://wbsapi.withings.net/v2/user"

# OAuth
WITHINGS_SCOPES = "user.info,user.metrics,user.activity"
WITHINGS_CALLBACK_PORT = 8585
WITHINGS_REDIRECT_URI = f"http://localhost:{WITHINGS_CALLBACK_PORT}"


def is_token(value) -> bool:
    """Whether this is a string of RFC 6749's VSCHAR characters, printable ASCII, and not blank."""
    return (
        isinstance(value, str) and value.isascii() and value.isprintable() and bool(value.strip())
    )


def token_expiry(tokens) -> float:
    """The stored expiry, or 0 when it is unusable.

    A hand-edited or half-repaired expiry that is not a finite number counts as
    expired, so a refresh decides.
    """
    value = tokens.get("expires_at", 0)
    if not isinstance(value, (int, float)) or isinstance(value, bool):
        return 0
    try:
        return value if math.isfinite(value) else 0
    except OverflowError:
        return 0
