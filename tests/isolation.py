"""What keeps the suite off the real home directory and the checkout's own data.

Imported by `conftest.py` before the package is: the package reads its paths
from the environment when it is imported, so this is the only point at which
they can be redirected. It must not import the package itself.
"""

import atexit
import errno
import os
import shutil
import tempfile
from pathlib import Path
from urllib.parse import unquote

SANDBOX = None


def redirect_environment():
    """Point the home directory and both path variables into a fresh temp dir."""
    global SANDBOX
    SANDBOX = Path(tempfile.mkdtemp(prefix="withings-mcp-tests-")).resolve()
    atexit.register(shutil.rmtree, SANDBOX, ignore_errors=True)
    home = SANDBOX / "home"
    home.mkdir()
    drive, rest = os.path.splitdrive(str(home))
    os.environ.update(
        {
            "HOME": str(home),
            "USERPROFILE": str(home),
            "HOMEDRIVE": drive,
            "HOMEPATH": rest,
            "APPDATA": str(home / "appdata"),
            "LOCALAPPDATA": str(home / "localappdata"),
            "XDG_CONFIG_HOME": str(home / "xdg-config"),
            "XDG_DATA_HOME": str(home / "xdg-data"),
            "XDG_CACHE_HOME": str(home / "xdg-cache"),
            "XDG_STATE_HOME": str(home / "xdg-state"),
            "WITHINGS_MCP_CONFIG_DIR": str(SANDBOX / "config"),
            "WITHINGS_MCP_DB_PATH": str(SANDBOX / "withings.db"),
        }
    )
    return SANDBOX


def checkout_problem(module_file, repo_root):
    """Why the imported package is not this checkout's source, or None.

    Installed, the package's own paths would be the ones under test; from
    another tree, the suite would be testing code other than its own.
    """
    module_file = Path(module_file)
    if module_file.parent.parent.name in {"site-packages", "dist-packages"}:
        return "the package under test is installed, not imported from a source checkout"
    if module_file.resolve().parents[2] != Path(repo_root).resolve():
        return "the package under test is not this checkout's own source"
    return None


def paths_outside(paths, root):
    """The (name, path) pairs that do not resolve under `root`."""
    root = Path(root).resolve()
    return [(name, path) for name, path in paths if not Path(path).resolve().is_relative_to(root)]


def _sqlite_target(database):
    text = os.fsdecode(database)
    if text.startswith("file:"):
        return unquote(text[len("file:") :].split("?", 1)[0])
    return text


# The calls through which the mover and the directory helper change files,
# with the paths each one touches. Those touching none act on a descriptor
# one of the others opened.
TOUCHES = {
    "link": lambda a, k: a[:2],
    "replace": lambda a, k: a[:2],
    "rename": lambda a, k: a[:2],
    "symlink": lambda a, k: a[1:2],
    "unlink": lambda a, k: a[:1],
    "remove": lambda a, k: a[:1],
    "rmdir": lambda a, k: a[:1],
    "mkdir": lambda a, k: a[:1],
    "makedirs": lambda a, k: a[:1],
    "chmod": lambda a, k: a[:1],
    "fchmod": lambda a, k: [],
    "open": lambda a, k: a[:1],
    "mkstemp": lambda a, k: [k.get("dir")],
    "connect": lambda a, k: [_sqlite_target(a[0])],
    "copyfileobj": lambda a, k: [],
    "fsync": lambda a, k: [],
    "write": lambda a, k: [],
}

# Calls that change no file, let through unwatched. Any other callable reached
# through a closed module fails the test, so a mover that starts using a new
# primitive has to be classified here first.
READS = {
    "access",
    "close",
    "fdopen",
    "fsdecode",
    "fsencode",
    "fstat",
    "getuid",
    "lseek",
    "lstat",
    "read",
    "readlink",
    "stat",
}


class Tripwire:
    """Watches the mutating calls made through the modules it stands in for.

    A call touching a path outside every one of `roots` fails the test, through
    `pytest.fail`, whose exception is not an `Exception` and so passes the
    mover's own handlers. Every call is recorded; `fail_at` makes the call
    with that index raise instead of running, `errors` makes every call of a
    name raise, and `after(index, name, args, kwargs)` runs after each call.
    """

    def __init__(self, roots, fail):
        self.roots = [Path(root).resolve() for root in roots]
        self.fail = fail
        self.calls = []
        self.fail_at = None
        self.errors = {}
        self.after = None

    def check(self, name, args, kwargs):
        for path in TOUCHES[name](args, kwargs):
            resolved = None if path is None else Path(os.fsdecode(path)).resolve()
            if resolved is None or not any(resolved.is_relative_to(r) for r in self.roots):
                self.fail(f"{name} touched {path}, outside the test's temp dir")

    def module(self, real, closed=True):
        """Stand in for `real`. Closed, an unclassified callable fails the test."""
        return _Watched(real, self, closed)


class _Watched:
    def __init__(self, real, tripwire, closed):
        self._real = real
        self._tripwire = tripwire
        self._closed = closed

    def __getattr__(self, name):
        value = getattr(self._real, name)
        tripwire = self._tripwire
        if name not in TOUCHES:
            unclassified = callable(value) and not isinstance(value, type) and name not in READS
            if self._closed and unclassified:
                tripwire.fail(f"{self._real.__name__}.{name} is not classified in the tripwire")
            return value

        def watched(*args, **kwargs):
            tripwire.check(name, args, kwargs)
            index = len(tripwire.calls)
            tripwire.calls.append(name)
            if index == tripwire.fail_at:
                raise OSError(errno.EIO, "injected failure")
            if name in tripwire.errors:
                raise tripwire.errors[name]
            result = value(*args, **kwargs)
            if tripwire.after is not None:
                tripwire.after(index, name, args, kwargs)
            return result

        return watched
