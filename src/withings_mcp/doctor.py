"""Preflight diagnostic: report what is wrong with a setup, and how to fix it.

Every check reads only, and makes no API call. Two consequences are load-bearing
rather than incidental:

- Nothing is opened through `db.get_db()`, which creates the database if it is
  absent. Doing so would manufacture an empty database at the resolved path and
  destroy the evidence for the misconfigured-path and stale-cache checks - the
  two this command exists for. The database is opened read-only throughout, so
  on a database in WAL mode SQLite may still create the `-wal` and `-shm` side
  files; the cache itself is never altered.
- No credential value is ever placed in a finding. The report is meant to be
  read out or pasted into a bug report, so files are described by shape -
  present, parseable, which fields are set - and never by content. It does name
  the resolved paths, which carry the user's home directory, because a wrong
  path is the fault this command most often has to show.

Of this package only `config` and `db` are imported: nothing here calls
`auth.refresh_token`, which sends the stored refresh token and rewrites the
token file, or `migrate`, which moves a previous install's files. A diagnostic
that did either could disturb whichever host legitimately owns the credentials.
A pending move is planned, read-only, and reported.
"""

import json
import os
import socket
import sqlite3
import sys
import time
from contextlib import closing
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from pathlib import Path
from urllib.parse import quote

from . import config, db

OK = "ok"
WARN = "warn"
FAIL = "fail"

_SEVERITY_MARK = {OK: "ok  ", WARN: "warn", FAIL: "FAIL"}

# A cache older than this has stopped updating rather than merely lagging. The
# server syncs at most once a day per type, so three days without a new row is
# past what a missed run or a day away from the scales explains.
_CACHE_STALE_AFTER = timedelta(days=3)


@dataclass
class Finding:
    name: str
    severity: str
    detail: str
    fix: str | None = None


def _open_db_readonly(path: Path) -> closing:
    """Open the database with no possibility of creating or altering it.

    The path is percent-encoded because this is a URI, not a filename: an
    unescaped `#` would start a fragment, so `?mode=ro` would land inside it and
    be silently ignored - handing back a writable connection to a truncated
    path. `quote` leaves `/` alone and escapes `#` and `?`.

    Encoding via `os.fsencode` rather than passing the str: a filename holding
    non-UTF-8 bytes arrives as surrogate escapes, which `quote` refuses. Going
    through bytes round-trips those unchanged. `Path.as_uri()` is not usable at
    all here - it rejects relative paths, and WITHINGS_MCP_DB_PATH may be one.
    """
    conn = sqlite3.connect(f"file:{quote(os.fsencode(path))}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    return closing(conn)


def _reference_schema() -> dict[str, set[str]]:
    """Tables and columns this version expects, read from db.SCHEMA itself.

    Built by running the real schema into an in-memory database rather than
    restating a column list, so it cannot drift from the code.
    """
    conn = sqlite3.connect(":memory:")
    try:
        conn.executescript(db.SCHEMA)
        tables = [
            r[0]
            for r in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
            )
        ]
        return {t: {r[1] for r in conn.execute(f"PRAGMA table_info('{t}')")} for t in tables}
    finally:
        conn.close()


def _describe_path_source(variable: str, is_default: bool, fell_back: bool, path: Path) -> str:
    """Say where a path came from, as config decided it at import.

    An empty variable is still an override: it resolves to `Path("")`, the
    working directory. Reporting that as the default would send the reader
    looking for the wrong fault.
    """
    if fell_back:
        return "the old location in this environment, as the home folder could not take it"
    if is_default:
        return f"default for {'an installed package' if config.INSTALLED else 'a source checkout'}"
    if path == Path(""):
        return f"${variable} is set, and resolves to the working directory"
    return f"from ${variable}"


_UNPLANNED = object()
# What `_plan` answered for this run, which every check reads.
_plan_for_run = _UNPLANNED


def _plan():
    """(the pending move or None, None), or (None, the type of what planning raised).

    Only the type: a message could carry a path, and the report is pasted.
    """
    try:
        return config.pending_migration(), None
    except Exception as e:
        return None, type(e).__name__


def _planned():
    return _plan_for_run if _plan_for_run is not _UNPLANNED else _plan()


