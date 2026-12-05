"""Where the credentials and the cache live, by install layout.

Resolution is tested with explicit roots through `config.resolve_layout`. The
import itself is tested by copying the package into a fake installed tree and
importing it in a child process: in this process the package is a checkout,
and a checkout's old location is the repository itself.
"""

import json
import os
import stat
import sys
from pathlib import Path

import pytest

from tests.layouts import install_copy, run_child
from tests.layouts import purelib as _purelib
from withings_mcp import auth, config, db

_POSIX = sys.platform != "win32"
_AS_ROOT = _POSIX and os.geteuid() == 0
skip_non_posix = pytest.mark.skipif(not _POSIX, reason="POSIX file modes")
skip_as_root = pytest.mark.skipif(_AS_ROOT, reason="root bypasses permission bits")

_NAME = "withings-mcp"
_INSTALLED_SCHEMES = ["posix_prefix", "posix_venv", "nt_venv", "nt", "posix_user", "nt_user"]


def _new_paths(home):
    return home / ".config" / _NAME, home / ".local" / "share" / _NAME / "withings.db"


def _old_paths(module_file):
    root = Path(module_file).resolve().parent.parent.parent
    return root / "config", root / "withings.db"


def _plant(config_dir, db_path):
    config_dir.mkdir(parents=True, exist_ok=True)
    (config_dir / "withings_client.json").write_text("{}")
    (config_dir / "withings_tokens.json").write_text("{}")
    db_path.parent.mkdir(parents=True, exist_ok=True)
    db_path.write_bytes(b"")


def _mode(path):
    return stat.S_IMODE(os.stat(path).st_mode)


@pytest.fixture
def home(tmp_path):
    path = tmp_path / "home"
    path.mkdir()
    return path


# --- Seam A: resolution with explicit roots --------------------------------


@pytest.mark.parametrize("planted", [False, True], ids=["no-files", "files-everywhere"])
@pytest.mark.parametrize("scheme", [*_INSTALLED_SCHEMES, "dist-packages"])
def test_an_installed_package_keeps_its_files_under_the_home_directory(
    tmp_path, home, scheme, planted
):
    if scheme == "dist-packages":
        purelib = tmp_path / "usr" / "lib" / "python3" / "dist-packages"
    else:
        purelib = _purelib(tmp_path / "env", scheme)
    module_file = purelib / "withings_mcp" / "config.py"
    if planted:
        _plant(*_old_paths(module_file))
        _plant(*_new_paths(home))

    layout = config.resolve_layout(module_file, home, _xdg(tmp_path))

    assert layout.installed
    assert (layout.config_dir, layout.db_path) == _new_paths(home)
    assert layout.config_dir_is_default and layout.db_path_is_default
    assert not layout.fell_back


def _xdg(tmp_path):
    """XDG variables pointing away from the home paths, which must not move them."""
    return {
        "XDG_CONFIG_HOME": str(tmp_path / "xdg-config"),
        "XDG_DATA_HOME": str(tmp_path / "xdg-data"),
    }


def _checkout_module_file(tmp_path, kind):
    if kind in ("src-layout", "src-layout-without-pyproject"):
        repo = tmp_path / "repo"
        (repo / "src" / "withings_mcp").mkdir(parents=True)
        if kind == "src-layout":
            (repo / "pyproject.toml").write_text("")
        return repo / "src" / "withings_mcp" / "config.py"
    if kind == "posix_home":
        return _purelib(tmp_path / "prefix", "posix_home") / "withings_mcp" / "config.py"
    if kind == "pip-target":
        return tmp_path / "target" / "withings_mcp" / "config.py"
    if kind == "source-tree-with-a-site-packages-folder":
        repo = tmp_path / "repo"
        (repo / "lib" / "site-packages" / "withings_mcp").mkdir(parents=True)
        (repo / "lib" / "pyproject.toml").write_text("")
        return repo / "lib" / "site-packages" / "withings_mcp" / "config.py"
    if kind == "editable-finder":
        site = tmp_path / "env" / "lib" / "python3.13" / "site-packages"
        return site / "__editable__.withings_mcp-0.11.0" / "withings_mcp" / "config.py"
    raise AssertionError(kind)


