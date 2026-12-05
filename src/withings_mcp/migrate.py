"""Move the files a previous install left in its environment to where this one keeps them.

Runs at the start of the server, `auth` and `sync`, before anything opens a
credential file or the database, and never from `doctor`. The sign-in and the
cache are moved each on its own, so one failing leaves the other moved. Within
a part every file is placed before any source is touched, and a placement
never replaces an existing file, so at each step either the part's old files
or its new ones are complete.

Starts of this release take a lock in each folder they write to, and plan only
once they hold it, so two of them never move at the same time: the second
moves nothing and leaves it to the first. On a filesystem that cannot lock
files, a start moves without the lock, so two starts there are not kept
apart. An older release still running in the old environment takes no such
lock. Log lines are fixed text: they name the step and the error type, never
a path.
"""

import contextlib
import errno
import logging
import os
import secrets
import shutil
import sqlite3
import stat
import sys
import tempfile
import time
from urllib.parse import quote

from . import config

try:
    import fcntl
except ImportError:
    fcntl = None
try:
    import msvcrt
except ImportError:
    msvcrt = None

logger = logging.getLogger(__name__)

_WHERE = {"sign-in": "~/.config/withings-mcp", "cache": "~/.local/share/withings-mcp"}
_WHAT = {"db": "database", "client": "client file", "token": "token file"}
LOCK_NAME = ".move.lock"
# The parts that write into their destination folder, and so need its lock.
_WRITES = ("move", "done", "merge")
# The parts left where they are, for a reason logged at every start.
_LEFT = ("refused", "unreadable", "waiting")
# The type each cache table is synced as, for its backfill mark.
DATA_TYPES = {
    "body_measurements": "body",
    "sleep_summaries": "sleep",
    "activities": "activity",
    "workouts": "workouts",
}
# How long to wait for a lock another process holds on a database.
_BUSY_SECONDS = 5
_NOFOLLOW = getattr(os, "O_NOFOLLOW", 0)
_NONBLOCK = getattr(os, "O_NONBLOCK", 0)
_BINARY = getattr(os, "O_BINARY", 0)
# What some network and FUSE filesystems answer to fsync on a folder.
_FOLDER_SYNC_UNSUPPORTED = {
    errno.EINVAL,
    errno.EBADF,
    getattr(errno, "ENOTSUP", errno.EINVAL),
    getattr(errno, "EOPNOTSUPP", errno.EINVAL),
}
# What some network and FUSE filesystems answer to a chmod.
_CHMOD_UNSUPPORTED = {
    errno.EPERM,
    getattr(errno, "ENOTSUP", errno.EPERM),
    getattr(errno, "EOPNOTSUPP", errno.EPERM),
}
# What some network and FUSE filesystems answer to every lock.
_LOCKS_UNSUPPORTED = {
    errno.ENOLCK,
    errno.ENOSYS,
    getattr(errno, "ENOTSUP", errno.ENOSYS),
    getattr(errno, "EOPNOTSUPP", errno.ENOSYS),
}


class MoveAbandoned(Exception):
    """A source, or the cache it was to fill, is no longer what was planned."""


def run():
    """Move whatever a previous install left behind, and say what happened. Never raises."""
    if config.FELL_BACK:
        fell_back = config.fell_back_folders()
        logger.warning(
            "could not use %s, so the old location in this environment is used this time; "
            "set %s to choose another",
            " or ".join(folder for folder, _ in fell_back),
            " and ".join(variable for _, variable in fell_back),
        )
    try:
        move(config.pending_migration)
    except Exception as e:
        logger.warning(
            "could not look for files from the previous install's location (%s)",
            type(e).__name__,
        )


def move(planner):
    """Take the move lock, plan with `planner` while holding it, and apply the plan.

    A first plan made without the lock only says whether there is anything to
    do and which folders to lock; it is discarded. If another start holds any
    of those locks, this one moves nothing.
    """
    plan = planner()
    if plan is None:
        return
    folders = sorted({part.marker.parent for part in plan.parts if part.status in _WRITES})
    try:
        held = _take(folders)
    except Exception as e:
        logger.warning(
            "could not take the lock to move files from the previous install's location (%s); "
            "the next start tries again",
            type(e).__name__,
        )
        return
    if held is None:
        logger.debug("another start is moving files from the previous install's location")
        return
    try:
        plan = planner()
        if plan is not None:
            ours = tuple(
                part
                for part in plan.parts
                if part.status not in _WRITES or part.marker.parent in folders
            )
            apply(plan._replace(parts=ours))
    finally:
        _release(held)


