"""Fake install trees, and a child interpreter that imports the package from one."""

import os
import shutil
import subprocess
import sys
import sysconfig
import tempfile
from pathlib import Path

from withings_mcp import config

SRC_PACKAGE = Path(config.__file__).resolve().parent
_PRELUDE = """
import pathlib
import sys
assert pathlib.Path.home().resolve().is_relative_to(pathlib.Path({home!r}).resolve()), (
    "the home directory is " + str(pathlib.Path.home()) + ", not the one given"
)
assert (pathlib.Path({site!r}) / "withings_mcp" / "__init__.py").is_file(), (
    "there is no copy of the package in " + {site!r}
)
sys.path.insert(0, {site!r})
import withings_mcp
assert pathlib.Path(withings_mcp.__file__).resolve().is_relative_to(
    pathlib.Path({site!r}).resolve()
), "imported " + withings_mcp.__file__ + " rather than the copy"
for _file in (pathlib.Path({site!r}) / "withings_mcp").rglob("*"):
    assert _file.resolve().is_relative_to(pathlib.Path({site!r}).resolve()), (
        str(_file) + " is a link out of the copy"
    )
"""
# Where a child's requests go: nothing listens on the discard port, so a call
# to Withings fails at once instead of sending a test's tokens to it.
_NO_NETWORK = "http://127.0.0.1:9"
_PROXY_VARIABLES = (
    "http_proxy",
    "https_proxy",
    "HTTP_PROXY",
    "HTTPS_PROXY",
    "ALL_PROXY",
    "all_proxy",
)


def purelib(root, scheme):
    names = ("base", "platbase", "userbase", "installed_base", "installed_platbase")
    return Path(sysconfig.get_path("purelib", scheme, vars={n: str(root) for n in names}))


def fake_env(root, scheme="posix_venv", dist="withings_mcp-0.11.0.dist-info"):
    """A fake environment at `root`: the package's module path and a dist-info.

    Returns the module file `config.py` would have there, which need not exist.
    """
    site = purelib(root, scheme)
    (site / "withings_mcp").mkdir(parents=True)
    if dist:
        (site / dist).mkdir()
    return site / "withings_mcp" / "config.py"


def install_copy(site):
    """Copy the package into `site`, as an installer would, with its dist-info."""
    shutil.copytree(
        SRC_PACKAGE, site / "withings_mcp", ignore=shutil.ignore_patterns("__pycache__")
    )
    (site / "withings_mcp-0.0.0.dist-info").mkdir()
    return site


def run_child(site, home, code, env=None):
    """Run `code` in a fresh interpreter that imports the copy in `site`, from `home`.

    `-I` ignores every PYTHON* variable, so the copy goes on the path in the
    prelude, which fails the child unless the copy is what it imported and
    the home directory is `home`. The home variables are set over the
    suite's own, which point into its sandbox, never removed first, since a
    child has no tripwire. `-B` keeps bytecode out of it.

    `home` must be in the system temp dir, where pytest's own are. Stdin is
    closed, so a prompt fails rather than waiting for the timeout, and every
    request goes to a proxy that refuses it.
    """
    temp = Path(tempfile.gettempdir()).resolve()
    if not Path(home).resolve().is_relative_to(temp):
        raise ValueError(f"a child's home must be under {temp}, not {home}")
    dropped = ("WITHINGS_MCP_", "XDG_", "NO_PROXY", "no_proxy")
    child_env = {k: v for k, v in os.environ.items() if not k.startswith(dropped)}
    child_env.update(dict.fromkeys(_PROXY_VARIABLES, _NO_NETWORK))
    drive, rest = os.path.splitdrive(str(home))
    child_env.update(
        HOME=str(home),
        USERPROFILE=str(home),
        HOMEDRIVE=drive,
        HOMEPATH=rest,
        APPDATA=str(Path(home) / "appdata"),
        LOCALAPPDATA=str(Path(home) / "localappdata"),
    )
    child_env.update(env or {})
    return subprocess.run(
        [sys.executable, "-I", "-B", "-c", _PRELUDE.format(site=str(site), home=str(home)) + code],
        env=child_env,
        cwd=home,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=120,
    )
