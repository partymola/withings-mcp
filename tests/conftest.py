"""Redirect the home directory and the package's paths before anything imports it.

`tests/isolation.py` says why it has to happen here. A suite that imports an
installed copy, or another tree's source, stops at once rather than running.
"""

import os
import shutil
import sqlite3
import tempfile
from pathlib import Path

import pytest

from tests import isolation

isolation.redirect_environment()

import withings_mcp  # noqa: E402
from withings_mcp import config, migrate  # noqa: E402

_problem = isolation.checkout_problem(withings_mcp.__file__, Path(__file__).resolve().parents[1])
if _problem:
    # Raised while conftest is imported, so pytest exits with its usage-error
    # status, 4, whatever status is asked for here.
    pytest.exit(f"refusing to run: {_problem}")


@pytest.fixture(autouse=True)
def tripwire(tmp_path_factory):
    """Fail any test in which the mover or the directory helper leaves the temp dirs.

    Its own MonkeyPatch rather than the `monkeypatch` fixture: requesting that
    here sets it up before every module's autouse fixtures, so its teardown
    would undo theirs and put their patched values back after them.
    """
    roots = [tmp_path_factory.getbasetemp(), isolation.SANDBOX]
    wire = isolation.Tripwire(roots, pytest.fail)
    with pytest.MonkeyPatch.context() as patcher:
        patcher.setattr(migrate, "os", wire.module(os))
        patcher.setattr(migrate, "tempfile", wire.module(tempfile))
        patcher.setattr(migrate, "sqlite3", wire.module(sqlite3))
        patcher.setattr(migrate, "shutil", wire.module(shutil))
        patcher.setattr(config, "os", wire.module(os))
        patcher.setattr(config, "sqlite3", wire.module(sqlite3))
        yield wire