def _take(folders):
    """Lock each folder's lock file, or None if another process holds one.

    A folder on a filesystem that cannot lock files is used without its lock.
    """
    held = []
    unlocked = False
    try:
        for folder in folders:
            config.make_private_dir(folder)
            fd = os.open(folder / LOCK_NAME, os.O_RDWR | os.O_CREAT | _NOFOLLOW | _BINARY, 0o600)
            try:
                locked = _try_lock(fd)
            except BaseException:
                os.close(fd)
                raise
            if locked is None:
                os.close(fd)
                unlocked = True
                continue
            if not locked:
                os.close(fd)
                _release(held)
                return None
            held.append(fd)
    except BaseException:
        _release(held)
        raise
    if unlocked:
        logger.warning(
            "this filesystem cannot lock files, so the files from the previous install's "
            "location are moved without the lock"
        )
    return held


def _try_lock(fd):
    """An exclusive lock that does not wait.

    False if another process holds it, None if the filesystem cannot lock files.
    """
    try:
        if fcntl is not None:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return False
            return True
        try:
            msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
        except OSError as e:
            if e.errno in (errno.EACCES, getattr(errno, "EDEADLOCK", errno.EDEADLK)):
                return False
            raise
        return True
    except OSError as e:
        if e.errno in _LOCKS_UNSUPPORTED:
            return None
        raise


def _release(held):
    for fd in held:
        try:
            if fcntl is None:
                with contextlib.suppress(OSError):
                    msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
        finally:
            os.close(fd)


def apply(plan):
    """Carry out a plan from `config.plan_migration`. Never raises an `Exception`."""
    moved = []
    for part in plan.parts:
        if part.status in _LEFT:
            logger.warning(
                "left the %s in the previous install's location, because %s",
                part.name,
                part.reason,
            )
        elif part.status == "done":
            _mark(part)
            _forget_attempt(part)
        elif part.status in ("move", "merge"):
            _note_attempt(part)
            if part.status == "merge" and _merge(part, plan.uid):
                _forget_attempt(part)
                logger.info(
                    "merged the previous install's cache into the one in %s", _WHERE[part.name]
                )
            elif part.status == "move" and _move(part, plan.uid):
                _forget_attempt(part)
                moved.append(part.name)
    if moved:
        logger.info(
            "moved the %s from the previous install's location to %s",
            " and the ".join(moved),
            " and ".join(_WHERE[name] for name in moved),
        )


def _note_attempt(part):
    """Leave the sign `doctor` reads that a start tried to bring the old cache across.

    It records what was tried on which old cache, so a later plan for another
    source, or the move a way out leads to, is not read as tried. The lock
    file cannot be that sign: 0.12.0 left one at every start that planned.
    Opened without following a link or blocking, as opening a pipe for
    writing waits for a reader.
    """
    if part.name != "cache":
        return
    flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC | _NOFOLLOW | _NONBLOCK | _BINARY
    with contextlib.suppress(OSError):
        fd = os.open(part.marker.parent / config.TRIED_NAME, flags, 0o600)
        try:
            os.write(fd, config.attempt_record(part.status, part.moves[0][1]))
        finally:
            os.close(fd)


def _forget_attempt(part):
    if part.name == "cache":
        with contextlib.suppress(OSError):
            os.unlink(part.marker.parent / config.TRIED_NAME)


def _move(part, uid):
    """Move one part; True if this run placed any of its files.

    A source that changed after its copy was taken, such as a token another
    process refreshed, is left where it is and the part's copies are removed.
    A copy placed by a hard link keeps its temporary name until the part is
    settled.
    """
    placed = []
    try:
        return _settle(part, uid, placed)
    finally:
        for *_, temp in placed:
            if temp is not None:
                with contextlib.suppress(OSError):
                    os.unlink(temp)