def _pending():
    """The move from a previous install the next start would make, or None.

    A planner that fails costs the checks that use it nothing: `check_environment`
    reports the failure once.
    """
    return _planned()[0]


def _will_be_moved_to(path) -> bool:
    plan = _pending()
    return plan is not None and any(
        dst == path for part in plan.parts if part.status == "move" for _, _, dst in part.moves
    )


def _arriving(name, path):
    return Finding(
        name,
        OK,
        f"{path.name} is not at {path} yet; the next start of the server, `auth` or "
        "`sync` moves it there from a previous install.",
    )


def _timestamp_or_none(value) -> datetime | None:
    """Convert an epoch-seconds value, or None if it is not one.

    Out-of-range values return None rather than raising, and they are not
    exotic: a token written with milliseconds instead of seconds lands tens of
    thousands of years out. A diagnostic must report that, not die on it.

    Naive on purpose, and the only conversion here that is: the result is
    printed for a person reading a terminal, so their own zone is the useful
    one. A source-reading test in `tests/test_query_tools.py` requires every
    other conversion in the package to name a zone and exempts this one by
    function name, so moving it fails that test rather than widening the
    exemption.
    """
    if not isinstance(value, (int, float)) or isinstance(value, bool):
        return None
    try:
        return datetime.fromtimestamp(value)
    except (ValueError, OverflowError, OSError):
        return None


def check_environment() -> list[Finding]:
    config_source = _describe_path_source(
        config.CONFIG_DIR_VARIABLE,
        config.CONFIG_DIR_IS_DEFAULT,
        config.CONFIG_DIR_FELL_BACK,
        config.CONFIG_DIR,
    )
    db_source = _describe_path_source(
        config.DB_PATH_VARIABLE, config.DB_PATH_IS_DEFAULT, config.DB_PATH_FELL_BACK, config.DB_PATH
    )
    findings = [
        Finding("config path", OK, f"{config.CONFIG_DIR} ({config_source})"),
        Finding("database path", OK, f"{config.DB_PATH} ({db_source})"),
    ]
    if config.FELL_BACK:
        fell_back = config.fell_back_folders()
        folders = " or ".join(folder for folder, _ in fell_back)
        variables = " and ".join(variable for _, variable in fell_back)
        findings.append(
            Finding(
                "location",
                WARN,
                f"{folders} could not be used, so the old location in this environment is used.",
                f"Let this user create or write {'it' if len(fell_back) == 1 else 'them'}, "
                f"or set {variables} to where the files should go.",
            )
        )
    plan, failed = _planned()
    if failed:
        findings.append(
            Finding(
                "previous install",
                FAIL,
                f"Could not look for files a previous install left ({failed}), so nothing "
                "it left is moved.",
                "Check that this user can read the folder the package is installed in and "
                "the folders above it. If that is not the cause, please report this as a bug.",
            )
        )
    for part in plan.parts if plan is not None else ():
        findings.extend(_describe_part(part))
    return findings


# Said only where the next sync is a type's first: `--days` reaches back on that
# sync alone, and every later one starts from the last that succeeded.
_FETCH_HISTORY = "run `withings-mcp sync --days N` to fetch N days of history"


def _tried(part):
    """Whether a start has already tried what this cache part plans, and it is still to do.

    A start that tries leaves `config.TRIED_NAME` in the cache's folder, holding
    what it tried on which old cache, and removes it once that succeeds. A sign
    left for another source or another try does not count. Read without
    following a link or blocking, and never shown. Not the lock file: 0.12.0
    left one at every start that planned.
    """
    if part.name != "cache" or part.status not in ("move", "merge"):
        return False
    expected = config.attempt_record(part.status, part.moves[0][1])
    sign = part.marker.parent / config.TRIED_NAME
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    try:
        fd = os.open(sign, flags | getattr(os, "O_BINARY", 0))
    except OSError:
        return False
    try:
        return os.read(fd, len(expected) + 1) == expected
    except OSError:
        return False
    finally:
        os.close(fd)


