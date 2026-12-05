"""Configuration paths and constants, and how a stored credential is read.

`auth` and `doctor` both judge the token file, and `doctor` may not import `auth`.

Where the files live is decided once, at import, and read-only: every module
binds these paths by value, so a later decision would not reach them all.
"""

import fnmatch
import math
import os
from pathlib import Path
from typing import NamedTuple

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


_LAYOUT = resolve_layout(Path(__file__), _home(), os.environ)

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