def _settle(part, uid, placed):
    step = "creating the folders"
    held = contextlib.ExitStack()
    try:
        for _, _, destination in part.moves:
            config.make_private_dir(destination.parent)
        for kind, source, destination in part.moves:
            step = f"copying the {_WHAT[kind]}"
            result = _copy(kind, source, destination, part.replaces, uid)
            if result is not None:
                copied, inode, temp = result
                placed.append((kind, source, destination, copied, inode, temp))
        step = "syncing the folder"
        _sync_folder(part.marker.parent)
        for kind, source, _, copied, _, _ in placed:
            step = f"checking the {_WHAT[kind]}"
            if kind == "db":
                now = held.enter_context(_writers_held_off(source))()
            else:
                now = _stamp(os.lstat(source))
            if now != copied:
                raise MoveAbandoned
    except Exception as e:
        held.close()
        _remove(placed)
        logger.warning(
            "could not move the %s from the previous install's location (%s: %s); "
            "it stays there and the next start tries again",
            part.name,
            step,
            type(e).__name__,
        )
        return False
    with held:
        for kind, source, destination, _, _, _ in placed:
            _retire(kind, source, destination)
    # Placing nothing means something other than this start put files there
    # since it planned; the next start plans from whatever it finds.
    if placed:
        _mark(part)
    else:
        _forget_attempt(part)
        logger.warning(
            "did not move the %s from the previous install's location, because something "
            "else put files at its new location meanwhile; the next start looks again",
            part.name,
        )
    return bool(placed)


@contextlib.contextmanager
def _writers_held_off(source):
    """Hold the old database's write lock from its last look to its removal.

    Yields what reads its stamp. No commit can then land between the look and
    the removal, to be removed with the file. A writer that had the file open
    is refused once it is gone, as SQLite sees the file was removed. Taken
    under the busy timeout, so a writer holding it past that leaves the old
    database for the next start. The stamp is read through a descriptor
    opened before the lock is taken and closed after it is released.
    Windows cannot remove a file this process has open, so there no lock is
    held, and the descriptor is closed before the removal.
    """
    if sys.platform == "win32":
        yield lambda: _stamp_now(source)
        return
    with _stamped(source) as fd:
        uri = f"file:{quote(os.fsencode(source))}?mode=rw"
        conn = sqlite3.connect(uri, uri=True, timeout=_BUSY_SECONDS, isolation_level=None)
        try:
            conn.execute("BEGIN IMMEDIATE")
            yield lambda: _db_stamp(fd, source)
        finally:
            conn.close()


def _stamp(info):
    return info.st_ino, info.st_size, info.st_mtime_ns


@contextlib.contextmanager
def _stamped(path):
    """A descriptor on the database at `path`, to read its stamp through.

    Opened before any connection to the file and closed only after it: on
    POSIX, closing any descriptor on a file drops every lock this process
    holds on it, SQLite's included. Opened without following a link or
    blocking.
    """
    fd = os.open(path, os.O_RDONLY | _NOFOLLOW | _NONBLOCK | _BINARY)
    try:
        yield fd
    finally:
        os.close(fd)


def _db_stamp(fd, path):
    """The stamp of the database open on `fd`, with SQLite's file change counter.

    A commit moves the counter even where it leaves the size and the mtime as
    they were. None, which matches no stamp, if `path` no longer names the file
    on `fd`. That is looked at with lstat, never an open, so a link there names
    the link itself, which is never that file.
    """
    info = os.fstat(fd)
    if config.identity(os.lstat(path)) != config.identity(info):
        return None
    os.lseek(fd, 24, os.SEEK_SET)
    return (*_stamp(info), os.read(fd, 4))


def _stamp_now(path):
    """A database's stamp, read through a descriptor opened for it and closed again.

    Only where this process holds no lock on the file, or on Windows, where
    closing a descriptor drops no lock held through another.
    """
    with _stamped(path) as fd:
        return _db_stamp(fd, path)


def _sync_folder(folder):
    """Make the new names durable before any old file goes, where the filesystem can.

    Windows cannot open a folder, and some filesystems refuse to sync one.
    """
    if sys.platform == "win32":
        return
    fd = os.open(folder, os.O_RDONLY)
    try:
        os.fsync(fd)
    except OSError as e:
        if e.errno not in _FOLDER_SYNC_UNSUPPORTED:
            raise
    finally:
        os.close(fd)