def _cannot_merge(part):
    """The previous install finding for a cache in use that lacks what the old one has.

    No release has made such a cache, so what it lacks is not named.
    """
    left = ", ".join(str(path) for path in part.sources)
    return Finding(
        "previous install",
        WARN,
        f"A previous install's cache at {left} is not merged into {config.DB_PATH}. "
        "The cache in use lacks a table or a column the old cache has. "
        "A merge would leave out what the old cache holds there. Neither cache is changed.",
        f"{_set_aside(config.DB_PATH)} Whatever the cache you moved holds stays in that "
        "file. That clears this warning.",
    )


def _cannot_merge_pending():
    plan = _pending()
    return plan is not None and any(
        part.status == "waiting" and part.reason == config.CANNOT_MERGE for part in plan.parts
    )


def _set_aside(path):
    """How to put aside a cache that cannot be used, keeping whatever it holds."""
    steps = f"Quit every MCP client, and move {path} out of its folder."
    plan = _pending()
    # Once the cache in use is out of the way, each of these brings the old one there whole.
    arriving = ("move", "merge", "waiting")
    if plan is not None and any(p.name == "cache" and p.status in arriving for p in plan.parts):
        return f"{steps} Start them again, and the next start brings the old cache there whole."
    # Before the clients start, as their first read syncs the default span and
    # `--days` reaches back on a type's first sync only.
    return (
        f"{steps} Then {_FETCH_HISTORY}, and start them again. Whatever the cache you moved "
        "holds stays in that file. Or restore the database from a backup."
    )


def _describe_part(part) -> list[Finding]:
    """What a previous install's sign-in or cache is waiting on, if anything."""
    left = ", ".join(str(path) for path in part.sources)
    if part.status == "refused" and part.reason == config.ANOTHER_SIGN_IN:
        token = part.sources[0].parent / "config" / "withings_tokens.json"
        return [
            Finding(
                "previous install",
                WARN,
                f"The cache from a previous install at {left} is not merged into "
                f"{config.DB_PATH}. Its environment holds a sign-in of its own at {token}, "
                "which may be for another Withings account. Neither cache is changed.",
                "If that sign-in is for the same Withings account as this one, delete "
                f"{token}, and the next start merges the cache. If it is for another "
                "account, move the old cache out of that folder and keep it apart. "
                "Either clears this warning.",
            )
        ]
    if part.status == "refused" and part.reason == config.IN_WAL_MODE:
        return [
            Finding(
                "previous install",
                WARN,
                f"The cache from a previous install is left at {left}, because it is in WAL "
                "mode, which no release of this server sets.",
                "Once nothing has it open, open it in the sqlite3 shell and run "
                "`PRAGMA journal_mode=DELETE;`. The next start then brings it here. Or move "
                "it out of that folder, with any file beside it whose name ends in `-wal`. "
                "Either clears this warning.",
            )
        ]
    if part.status == "refused" and part.name == "cache":
        # Never offered for deletion: deleting it would delete the history it holds.
        return [
            Finding(
                "previous install",
                WARN,
                f"The cache from a previous install is left at {left}, because {part.reason}.",
                "If you trust it, make it a regular file of your own, in a folder of your own "
                "that nobody else can write. The next start then brings it here. If you do not "
                "trust it, move it out of that folder. Either clears this warning, and whatever "
                "it holds stays in the file.",
            )
        ]
    if part.status == "refused":
        return [
            Finding(
                "previous install",
                WARN,
                f"The sign-in from a previous install is left at {left}, because {part.reason}.",
                "If you trust those files, move them to the paths above yourself. "
                "Otherwise delete them and run `withings-mcp auth`. Either clears this warning.",
            )
        ]
    if part.status == "unreadable":
        return [
            Finding(
                "previous install",
                WARN,
                f"The cache from a previous install at {left} is left where it is, because "
                "SQLite cannot read it or finds it damaged.",
                "Move it out of that folder to clear this warning. Whatever it holds stays in "
                "the file.",
            )
        ]
    if part.status == "waiting" and part.reason == config.CANNOT_MERGE:
        return [_cannot_merge(part)]
    if part.status == "waiting":
        return [
            Finding(
                "previous install",
                WARN,
                f"A previous install's cache at {left} is not brought across, because "
                f"{config.DB_PATH} could not be read as a cache. Perhaps it is not a regular "
                "file, or this user cannot look at it. Perhaps SQLite cannot read it, or it "
                "fails SQLite's quick check, or a sync held it locked. Neither cache is changed.",
                "If a sync was running, run this again once it has finished. Otherwise quit "
                f"every MCP client, and move {config.DB_PATH} out of its folder. Start them "
                "again, and the next start brings the old cache there whole. Either clears "
                "this warning.",
            )
        ]
    if _tried(part):
        old = part.moves[0][1]
        if part.status == "merge":
            detail = "merged into this one"
            # The cache in use has synced, so `--days` would reach back no further.
            way_out = (
                f"quit every MCP client, and move {config.DB_PATH} out of its folder. Start "
                "them again, and the next start brings the old cache there whole. Whatever "
                "the cache you moved holds stays in that file."
            )
        else:
            detail = "moved here"
            way_out = (
                f"quit every MCP client, and move {old} out of its folder. Then "
                f"{_FETCH_HISTORY}, and start them again. Whatever the old cache holds stays "
                "in that file."
            )
        return [
            Finding(
                "previous install",
                FAIL,
                f"The cache from a previous install at {old} is still to be {detail}: a start "
                "has already tried and could not.",
                "If another start is doing it now, run this again in a moment. Otherwise the "
                f"server's log says why at each start. If every start fails, {way_out}",
            )
        ]
    if part.status == "merge":
        return [
            Finding(
                "previous install",
                OK,
                f"The cache from a previous install at {left} will be merged into this one on "
                "the next start of the server, `auth` or `sync`.",
            )
        ]
    if part.status == "move":
        return [
            Finding(
                "previous install",
                OK,
                f"The {part.name} from a previous install will be moved here on the next "
                "start of the server, `auth` or `sync`.",
            )
        ]
    return []


