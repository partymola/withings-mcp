"""The suite's own isolation, which nothing else would notice failing.

A test that reaches the real home directory, or a module path left pointing at
the checkout, passes on a machine with no credentials, which is what CI is.
"""

import importlib
import os
import pkgutil
import shutil
import sqlite3
import tempfile
from pathlib import Path

import pytest

import withings_mcp
from tests import isolation
from tests.layouts import install_copy, purelib, run_child
from withings_mcp import config, migrate

_REPO = Path(__file__).resolve().parents[1]


def _module_paths():
    """Every public module-level Path in the package, as (name, path)."""
    found = []
    for info in pkgutil.walk_packages(withings_mcp.__path__, "withings_mcp."):
        module = importlib.import_module(info.name)
        for attr, value in vars(module).items():
            if isinstance(value, Path) and not attr.startswith("_"):
                found.append((f"{info.name}.{attr}", value))
    return found


def test_the_package_under_test_is_this_checkout():
    assert isolation.checkout_problem(withings_mcp.__file__, _REPO) is None


def test_an_installed_package_or_another_tree_is_refused(tmp_path):
    installed = tmp_path / "lib" / "python3.13" / "site-packages" / "withings_mcp" / "__init__.py"
    other = tmp_path / "elsewhere" / "src" / "withings_mcp" / "__init__.py"
    ours = _REPO / "src" / "withings_mcp" / "__init__.py"
    assert "installed" in isolation.checkout_problem(installed, _REPO)
    assert "not this checkout" in isolation.checkout_problem(other, _REPO)
    assert isolation.checkout_problem(ours, _REPO) is None


def test_the_home_directory_is_the_sandbox():
    assert Path.home().resolve().is_relative_to(isolation.SANDBOX)


def test_every_path_the_package_holds_is_in_the_sandbox():
    paths = _module_paths()
    assert paths, "found no module-level paths, so this check sees nothing"
    assert isolation.paths_outside(paths, isolation.SANDBOX) == []


def test_a_path_into_the_checkout_is_reported():
    planted = [("planted", _REPO / "withings.db"), ("fine", isolation.SANDBOX / "withings.db")]
    assert isolation.paths_outside(planted, isolation.SANDBOX) == [planted[0]]


# --- The tripwire ---------------------------------------------------------

_PATHLESS = {"copyfileobj", "fchmod", "fsync", "write"}


def _outside_call(name, inside, outside):
    """(module, args, kwargs) calling `name` on a path outside the temp dirs."""
    target = outside / "planted"
    return {
        "link": (os, (inside, target), {}),
        "replace": (os, (inside, target), {}),
        "rename": (os, (inside, target), {}),
        "symlink": (os, (inside, target), {}),
        "unlink": (os, (target,), {}),
        "remove": (os, (target,), {}),
        "rmdir": (os, (target,), {}),
        "mkdir": (os, (target,), {}),
        "makedirs": (os, (target,), {}),
        "chmod": (os, (target, 0o600), {}),
        "open": (os, (target, os.O_WRONLY | os.O_CREAT, 0o600), {}),
        "mkstemp": (tempfile, (), {"dir": outside}),
        # No folder named means the system temp dir, which no test owns.
        "mkstemp-without-a-folder": (tempfile, (), {}),
        "connect": (sqlite3, (str(target),), {}),
        "connect-uri": (sqlite3, (f"file:{target}?mode=rwc",), {"uri": True}),
    }[name]


_CASES = sorted({*isolation.TOUCHES} - _PATHLESS | {"connect-uri", "mkstemp-without-a-folder"})


def test_every_watched_call_that_takes_a_path_has_a_case_here():
    assert {case.split("-")[0] for case in _CASES} == set(isolation.TOUCHES) - _PATHLESS


@pytest.mark.parametrize("case", _CASES)
def test_the_tripwire_stops_each_watched_call_outside_the_temp_dirs(tmp_path, tripwire, case):
    inside = tmp_path / "inside"
    inside.write_text("")
    outside = Path(tempfile.mkdtemp(prefix="withings-mcp-outside-"))
    try:
        module, args, kwargs = _outside_call(case, inside, outside)
        watched = getattr(tripwire.module(module), case.split("-")[0])
        with pytest.raises(pytest.fail.Exception, match="outside the test's temp dir"):
            watched(*args, **kwargs)
        assert list(outside.iterdir()) == []
    finally:
        shutil.rmtree(outside)


def test_the_tripwire_lets_a_call_inside_the_temp_dirs_through(tmp_path, tripwire):
    tripwire.module(os).mkdir(tmp_path / "made")
    assert (tmp_path / "made").is_dir()


def test_an_unclassified_call_fails_rather_than_passing_unwatched(tripwire):
    with pytest.raises(pytest.fail.Exception, match="not classified"):
        tripwire.module(shutil).rmtree