def _remove(placed):
    """Take back the copies this run placed, where the destination still holds their inode.

    A copy placed by a hard link is still held by its temporary name, so its
    inode number cannot be given to a file created meanwhile. A copy made
    where hard links are refused is known by its inode number alone. A
    database filled in place was not created by this run, so it stays.
    """
    for _, _, destination, _, inode, _ in placed:
        if inode is None:
            continue
        with contextlib.suppress(OSError):
            if os.lstat(destination).st_ino == inode:
                os.unlink(destination)


def _mark(part):
    """Write the part's marker, opened without blocking, as a pipe waits for a reader."""
    try:
        config.make_private_dir(part.marker.parent)
        flags = os.O_WRONLY | os.O_CREAT | _NOFOLLOW | _NONBLOCK
        os.close(os.open(part.marker, flags, 0o600))
    except Exception as e:
        logger.warning(
            "could not record that the %s was dealt with (%s)", part.name, type(e).__name__
        )


def _opened(source, uid):
    """Open a source without following a link, and check what was opened.

    The planner checked the path; this checks the file actually read, so a
    link swapped in after planning is not followed. Opened without blocking,
    since opening a pipe for reading waits for a writer.
    """
    fd = os.open(source, os.O_RDONLY | _NOFOLLOW | _NONBLOCK | _BINARY)
    info = os.fstat(fd)
    if not stat.S_ISREG(info.st_mode) or (uid is not None and info.st_uid != uid):
        os.close(fd)
        raise MoveAbandoned
    return fd, info


def _copy(kind, source, destination, replaces, uid):
    """Copy `source` to `destination`.

    Returns the source's stamp as copied, the inode this run created at
    `destination` and the temporary name still linked to the copy, which the
    caller removes, or None if a file is already at the destination and is
    kept. A copy made where hard links are refused is a file of its own, so
    its temporary name is removed at once and None is returned for it. The
    inode and the name are both None for a database filled in place.
    """
    fd, info = _opened(source, uid)
    if kind == "db":
        os.close(fd)
        if replaces:
            return _backup_into(source, info.st_ino, destination, replaces, uid), None, None
    else:
        with os.fdopen(fd, "rb") as handle:
            data = handle.read()
    descriptor, temp = tempfile.mkstemp(dir=destination.parent, prefix=f".{destination.name}.")
    try:
        if kind == "db":
            try:
                inode = os.fstat(descriptor).st_ino
            finally:
                os.close(descriptor)
            copied = _backup(source, info.st_ino, temp)
        else:
            copied = _stamp(info)
            with os.fdopen(descriptor, "wb") as handle:
                inode = os.fstat(descriptor).st_ino
                handle.write(data)
                handle.flush()
                os.fsync(handle.fileno())
        placed = _place(temp, inode, destination)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(temp)
        raise
    if placed is None:
        with contextlib.suppress(OSError):
            os.unlink(temp)
        return None
    if placed != inode:
        with contextlib.suppress(OSError):
            os.unlink(temp)
        temp = None
    return copied, placed, temp


def _checked(path, planned, uid):
    """Open the cache to fill or merge into, and check it is a regular file this user owns.

    To fill, it must also be the file the plan found empty, `planned`, as an
    inode number can be reused. Opened without blocking, since opening a pipe
    waits for a writer. Returns the open descriptor. `uid` is None where
    files have no owners.
    """
    fd = os.open(path, os.O_RDONLY | _NONBLOCK | _BINARY)
    try:
        info = os.fstat(fd)
        ours = uid is None or info.st_uid == uid
        planned_file = planned is None or config.identity(info) == planned
        if not planned_file or not stat.S_ISREG(info.st_mode) or not ours:
            raise MoveAbandoned
    except BaseException:
        os.close(fd)
        raise
    return fd


def _still_names(path, fd):
    """Whether `path` names the file open on `fd`."""
    return config.identity(os.stat(path)) == config.identity(os.fstat(fd))


def _in_wal_mode(conn):
    """Whether a database is in WAL mode.

    A fill abandoned there can leave its log beside the path, and SQLite
    replays that log over the next database placed at it.
    """
    return conn.execute("PRAGMA journal_mode").fetchone()[0] == "wal"