def _check_client_file() -> list[Finding]:
    path = config.WITHINGS_CLIENT_PATH
    if not path.exists() and _will_be_moved_to(path):
        return [_arriving("app config", path)]
    if not path.exists():
        return [
            Finding(
                "app config",
                FAIL,
                f"No withings_client.json at {path}.",
                "Run `withings-mcp auth` to register your app and authorise access. "
                "If you set it up with WITHINGS_MCP_CONFIG_DIR set - a systemd unit "
                "does this - export the same value before running this command.",
            )
        ]

    try:
        data = json.loads(path.read_text())
    except (OSError, ValueError, RecursionError):
        return [
            Finding(
                "app config",
                FAIL,
                "withings_client.json is unreadable or malformed.",
                "Re-run `withings-mcp auth`.",
            )
        ]

    if not isinstance(data, dict):
        return [
            Finding(
                "app config",
                FAIL,
                "withings_client.json is malformed: expected an object.",
                "Re-run `withings-mcp auth`.",
            )
        ]

    # Withings is a confidential client: the secret is sent on every refresh, so
    # a file carrying only the id authorises once and then stops working.
    missing = [k for k in ("client_id", "client_secret") if not data.get(k)]
    if missing:
        return [
            Finding(
                "app config",
                FAIL,
                f"withings_client.json is missing: {', '.join(missing)}.",
                "Re-run `withings-mcp auth` and enter both values.",
            )
        ]

    return [Finding("app config", OK, "client id and secret present")]