@pytest.mark.parametrize("planted", [False, True], ids=["no-files", "files-everywhere"])
@pytest.mark.parametrize(
    "kind",
    [
        "src-layout",
        "src-layout-without-pyproject",
        "posix_home",
        "pip-target",
        "editable-finder",
        "source-tree-with-a-site-packages-folder",
    ],
)
def test_a_checkout_keeps_its_files_where_it_always_has(tmp_path, home, kind, planted):
    module_file = _checkout_module_file(tmp_path, kind)
    if planted:
        _plant(*_old_paths(module_file))
        _plant(*_new_paths(home))

    layout = config.resolve_layout(module_file, home, {})

    assert not layout.installed
    assert (layout.config_dir, layout.db_path) == _old_paths(module_file)
    assert not layout.fell_back


@skip_non_posix
@pytest.mark.parametrize(
    "linked_into, installed",
    [
        ("checkout", False),
        ("checkout-without-pyproject", False),
        ("elsewhere", False),
        ("uv-archive-without-cachedir-tag", False),
        ("uv-archive", True),
        ("site-packages", True),
    ],
)
def test_a_symlinked_package_counts_as_installed_only_where_it_resolves_into_one(
    tmp_path, home, linked_into, installed
):
    """`flit install --symlink` resolves into a checkout; uv's symlink link mode
    resolves into a bucket of its cache."""
    if linked_into in ("checkout", "checkout-without-pyproject"):
        real = tmp_path / "repo" / "src" / "withings_mcp"
        if linked_into == "checkout":
            (tmp_path / "repo").mkdir()
            (tmp_path / "repo" / "pyproject.toml").write_text("")
    elif linked_into == "elsewhere":
        real = tmp_path / "somewhere" / "withings_mcp"
    elif linked_into == "site-packages":
        real = _purelib(tmp_path / "real-env", "posix_venv") / "withings_mcp"
    else:
        real = tmp_path / "cache" / "archive-v0" / "wheel-id" / "withings_mcp"
        if linked_into == "uv-archive":
            (tmp_path / "cache" / "archive-v0").mkdir(parents=True)
            (tmp_path / "cache" / "CACHEDIR.TAG").write_text("Signature: 8a477f597d28d172\n")
    real.mkdir(parents=True)
    (real / "config.py").write_text("")
    purelib = _purelib(tmp_path / "env", "posix_venv")
    purelib.mkdir(parents=True)
    (purelib / "withings_mcp").symlink_to(real, target_is_directory=True)
    module_file = purelib / "withings_mcp" / "config.py"

    layout = config.resolve_layout(module_file, home, {})

    assert layout.installed == installed
    expected = _new_paths(home) if installed else _old_paths(module_file)
    assert (layout.config_dir, layout.db_path) == expected


@pytest.mark.parametrize("installed", [True, False], ids=["installed", "checkout"])
@pytest.mark.parametrize("value", ["", "elsewhere"], ids=["empty", "a-path"])
@pytest.mark.parametrize("variable", ["WITHINGS_MCP_CONFIG_DIR", "WITHINGS_MCP_DB_PATH"])
def test_each_variable_sets_its_own_path_and_only_that(tmp_path, home, installed, value, variable):
    if installed:
        module_file = _purelib(tmp_path / "env", "posix_venv") / "withings_mcp" / "config.py"
        defaults = _new_paths(home)
    else:
        module_file = _checkout_module_file(tmp_path, "src-layout")
        defaults = _old_paths(module_file)

    layout = config.resolve_layout(module_file, home, {variable: value})

    if variable == "WITHINGS_MCP_CONFIG_DIR":
        assert (layout.config_dir, layout.db_path) == (Path(value), defaults[1])
        assert (layout.config_dir_is_default, layout.db_path_is_default) == (False, True)
    else:
        assert (layout.config_dir, layout.db_path) == (defaults[0], Path(value))
        assert (layout.config_dir_is_default, layout.db_path_is_default) == (True, False)


def test_with_no_home_directory_an_installed_package_keeps_its_old_paths(tmp_path):
    module_file = _purelib(tmp_path / "env", "posix_venv") / "withings_mcp" / "config.py"
    layout = config.resolve_layout(module_file, None, {})
    assert layout.installed
    assert (layout.config_dir, layout.db_path) == _old_paths(module_file)
    assert layout.fell_back

    both_set = {"WITHINGS_MCP_CONFIG_DIR": "a", "WITHINGS_MCP_DB_PATH": "b"}
    assert not config.resolve_layout(module_file, None, both_set).fell_back