def _make_private(fd, uid):
    """Make a cache filled in place 0600, as a moved file is.

    `get_db` created it with the umask's mode; a filesystem that refuses the
    chmod leaves it so.
    """
    if uid is None:
        return
    try:
        os.fchmod(fd, 0o600)
    except OSError as e:
        if e.errno not in _CHMOD_UNSUPPORTED:
            raise


@contextlib.contextmanager
def _reading(source, inode):
    """A connection holding the old database's read lock, and the database's stamp.

    `mode=rw` so a database that vanished meanwhile is not created afresh. The
    lock is taken first, under a busy timeout, because `backup()` waits without
    limit on a database another process has locked; SQLite rolls back a hot
    journal as it takes it, and a quick check that fails gives the copy up.
    SQLite opens the path, not the checked descriptor, so the inode is
    compared under the lock: that catches a swap that lasts. The stamp's
    descriptor outlives the connection, so the lock holds to the copy's end.
    """
    with _stamped(source) as fd:
        uri = f"file:{quote(os.fsencode(source))}?mode=rw"
        reader = sqlite3.connect(uri, uri=True, timeout=_BUSY_SECONDS, isolation_level=None)
        try:
            reader.execute("BEGIN")
            if reader.execute("PRAGMA quick_check").fetchone()[0] != "ok":
                raise MoveAbandoned
            stamp = _db_stamp(fd, source)
            if stamp is None or stamp[0] != inode:
                raise MoveAbandoned
            yield reader, stamp
        finally:
            reader.close()


def _copy_database(reader, target):
    """`backup()`, given up once a database stays busy past the busy timeout.

    Left alone, `backup()` retries for as long as another connection holds the
    target, with no limit.
    """
    started = time.monotonic()

    def progress(status, remaining, total):
        busy = status in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED)
        if busy and time.monotonic() - started > _BUSY_SECONDS:
            raise TimeoutError

    reader.backup(target, progress=progress)


def _backup(source, inode, temp):
    """Copy a database into a new file through SQLite, which syncs it. Returns the stamp."""
    with _reading(source, inode) as (reader, stamp):
        writer = sqlite3.connect(temp)
        try:
            _copy_database(reader, writer)
        finally:
            writer.close()
        return stamp


def _backup_into(source, inode, destination, planned, uid):
    """Copy a database into the empty one at `destination`, in place.

    Never renamed over: a running server may have it open, and SQLite places
    its journal by path. A link at `destination` is resolved once, and only
    the file it named then is checked, opened by SQLite, compared and filled,
    so SQLite does not follow the link again. The file filled must be the one
    `_checked` opened, but SQLite opens the path again, so under the
    destination's write lock the path is compared with that descriptor
    before any statement runs: that catches a swap that lasts. Only then are
    its journal mode and emptiness read; one in WAL mode is left as it is.
    The lock has to be released before `backup()` can start. SQLite then
    refuses to write a database that has been removed. Once the copy is
    made, `destination` itself, followed as the server will open it, must
    still name the checked file, or the old database stays where it is.
    """
    real = os.path.realpath(destination)
    fd = _checked(real, planned, uid)
    try:
        with _reading(source, inode) as (reader, stamp):
            uri = f"file:{quote(os.fsencode(real))}?mode=rw"
            target = sqlite3.connect(uri, uri=True, timeout=_BUSY_SECONDS, isolation_level=None)
            try:
                target.execute("BEGIN IMMEDIATE")
                if (
                    not _still_names(real, fd)
                    or _in_wal_mode(target)
                    or not config.holds_no_rows(target)
                ):
                    raise MoveAbandoned
                target.execute("COMMIT")
                _make_private(fd, uid)
                _copy_database(reader, target)
                if not _still_names(destination, fd):
                    raise MoveAbandoned
            finally:
                target.close()
            return stamp
    finally:
        os.close(fd)