def _check_token_file() -> list[Finding]:
    path = config.WITHINGS_TOKENS_PATH
    if not path.exists() and _will_be_moved_to(path):
        return [_arriving("credentials", path)]
    if not path.exists():
        return [
            Finding(
                "credentials",
                FAIL,
                f"No withings_tokens.json at {path}.",
                "Run `withings-mcp auth`.",
            )
        ]

    try:
        data = json.loads(path.read_text())
    except (OSError, ValueError, RecursionError):
        return [
            Finding(
                "credentials",
                FAIL,
                "withings_tokens.json is unreadable or malformed.",
                "Re-run `withings-mcp auth`.",
            )
        ]

    if not isinstance(data, dict):
        return [
            Finding(
                "credentials",
                FAIL,
                "withings_tokens.json is malformed: expected an object.",
                "Re-run `withings-mcp auth`.",
            )
        ]

    findings = []
    missing = [k for k in ("access_token", "refresh_token") if not config.is_token(data.get(k))]
    if missing == ["access_token"]:
        # A refresh answer can deliver only a refresh token, and this is what it
        # saves. The next call refreshes from it, so "auth" is the wrong remedy.
        findings.append(
            Finding("credentials", OK, "refresh token present; the next call refreshes from it")
        )
    elif missing:
        findings.append(
            Finding(
                "credentials",
                FAIL,
                f"withings_tokens.json is missing: {', '.join(missing)}.",
                "Re-run `withings-mcp auth`.",
            )
        )
    else:
        findings.append(Finding("credentials", OK, "access and refresh tokens present"))

    expires_at = data.get("expires_at")
    when = _timestamp_or_none(expires_at)
    has_access_token = config.is_token(data.get("access_token"))
    if has_access_token and when is None and config.token_expiry(data) > time.time():
        findings.append(
            Finding(
                "access token",
                WARN,
                "expires_at is a number too large to be a date, so the access token is "
                "sent until Withings rejects it and no refresh runs. A value in "
                "milliseconds rather than seconds does this.",
                "Re-run `withings-mcp auth`.",
            )
        )
    elif (not has_access_token or when is None) and config.is_token(data.get("refresh_token")):
        findings.append(
            Finding(
                "access token",
                OK,
                "the access token or its expiry cannot be used; the next call refreshes.",
            )
        )
    elif not has_access_token or when is None:
        findings.append(
            Finding(
                "access token",
                WARN,
                "the access token or its expiry cannot be used, and there is no refresh "
                "token to replace them with.",
                "Re-run `withings-mcp auth`.",
            )
        )
    elif expires_at < time.time():
        findings.append(
            Finding(
                "access token",
                OK,
                f"expired at {when:%Y-%m-%d %H:%M} - normal between syncs; Withings "
                "access tokens last three hours and are refreshed on the next call.",
            )
        )
    else:
        findings.append(Finding("access token", OK, f"valid until {when:%Y-%m-%d %H:%M}"))

    # The save follows a symlink and writes beside the file it points at.
    findings.extend(_check_token_file_writability(Path(os.path.realpath(path))))
    return findings


def _check_token_file_writability(path: Path) -> list[Finding]:
    """A refresh that cannot be saved leaves its token only in memory.

    A refresh may return a replacement refresh token. auth.py stores it when it
    passes `config.is_token` and otherwise keeps the existing one. If the save
    fails, the token it replaced may already be spent: a running server holds
    the replacement in memory and retries the save on each call, and loses it
    when it restarts.

    What the save needs is the DIRECTORY, not the file: auth.py follows any
    symlink, creates a temp file beside the target and renames it over, so it
    needs write and execute on the containing directory and nothing at all on
    the file itself. The caller passes the resolved path for that reason. A
    read-only file in a writable directory saves fine; a writable file in a
    read-only directory does not. Checking the file would report both backwards.
    """
    if os.access(path.parent, os.W_OK | os.X_OK):
        return []

    return [
        Finding(
            "credentials",
            FAIL,
            f"{path.parent} does not allow this user to create files in it, so a "
            "refreshed token cannot be saved. The save writes a new file in this "
            "directory and renames it over the old one, which needs both write and "
            "execute (search) permission on the directory - either one missing is "
            "enough. A refresh returns a replacement refresh token and the one it "
            "replaced may already be spent. A running server keeps the replacement "
            "in memory and retries the save on each call, and loses it when it "
            "restarts. Until a save succeeds, any other process using this file "
            "sends the spent token and is refused.",
            "Give the directory both write and execute permission for this user "
            "before the next sync runs. Fix the permissions rather than "
            "re-authorising, which needs the same save.",
        )
    ]


def check_credentials() -> list[Finding]:
    return _check_client_file() + _check_token_file()