@skip_as_root
@skip_non_posix
@pytest.mark.parametrize(
    "writable_home, config_exists, expect_new",
    [
        (True, False, (True, True)),
        (False, False, (False, False)),
        (False, True, (True, False)),
    ],
    ids=["home-writable", "home-unwritable", "home-unwritable-config-dir-exists"],
)
def test_a_home_directory_that_cannot_take_the_files_falls_back_per_path(
    tmp_path, home, writable_home, config_exists, expect_new
):
    module_file = _purelib(tmp_path / "env", "posix_venv") / "withings_mcp" / "config.py"
    new_config, new_db = _new_paths(home)
    old_config, old_db = _old_paths(module_file)
    if config_exists:
        new_config.mkdir(parents=True)
    os.chmod(home, 0o700 if writable_home else 0o500)
    try:
        layout = config.resolve_layout(module_file, home, {})
    finally:
        os.chmod(home, 0o700)

    assert layout.config_dir == (new_config if expect_new[0] else old_config)
    assert layout.db_path == (new_db if expect_new[1] else old_db)
    assert (layout.config_fell_back, layout.db_fell_back) == (not expect_new[0], not expect_new[1])
    assert layout.fell_back == (expect_new != (True, True))


@skip_as_root
@skip_non_posix
def test_an_existing_folder_this_user_cannot_write_falls_back(tmp_path, home):
    """As `sudo withings-mcp auth` with HOME kept can leave ~/.config/withings-mcp."""
    module_file = _purelib(tmp_path / "env", "posix_venv") / "withings_mcp" / "config.py"
    new_config, new_db = _new_paths(home)
    old_config, _ = _old_paths(module_file)
    new_config.mkdir(parents=True)
    os.chmod(new_config, 0o500)
    try:
        layout = config.resolve_layout(module_file, home, {})
    finally:
        os.chmod(new_config, 0o700)

    assert (layout.config_dir, layout.config_fell_back) == (old_config, True)
    assert (layout.db_path, layout.db_fell_back) == (new_db, False)


@skip_as_root
@skip_non_posix
@pytest.mark.parametrize(
    "environ, fell_back",
    [
        ({"WITHINGS_MCP_CONFIG_DIR": "a", "WITHINGS_MCP_DB_PATH": "b"}, False),
        ({"WITHINGS_MCP_CONFIG_DIR": "a"}, True),
        ({"WITHINGS_MCP_DB_PATH": "b"}, True),
    ],
    ids=["both-set", "config-dir-set", "db-path-set"],
)
def test_a_path_set_by_a_variable_never_counts_as_falling_back(tmp_path, home, environ, fell_back):
    module_file = _purelib(tmp_path / "env", "posix_venv") / "withings_mcp" / "config.py"
    os.chmod(home, 0o500)
    try:
        layout = config.resolve_layout(module_file, home, environ)
    finally:
        os.chmod(home, 0o700)
    assert layout.fell_back == fell_back


# --- The 0700 directory helper and its callers -----------------------------


@pytest.fixture
def open_umask():
    """0o022, the usual default, under which a plain mkdir gives 0o755."""
    previous = os.umask(0o022)
    yield
    os.umask(previous)


@skip_non_posix
def test_a_new_directory_is_private_and_an_existing_one_is_left_alone(tmp_path, open_umask):
    new = tmp_path / "parent" / "leaf"
    config.make_private_dir(new)
    assert (_mode(new.parent), _mode(new)) == (0o755, 0o700)

    existing = tmp_path / "existing"
    existing.mkdir()
    os.chmod(existing, 0o755)
    config.make_private_dir(existing)
    assert _mode(existing) == 0o755


def _setup_auth_until_the_first_prompt(directory, monkeypatch):
    monkeypatch.setattr(auth, "CONFIG_DIR", directory)
    monkeypatch.setattr(auth, "WITHINGS_CLIENT_PATH", directory / "withings_client.json")
    monkeypatch.setattr(auth, "WITHINGS_TOKENS_PATH", directory / "withings_tokens.json")

    def refuse(*args, **kwargs):
        raise AssertionError("setup_auth went past the prompts")

    def stop(prompt):
        raise KeyboardInterrupt

    monkeypatch.setattr(auth.webbrowser, "open", refuse)
    monkeypatch.setattr(auth, "_CallbackServer", refuse)
    monkeypatch.setattr("builtins.input", stop)
    with pytest.raises(KeyboardInterrupt):
        auth.setup_auth()