def test_the_mover_and_the_directory_helper_run_through_the_tripwire(tripwire):
    watched = [
        migrate.os,
        migrate.tempfile,
        migrate.sqlite3,
        migrate.shutil,
        config.os,
        config.sqlite3,
    ]
    assert all(getattr(module, "_tripwire", None) is tripwire for module in watched)


# --- The child interpreter -------------------------------------------------
# A child has no tripwire, so its own checks are all that keep it off the real
# home directory and off this checkout's code.


def _child_tree(tmp_path):
    home = tmp_path / "home"
    home.mkdir()
    return install_copy(purelib(tmp_path / "env", "venv")), home


def test_a_child_runs_the_copy_from_the_home_it_was_given(tmp_path):
    site, home = _child_tree(tmp_path)
    ran = run_child(site, home, "print(pathlib.Path.home())")
    assert ran.returncode == 0, ran.stderr
    assert ran.stdout.strip() == str(home)


def test_a_child_whose_home_is_elsewhere_runs_nothing(tmp_path):
    site, home = _child_tree(tmp_path)
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    moved = {"HOME": str(elsewhere), "USERPROFILE": str(elsewhere)}
    ran = run_child(site, home, "print('ran')", moved)
    assert ran.returncode != 0
    assert "ran" not in ran.stdout
    assert "not the one given" in ran.stderr


def test_a_child_without_the_copy_runs_nothing(tmp_path):
    site = purelib(tmp_path / "env", "venv")
    site.mkdir(parents=True)
    home = tmp_path / "home"
    home.mkdir()
    ran = run_child(site, home, "print('ran')")
    assert ran.returncode != 0
    assert "ran" not in ran.stdout
    assert "there is no copy of the package" in ran.stderr


@pytest.mark.skipif(os.name == "nt", reason="a symlink needs a privilege on Windows")
def test_a_child_whose_copy_is_a_link_into_this_checkout_runs_nothing(tmp_path):
    """Imported through the link, the package resolves here, and here is its old location."""
    site = purelib(tmp_path / "env", "venv")
    site.mkdir(parents=True)
    (site / "withings_mcp").symlink_to(_REPO / "src" / "withings_mcp")
    home = tmp_path / "home"
    home.mkdir()
    ran = run_child(site, home, "print('ran')")
    assert ran.returncode != 0
    assert "ran" not in ran.stdout
    assert "rather than the copy" in ran.stderr


@pytest.mark.skipif(os.name == "nt", reason="a symlink needs a privilege on Windows")
def test_a_child_whose_copy_has_one_module_linked_into_this_checkout_runs_nothing(tmp_path):
    site, home = _child_tree(tmp_path)
    (site / "withings_mcp" / "config.py").unlink()
    (site / "withings_mcp" / "config.py").symlink_to(_REPO / "src" / "withings_mcp" / "config.py")
    ran = run_child(site, home, "print('ran')")
    assert ran.returncode != 0
    assert "ran" not in ran.stdout
    assert "config.py is a link out of the copy" in ran.stderr


def test_a_child_is_refused_a_home_outside_the_temp_dir(tmp_path):
    """Named beside the temp dir rather than as this checkout, which a clone can put inside it.

    The refusal comes before anything runs, so the folder is never made.
    """
    site, _ = _child_tree(tmp_path)
    outside = Path(tempfile.gettempdir()).resolve().parent / "withings-mcp-not-the-temp-dir"
    with pytest.raises(ValueError, match="a child's home must be under"):
        run_child(site, outside, "print('ran')")
    assert not outside.exists()


def test_a_child_cannot_read_stdin_or_reach_the_network(tmp_path, monkeypatch):
    """A prompt fails at once, and a request goes to a port nothing listens on.

    A NO_PROXY in the suite's own environment would let requests past. The
    suite's own stdin is given an answer for the length of the run, since
    pytest points it at an empty file, which would hide a child inheriting it.
    """
    monkeypatch.setenv("NO_PROXY", "*")
    monkeypatch.setenv("no_proxy", "*")
    site, home = _child_tree(tmp_path)
    answer = tmp_path / "an-answer"
    answer.write_text("an answer nothing should read\n")
    code = (
        "import urllib.request\n"
        "try:\n"
        "    input()\n"
        "except EOFError:\n"
        "    print('no stdin')\n"
        "try:\n"
        "    urllib.request.urlopen('https://wbsapi.withings.net/v2/measure', timeout=5)\n"
        "except OSError as e:\n"
        "    print(type(getattr(e, 'reason', e)).__name__)\n"
    )
    try:
        saved = os.dup(0)
    except OSError:
        saved = None  # the suite ran with no stdin, so the answer opens as 0 itself
    given = os.open(answer, os.O_RDONLY)
    try:
        if given != 0:
            os.dup2(given, 0)
        ran = run_child(site, home, code)
    finally:
        if saved is None:
            os.close(0)
        else:
            os.dup2(saved, 0)
            os.close(saved)
        if given != 0:
            os.close(given)
    assert ran.returncode == 0, ran.stderr
    assert ran.stdout.split() == ["no", "stdin", "ConnectionRefusedError"]