def check_database() -> list[Finding]:
    path = config.DB_PATH
    if not path.exists() and _will_be_moved_to(path):
        return [_arriving("database", path)]
    if not path.exists():
        return [
            Finding(
                "database",
                WARN,
                f"No database at {path}. It is created on the first sync.",
                "Run `withings-mcp sync` to populate it, or check WITHINGS_MCP_DB_PATH "
                "points at the database you expect.",
            )
        ]

    # is_file() rather than not is_dir(): a FIFO passes the directory test and
    # then blocks the open forever, and a diagnostic that hangs is worse than
    # one that reports.
    if not path.is_file():
        return [
            Finding(
                "database",
                FAIL,
                f"{path} is not a regular file, so it cannot be a database.",
            )
        ]

    findings = []
    if not os.access(path, os.R_OK):
        # Reported before opening, because the open would fail with the same
        # error SQLite raises for a corrupt file - and that path recommends
        # setting the database aside, which would be the wrong advice here.
        return findings + [
            Finding(
                "database",
                FAIL,
                "Database exists but is not readable by this user. Nothing can be "
                "queried, and this says nothing about whether its contents are sound.",
                "Fix ownership/permissions. Do not delete it.",
            )
        ]

    # SQLite writes its rollback journal beside the database, so a writable file
    # in a read-only directory still fails every insert. Checking only the file
    # would miss precisely the case this finding describes.
    if not os.access(path, os.W_OK) or not os.access(path.parent, os.W_OK):
        findings.append(
            Finding(
                "database",
                WARN,
                "Database cannot be written by this user; queries will work but every "
                "sync will fail. SQLite needs to write both the database file and a "
                "journal in its directory.",
                "Fix ownership/permissions on the file and its directory, or run syncs "
                "as the owning user.",
            )
        )

    try:
        with _open_db_readonly(path) as conn:
            if conn.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
                return findings + [
                    Finding(
                        "database",
                        FAIL,
                        "Database fails its integrity check.",
                        _set_aside(path),
                    )
                ]
            findings.extend(_check_schema(conn, path))
            if _will_be_moved_to(path):
                findings.append(
                    Finding(
                        "cache",
                        OK,
                        "holds no data yet; the next start of the server, `auth` or `sync` "
                        "brings the previous install's cache across.",
                    )
                )
            else:
                findings.extend(_check_freshness(conn))
    except sqlite3.OperationalError:
        # Split from DatabaseError below on purpose. SQLite raises this when it
        # cannot open or read the file - locked by a running sync, or blocked by
        # permissions - which says nothing about the contents. Sharing the
        # corruption branch would tell a user with a healthy database to set it
        # aside.
        return findings + [
            Finding(
                "database",
                FAIL,
                f"{path} could not be opened. It may be locked by a sync running now, "
                "or unreadable by this user. Its contents are not implicated.",
                "Retry once any sync has finished, and check ownership/permissions.",
            )
        ]
    except sqlite3.DatabaseError:
        return findings + [
            Finding(
                "database",
                FAIL,
                f"{path} is not a readable SQLite database.",
                _set_aside(path),
            )
        ]

    return findings


def _check_schema(conn: sqlite3.Connection, path: Path) -> list[Finding]:
    """Separate drift the next ordinary open repairs from drift it does not.

    A whole missing table is recreated by get_db()'s `CREATE TABLE IF NOT
    EXISTS`, but empty: its type's sync log keeps its last success, and a sync
    starts from there, so the history it held is not fetched again. A missing
    column has no recovery at all: this server has no migration step, so the
    column stays missing and its inserts keep failing. Either way the way out is
    to move the cache aside. Where a previous install's cache waits on this one,
    the fix points to that finding, which says so.
    """
    expected = _reference_schema()
    present = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}

    absent, problems = [], []
    for table, columns in sorted(expected.items()):
        if table not in present:
            absent.append(table)
            continue
        actual = {r[1] for r in conn.execute(f"PRAGMA table_info('{table}')")}
        if columns - actual:
            problems.append(f"{table}.{'/'.join(sorted(columns - actual))}")

    # Where the previous install's cache waits on this drift, its finding has the
    # way out, and the old cache still holds those rows.
    if _cannot_merge_pending():
        fix = "The previous install finding above says how to bring the old cache's rows here."
    else:
        fix = _set_aside(path)
    findings = []
    if problems:
        findings.append(
            Finding(
                "schema",
                FAIL,
                f"The database lacks columns this version uses: {', '.join(problems)}. "
                "Syncing those tables will fail.",
                fix,
            )
        )
    if absent:
        findings.append(
            Finding(
                "schema",
                WARN,
                f"{len(absent)} table(s) absent: {', '.join(absent)}. They are recreated "
                "empty on the next open, and a sync only fetches from each type's last success.",
                fix,
            )
        )
    if not findings:
        findings.append(Finding("schema", OK, "matches this version"))
    return findings