def _authorise(directory, monkeypatch):
    """Run setup_auth to the end against a stand-in browser, listener and exchange."""
    directory.mkdir()
    (directory / "withings_client.json").write_text(
        '{"client_id": "fictional-id", "client_secret": "fictional-secret"}'
    )
    monkeypatch.setattr(auth, "CONFIG_DIR", directory)
    monkeypatch.setattr(auth, "WITHINGS_CLIENT_PATH", directory / "withings_client.json")
    monkeypatch.setattr(auth, "WITHINGS_TOKENS_PATH", directory / "withings_tokens.json")
    monkeypatch.setattr("builtins.input", lambda prompt: "y")
    opened = []
    monkeypatch.setattr(auth.webbrowser, "open", opened.append)
    granted = {"access_token": "fictional-a", "refresh_token": "fictional-r"}
    monkeypatch.setattr(auth, "_exchange_code", lambda *args: (granted, None))

    class Listener:
        def __init__(self, address, handler):
            self.handler = handler

        def handle_request(self):
            from urllib.parse import parse_qs, urlencode, urlparse

            state = parse_qs(urlparse(opened[0]).query)["state"][0]
            request = self.handler.__new__(self.handler)
            request.path = "/?" + urlencode({"state": state, "code": "fictional-code"})
            request._respond = lambda status, message: None
            request.do_GET()

        def server_close(self):
            pass

    monkeypatch.setattr(auth, "_CallbackServer", Listener)
    auth.setup_auth()


@pytest.mark.parametrize("from_uv_cache", [True, False], ids=["uvx", "an-environment"])
def test_the_registration_hint_survives_a_uv_cache_clean(
    tmp_path, monkeypatch, capsys, from_uv_cache
):
    monkeypatch.setattr(auth, "RUNS_FROM_UV_CACHE", from_uv_cache)
    monkeypatch.setattr(auth.sys, "executable", "/opt/an-env/bin/python")
    _authorise(tmp_path / "config", monkeypatch)
    out = capsys.readouterr().out
    command = out.split("claude mcp add -s user withings -- ", 1)[1].strip()
    assert command == ("uvx withings-mcp" if from_uv_cache else "/opt/an-env/bin/withings-mcp")


@pytest.mark.parametrize(
    "case, expected",
    [("in-a-bucket", True), ("no-cachedir-tag", False), ("not-a-bucket", False)],
)
def test_a_uv_cache_environment_is_recognised(tmp_path, case, expected):
    cache = tmp_path / "cache"
    bucket = cache / ("archive-v0" if case != "not-a-bucket" else "environments-v2")
    bucket.mkdir(parents=True)
    if case != "no-cachedir-tag":
        (cache / "CACHEDIR.TAG").write_text("Signature: 8a477f597d28d172789f06886806bc55\n")
    module_file = _purelib(bucket / "env-id", "posix_venv") / "withings_mcp" / "config.py"
    assert (config._uv_cache(module_file) is not None) is expected


@skip_non_posix
@pytest.mark.parametrize("caller", ["get_db", "save_json", "setup_auth"])
def test_every_caller_creates_its_directory_private(tmp_path, monkeypatch, open_umask, caller):
    directory = tmp_path / "made-here"
    if caller == "get_db":
        db.get_db(directory / "withings.db").close()
    elif caller == "save_json":
        auth._save_json(directory / "withings_tokens.json", {"refresh_token": "fictional"})
    else:
        _setup_auth_until_the_first_prompt(directory, monkeypatch)
    assert _mode(directory) == 0o700


# --- Seam B: the real import, from a copy in a fake installed tree ---------

_REPORT = """
import json
from withings_mcp import auth, config, db, helpers
print(json.dumps({
    "file": config.__file__,
    "installed": config.INSTALLED,
    "fell_back": config.FELL_BACK,
    "config": [str(config.CONFIG_DIR), str(auth.CONFIG_DIR)],
    "client": [str(config.WITHINGS_CLIENT_PATH), str(auth.WITHINGS_CLIENT_PATH),
               str(helpers.WITHINGS_CLIENT_PATH)],
    "tokens": [str(config.WITHINGS_TOKENS_PATH), str(auth.WITHINGS_TOKENS_PATH),
               str(helpers.WITHINGS_TOKENS_PATH)],
    "db": [str(config.DB_PATH), str(db.DB_PATH)],
}))
"""