def _merge(part, uid):
    """Add the old cache's rows to the cache at its destination, then retire it.

    True if it was retired. A source that changed after the merge committed,
    as an older release still running can change it, stays where it is with
    no marker, and the next start adds what it gained. So does one whose write
    lock cannot be taken to remove it.
    """
    _, source, destination = part.moves[0]
    step = "opening the old database"
    try:
        fd, info = _opened(source, uid)
        os.close(fd)
        step = "merging the databases"
        stamp = _merge_into(source, info.st_ino, destination, uid)
    except Exception as e:
        logger.warning(
            "could not merge the cache from the previous install's location (%s: %s); "
            "it stays there and the next start tries again",
            step,
            type(e).__name__,
        )
        return False
    try:
        with _writers_held_off(source) as read_stamp:
            try:
                changed = read_stamp() != stamp
            except OSError:
                changed = True
            if not changed:
                _retire("db", source, destination, "merged")
    except Exception as e:
        logger.warning(
            "merged the cache from the previous install's location, but could not lock it to "
            "remove it (%s); it stays there and the next start tries again",
            type(e).__name__,
        )
        return False
    if changed:
        logger.warning(
            "merged the cache from the previous install's location, but it changed meanwhile, "
            "so it stays there and the next start adds what is new"
        )
        return False
    _mark(part)
    return True


def _quoted(name):
    return '"' + name.replace('"', '""') + '"'


def _merge_into(source, inode, destination, uid):
    """Add every row the old database holds and the cache lacks, in one transaction.

    The cache's write lock is taken before the old database is attached: in
    the other order, the commit fails while anything reads the old database.
    Both must pass SQLite's quick check: merged into a damaged cache, the rows
    stay damaged and the old database, the one sound copy, is retired. The
    old database's read lock, which its quick check takes, holds from there
    to the commit, so an older release cannot write to it meanwhile. Its
    stamp's descriptor is opened before it is attached and closed after the
    connection, so no close drops that lock. It is attached by a `mode=rw`
    URI, so one removed since it was checked is not created empty and merged
    as nothing. Returns the old database's stamp under its read lock.
    """
    fd = _checked(destination, None, uid)
    try:
        with _stamped(source) as old_fd:
            uri = f"file:{quote(os.fsencode(destination))}?mode=rw"
            target = sqlite3.connect(uri, uri=True, timeout=_BUSY_SECONDS, isolation_level=None)
            try:
                target.execute("BEGIN IMMEDIATE")
                if not _still_names(destination, fd):
                    raise MoveAbandoned
                if target.execute("PRAGMA main.quick_check").fetchone()[0] != "ok":
                    raise MoveAbandoned
                old = f"file:{quote(os.fsencode(source))}?mode=rw"
                target.execute("ATTACH ? AS old", (old,))
                if target.execute("PRAGMA old.quick_check").fetchone()[0] != "ok":
                    raise MoveAbandoned
                stamp = _db_stamp(old_fd, source)
                if stamp is None or stamp[0] != inode:
                    raise MoveAbandoned
                _add_rows(target)
                _make_private(fd, uid)
                target.execute("COMMIT")
            finally:
                target.close()
        return stamp
    finally:
        os.close(fd)


def _tables(conn, schema):
    rows = conn.execute(
        f"SELECT name FROM {schema}.sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
    )
    return [row[0] for row in rows]