def _cached_tables() -> list[str]:
    """Every table this version caches measurements in, read from db.SCHEMA.

    Derived rather than listed so that a table added later is covered without
    anyone remembering to come back here - the same reason _reference_schema
    builds itself from the schema. A cache table is one keyed by date, which
    also excludes sync_log: it records attempts, so it would stay current while
    every sync failed and mask the staleness worth reporting.
    """
    return sorted(t for t, columns in _reference_schema().items() if "date" in columns)


def _check_freshness(conn: sqlite3.Connection) -> list[Finding]:
    newest = {}
    for table in _cached_tables():
        try:
            row = conn.execute(f"SELECT MAX(date) FROM '{table}'").fetchone()
        except sqlite3.DatabaseError:
            continue
        if row and row[0]:
            newest[table] = row[0]

    if not newest:
        return [
            Finding(
                "cache",
                WARN,
                "Database has no data in any table.",
                "Run `withings-mcp sync --days 30`.",
            )
        ]

    latest = max(newest.values())
    summary = f"{len(newest)} data type(s) cached, newest date {latest}"

    # Judged on the newest row across all types, not per type. Body measurements
    # and workouts only appear when the user steps on the scales or records a
    # session, so flagging those individually would cry wolf on a healthy cache.
    # Whole days between two dates. Measuring from `datetime.now()` instead
    # would fold in the time of day, so the same cache read stale at 23:00 and
    # fresh at 01:00.
    try:
        age = date.today() - datetime.strptime(latest, "%Y-%m-%d").date()
    except ValueError:
        # Dates are stored as the API returned them, so a malformed one sorts
        # high and would otherwise mark any cache current, however old.
        return [
            Finding(
                "cache",
                WARN,
                f"{summary} - that date is not a calendar date, so freshness cannot be judged.",
                "Re-sync to overwrite it.",
            )
        ]

    if age <= _CACHE_STALE_AFTER:
        return [Finding("cache", OK, summary)]
    return [
        Finding(
            "cache",
            WARN,
            f"{summary} - {age.days} days old, so syncing has stopped.",
            "Check the sync log below.",
        )
    ]


def check_sync_health() -> list[Finding]:
    """Read the sync log for failures that never surfaced anywhere else.

    A sync run reports its own failures, but nothing re-reports them afterwards:
    a token that died three weeks ago leaves queries quietly serving an ageing
    cache. The log is the only in-band record that this is happening.
    """
    path = config.DB_PATH
    # Not opened unless it is a regular file: SQLite waits on a pipe for a writer.
    if not path.is_file():
        return []

    try:
        with _open_db_readonly(path) as conn:
            # The latest attempt per type is what says whether it is broken NOW.
            # Counting failures over a window would keep reporting a fault fixed
            # weeks ago, until enough rows aged out.
            rows = conn.execute(
                "SELECT data_type, status, notes, synced_at FROM sync_log s "
                "WHERE synced_at = (SELECT MAX(synced_at) FROM sync_log "
                "                   WHERE data_type = s.data_type)"
            ).fetchall()
    except sqlite3.DatabaseError:
        return []

    if not rows:
        return []

    failing = [r for r in rows if r["status"] in ("auth_error", "error")]
    if not failing:
        if any(r["status"] == "partial" and (r["notes"] or "") == "rate limited" for r in rows):
            return [
                Finding(
                    "sync log",
                    WARN,
                    "The last sync was cut short by Withings' rate limit.",
                    "It resumes on the next run; use --types to sync fewer types at once.",
                )
            ]
        return [Finding("sync log", OK, "no failures recorded")]

    types = ", ".join(sorted(r["data_type"] for r in failing))
    auth = [r for r in failing if r["status"] == "auth_error"]
    replaced = (
        " If the next start brings the previous install's cache across, that cache's log "
        "replaces this one."
        if _will_be_moved_to(path)
        else ""
    )
    return [
        Finding(
            "sync log",
            FAIL if auth else WARN,
            f"Last sync failed for: {types} ({'auth' if auth else 'error'}, most recent "
            f"{max(r['synced_at'] for r in failing)}).{replaced}",
            # A sync starts from each type's last success, so `--days` changes
            # nothing once a type has one.
            "Run `withings-mcp auth` if this is an auth failure, then `withings-mcp sync`.",
        )
    ]