def _report(purelib, home, prelude="", env=None):
    result = run_child(purelib, home, prelude + _REPORT, env)
    assert result.returncode == 0, result.stderr
    report = json.loads(result.stdout)
    assert Path(report["file"]).resolve().is_relative_to(purelib.resolve()), report["file"]
    return report


def _all_equal(report, config_dir, db_path):
    def same(values, expected):
        return {Path(v).resolve() for v in values} == {Path(expected).resolve()}

    return (
        same(report["config"], config_dir)
        and same(report["client"], config_dir / "withings_client.json")
        and same(report["tokens"], config_dir / "withings_tokens.json")
        and same(report["db"], db_path)
    )


def test_an_installed_copy_resolves_every_module_to_the_home_paths(tmp_path, home):
    purelib = install_copy(_purelib(tmp_path / "env", "venv"))
    report = _report(purelib, home, env=_xdg(tmp_path))
    assert report["installed"] is True
    assert _all_equal(report, *_new_paths(home))
    assert list(home.iterdir()) == [], "importing created files"


def test_a_checkout_copy_resolves_every_module_to_the_old_paths(tmp_path, home):
    repo = tmp_path / "repo"
    (repo / "pyproject.toml").parent.mkdir(parents=True)
    (repo / "pyproject.toml").write_text("")
    purelib = repo / "src"
    purelib.mkdir()
    install_copy(purelib)
    report = _report(purelib, home)
    assert report["installed"] is False
    assert _all_equal(report, repo / "config", repo / "withings.db")


@skip_as_root
@skip_non_posix
def test_an_unwritable_home_puts_every_module_on_the_old_paths(tmp_path, home):
    purelib = install_copy(_purelib(tmp_path / "env", "venv"))
    os.chmod(home, 0o500)
    try:
        report = _report(purelib, home)
    finally:
        os.chmod(home, 0o700)
    assert report["fell_back"] is True
    assert _all_equal(report, purelib.parent / "config", purelib.parent / "withings.db")


_NO_HOME = """
import pathlib
def _no_home(cls):
    raise RuntimeError("no home directory")
pathlib.Path.home = classmethod(_no_home)
"""


def test_a_home_directory_that_cannot_be_found_does_not_break_the_import(tmp_path, home):
    purelib = install_copy(_purelib(tmp_path / "env", "venv"))
    report = _report(purelib, home, prelude=_NO_HOME)
    assert report["fell_back"] is True
    assert _all_equal(report, purelib.parent / "config", purelib.parent / "withings.db")


@skip_non_posix
def test_a_relative_home_directory_is_not_used(tmp_path, home):
    purelib = install_copy(_purelib(tmp_path / "env", "venv"))
    report = _report(purelib, home, env={"HOME": "relative-home"})
    assert _all_equal(report, purelib.parent / "config", purelib.parent / "withings.db")


@pytest.mark.parametrize("in_uv_cache", [True, False], ids=["uv-cache", "a-venv"])
def test_the_import_knows_whether_it_runs_from_the_uv_cache(tmp_path, home, in_uv_cache):
    cache = tmp_path / "uv-cache"
    if in_uv_cache:
        cache.mkdir()
        (cache / "CACHEDIR.TAG").write_text("Signature: 8a477f597d28d172789f06886806bc55\n")
        root = cache / "archive-v0" / "env-id"
    else:
        root = tmp_path / "env"
    site = install_copy(_purelib(root, "venv"))
    code = "from withings_mcp import auth\nprint(auth.RUNS_FROM_UV_CACHE)\n"
    result = run_child(site, home, code)
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == str(in_uv_cache)


def test_a_fresh_install_creates_its_database_on_first_use(tmp_path, home):
    purelib = install_copy(_purelib(tmp_path / "env", "venv"))
    result = run_child(purelib, home, "from withings_mcp import db\ndb.get_db().close()\n")
    assert result.returncode == 0, result.stderr
    _, db_path = _new_paths(home)
    assert db_path.is_file()
    if _POSIX:
        assert _mode(db_path.parent) == 0o700
