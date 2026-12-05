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
_WRITES = ("move", "done")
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
        if part.status == "refused":
            logger.warning(
                "left the %s in the previous install's location, because %s",
                part.name,
                part.reason,
            )
        elif part.status == "done":
            _mark(part)
        elif part.status == "move" and _move(part, plan.uid):
            moved.append(part.name)
    if moved:
        logger.info(
            "moved the %s from the previous install's location to %s",
            " and the ".join(moved),
            " and ".join(_WHERE[name] for name in moved),
        )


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
            if _stamp(os.lstat(source)) != copied:
                raise MoveAbandoned
    except Exception as e:
        _remove(placed)
        logger.warning(
            "could not move the %s from the previous install's location (%s: %s); "
            "it stays there and the next start tries again",
            part.name,
            step,
            type(e).__name__,
        )
        return False
    for kind, source, destination, _, _, _ in placed:
        _retire(kind, source, destination)
    # Placing nothing means something other than this start put files there
    # since it planned; the next start plans from whatever it finds.
    if placed:
        _mark(part)
    return bool(placed)


def _stamp(info):
    return info.st_ino, info.st_size, info.st_mtime_ns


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
    try:
        config.make_private_dir(part.marker.parent)
        flags = os.O_WRONLY | os.O_CREAT | _NOFOLLOW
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
    """Open the cache to fill in place, and check it is the file the plan found empty.

    It must also still be a regular file this user owns, as an inode number
    can be reused. Opened without blocking, since opening a pipe waits for a
    writer. Returns the open descriptor. `uid` is None where files have no
    owners.
    """
    fd = os.open(path, os.O_RDONLY | _NONBLOCK | _BINARY)
    try:
        info = os.fstat(fd)
        ours = uid is None or info.st_uid == uid
        if config.identity(info) != planned or not stat.S_ISREG(info.st_mode) or not ours:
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
    journal as it takes it. SQLite opens the path, not the checked descriptor,
    so the inode is compared under the lock: that catches a swap that lasts.
    """
    uri = f"file:{quote(os.fsencode(source))}?mode=rw"
    reader = sqlite3.connect(uri, uri=True, timeout=_BUSY_SECONDS, isolation_level=None)
    try:
        reader.execute("BEGIN")
        reader.execute("SELECT count(*) FROM sqlite_master").fetchone()
        stamp = _stamp(os.lstat(source))
        if stamp[0] != inode:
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


def _retire(kind, source, destination):
    """Deal with a source once its copy is in place.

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
            "moved the %s, but could not take it out of the previous install's location (%s)",
            _WHAT[kind],
            type(e).__name__,
        )