def check_auth_prerequisites() -> list[Finding]:
    """Things that break `withings-mcp auth` itself, checked before it is needed."""
    findings = []
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        # Off Windows, SO_REUSEADDR only means "ignore a TIME_WAIT socket left by
        # the last auth run". Windows reads it as permission to bind over a
        # listener that asked for reuse itself, so with it set the check would
        # not fire against such a holder. On Windows, without it, a recently
        # closed auth run reads as busy for a few minutes. That is only a WARN,
        # so it is the better half of the trade.
        if sys.platform != "win32":
            probe.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            probe.bind(("localhost", config.WITHINGS_CALLBACK_PORT))
        except OSError:
            findings.append(
                Finding(
                    "auth callback",
                    WARN,
                    f"Port {config.WITHINGS_CALLBACK_PORT} appears to be in use, so "
                    "`withings-mcp auth` cannot receive the OAuth callback.",
                    "Free the port before authorising; it must match the callback URL "
                    "registered with Withings and so cannot be changed. On Windows, if "
                    "nothing is listening, a socket from a recent `withings-mcp auth` "
                    "may still be closing - retry in a few minutes.",
                )
            )

    # DISPLAY/WAYLAND_DISPLAY are X11/Wayland only; macOS and Windows open a
    # browser without either, so testing them alone flags every mac as headless.
    headless = sys.platform not in ("darwin", "win32") and not (
        os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY")
    )
    if headless:
        findings.append(
            Finding(
                "auth browser",
                WARN,
                "No display detected, so `withings-mcp auth` cannot open a browser and the "
                "callback must still reach this host.",
                f"Authorise over a tunnel: ssh -L {config.WITHINGS_CALLBACK_PORT}:"
                f"localhost:{config.WITHINGS_CALLBACK_PORT} <user>@<host>",
            )
        )

    return findings


def run_checks() -> list[Finding]:
    global _plan_for_run
    _plan_for_run = _plan()
    findings = []
    try:
        for check in (
            check_environment,
            check_credentials,
            check_database,
            check_sync_health,
            check_auth_prerequisites,
        ):
            try:
                findings.extend(check())
            except Exception as e:
                # A diagnostic that dies on a broken setup is worthless precisely
                # when it is needed, so no single check may end the run. Only the
                # exception type is reported: these checks read files containing
                # tokens, and a message built from file content could carry one.
                findings.append(
                    Finding(
                        check.__name__,
                        FAIL,
                        f"This check could not run ({type(e).__name__}).",
                        "Please report this as a bug.",
                    )
                )
    finally:
        _plan_for_run = _UNPLANNED
    return findings


def format_report(findings: list[Finding]) -> str:
    lines = []
    for f in findings:
        lines.append(f"[{_SEVERITY_MARK[f.severity]}] {f.name}: {f.detail}")
        if f.fix and f.severity != OK:
            lines.append(f"         -> {f.fix}")

    failures = sum(1 for f in findings if f.severity == FAIL)
    warnings = sum(1 for f in findings if f.severity == WARN)
    lines.append("")
    if failures:
        lines.append(f"{failures} problem(s) need fixing, {warnings} warning(s).")
    elif warnings:
        lines.append(f"No blocking problems, {warnings} warning(s).")
    else:
        lines.append("All checks passed.")
    return "\n".join(lines)


def exit_code(findings: list[Finding]) -> int:
    return 1 if any(f.severity == FAIL for f in findings) else 0


def run_doctor() -> int:
    findings = run_checks()
    print(format_report(findings))
    return exit_code(findings)