def _add_rows(conn):
    """Copy the attached old cache's rows the cache lacks, and mark each type that gained some.

    `id` is left out, since the two caches number their rows independently,
    and so is `sync_log`, whose attempts belong to the cache that made them.
    A row the cache holds already, or whose unique key it holds, is kept as
    the cache has it. SQLite never counts two NULLs in a unique key as a
    clash, so a key that also has a NOT NULL column is compared with `IS`,
    under which they are: a workout with no category recorded at the same
    start is the same workout. A key of nullable columns alone, `grpid`, is
    left to the constraint, as its writer leaves it. A row that breaks a
    constraint other than a unique key raises, rather than being dropped. A
    cache lacking a table or a column the old one has, which the planner
    leaves waiting, is checked for again here, under its write lock.
    """
    if config.columns_lacking(conn, "main", "old"):
        raise MoveAbandoned
    old = set(_tables(conn, "old"))
    for table in _tables(conn, "main"):
        if table == "sync_log":
            continue
        theirs = {
            row[0] for row in conn.execute("SELECT name FROM pragma_table_info(?, 'old')", (table,))
        }
        info = conn.execute("SELECT name, \"notnull\" FROM pragma_table_info(?, 'main')", (table,))
        notnull = {name: bool(flag) for name, flag in info if name != "id" and name in theirs}
        if not notnull:
            continue
        names, quoted = ", ".join(_quoted(c) for c in notnull), _quoted(table)
        clashes = " OR ".join(
            "(" + " AND ".join(f"m.{_quoted(c)} IS o.{_quoted(c)}" for c in key) + ")"
            for key in _unique_keys(conn, table)
            if set(key) <= set(notnull) and any(notnull[c] for c in key)
        )
        guard = f"NOT EXISTS (SELECT 1 FROM main.{quoted} m WHERE {clashes})" if clashes else "true"
        before = conn.total_changes
        conn.execute(
            f"INSERT INTO main.{quoted} ({names}) SELECT * FROM "
            f"(SELECT {names} FROM old.{quoted} EXCEPT SELECT {names} FROM main.{quoted}) AS o "
            f"WHERE {guard} ON CONFLICT DO NOTHING"
        )
        added = conn.total_changes - before
        if added and table in DATA_TYPES:
            _mark_backfill(conn, DATA_TYPES[table], added, "sync_log" in old)


def _unique_keys(conn, table):
    """The column lists of the cache table's unique constraints."""
    keys = []
    for name, unique in conn.execute(
        "SELECT name, \"unique\" FROM pragma_index_list(?, 'main')", (table,)
    ):
        if unique:
            columns = conn.execute("SELECT name FROM pragma_index_info(?, 'main')", (name,))
            keys.append([column for (column,) in columns])
    return keys


def _last_ok(conn, schema, data_type):
    return conn.execute(
        f"SELECT MAX(synced_at) FROM {schema}.sync_log WHERE data_type = ? AND status = 'ok'",
        (data_type,),
    ).fetchone()[0]


def _mark_backfill(conn, data_type, added, old_has_log):
    """Make the next sync of `data_type` reach back to the older of the two last syncs.

    Neither cache holds what Withings recorded between the old one's last
    sync and the new one's first.
    """
    synced = [_last_ok(conn, "main", data_type)]
    if old_has_log:
        synced.append(_last_ok(conn, "old", data_type))
    synced = [when for when in synced if when]
    if synced:
        conn.execute(
            "INSERT INTO main.sync_log (synced_at, data_type, status, records_added, notes) "
            "VALUES (?, ?, 'backfill', ?, '')",
            (min(synced), data_type, added),
        )


def _place(temp, inode, destination):
    """Give `temp`'s contents the name `destination`, unless something has it already.

    Returns the inode now at `destination`, or None if the name was taken. A
    hard link names the finished file in one step and fails if the name is
    taken. Where hard links are refused, an exclusive create does the same
    with a copy; a copy that fails part-way is removed, since it is ours.
    """
    try:
        os.link(temp, destination)
        return inode
    except FileExistsError:
        return None
    except OSError:
        pass
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | _BINARY
    try:
        fd = os.open(destination, flags, 0o600)
    except FileExistsError:
        return None
    try:
        created = os.fstat(fd).st_ino
        with os.fdopen(fd, "wb") as handle, open(temp, "rb") as copied:
            shutil.copyfileobj(copied, handle)
            handle.flush()
            os.fsync(handle.fileno())
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(destination)
        raise
    return created


def _retire(kind, source, destination, done="moved"):
    """Deal with a source once its copy is in place, or its rows are merged.

    On POSIX the client and token files are replaced by links to their new
    copies, so an older release still running from that environment, which
    checks for the client file and saves through the token's link, keeps its
    sign-in. The database is removed, never linked: SQLite keeps its journal
    beside the path it opened.
    """
    try:
        if kind != "db" and sys.platform != "win32":
            link = source.with_name(f".{source.name}.{secrets.token_hex(8)}")
            os.symlink(destination, link)
            try:
                os.replace(link, source)
            except BaseException:
                with contextlib.suppress(OSError):
                    os.unlink(link)
                raise
        else:
            os.unlink(source)
    except Exception as e:
        logger.warning(
            "%s the %s, but could not take it out of the previous install's location (%s)",
            done,
            _WHAT[kind],
            type(e).__name__,
        )
