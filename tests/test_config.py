"""Tests for configuration path resolution (config.py).

Verifies the WITHINGS_MCP_CONFIG_DIR / WITHINGS_MCP_DB_PATH environment
overrides, the packaged defaults, and that the credential paths are derived
from CONFIG_DIR. The module reads os.environ at import time, so each test
reloads it under a controlled environment and the fixture restores the
default afterwards.
"""

import importlib
import os
from pathlib import Path
from unittest.mock import patch

import pytest

from withings_mcp import config

_ENV_KEYS = ("WITHINGS_MCP_CONFIG_DIR", "WITHINGS_MCP_DB_PATH")

# This repository, found from the test's own location rather than from config.
# `conftest.py` stops the session unless the package is this checkout's source.
_REPO = Path(__file__).resolve().parents[1]


@pytest.fixture(autouse=True)
def _restore_config():
    """Reload config back to the ambient environment after each test."""
    yield
    importlib.reload(config)


def _reload_with(env):
    with patch.dict(os.environ, {}, clear=False):
        for key in _ENV_KEYS:
            os.environ.pop(key, None)
        os.environ.update(env)
        importlib.reload(config)
        return config


class TestDefaults:
    def test_a_checkout_keeps_its_files_in_the_checkout(self):
        cfg = _reload_with({})
        assert not cfg.INSTALLED
        assert cfg.CONFIG_DIR == _REPO / "config"
        assert cfg.DB_PATH == _REPO / "withings.db"
        assert cfg.CONFIG_DIR_IS_DEFAULT and cfg.DB_PATH_IS_DEFAULT

    def test_credential_paths_derive_from_config_dir(self):
        cfg = _reload_with({})
        assert cfg.WITHINGS_CLIENT_PATH == cfg.CONFIG_DIR / "withings_client.json"
        assert cfg.WITHINGS_TOKENS_PATH == cfg.CONFIG_DIR / "withings_tokens.json"


class TestEnvOverrides:
    def test_config_dir_override_moves_credential_paths(self):
        cfg = _reload_with({"WITHINGS_MCP_CONFIG_DIR": "/opt/withings/cfg"})
        assert cfg.CONFIG_DIR == Path("/opt/withings/cfg")
        assert cfg.WITHINGS_CLIENT_PATH == Path("/opt/withings/cfg/withings_client.json")
        assert cfg.WITHINGS_TOKENS_PATH == Path("/opt/withings/cfg/withings_tokens.json")

    def test_db_path_override_is_independent_of_config_dir(self):
        cfg = _reload_with(
            {
                "WITHINGS_MCP_CONFIG_DIR": "/opt/withings/cfg",
                "WITHINGS_MCP_DB_PATH": "/var/data/withings.sqlite",
            }
        )
        assert cfg.DB_PATH == Path("/var/data/withings.sqlite")
        # DB override does not drag the config dir with it.
        assert cfg.CONFIG_DIR == Path("/opt/withings/cfg")

    def test_db_path_override_alone_leaves_config_default(self):
        cfg = _reload_with({"WITHINGS_MCP_DB_PATH": "/var/data/withings.sqlite"})
        assert cfg.DB_PATH == Path("/var/data/withings.sqlite")
        assert cfg.CONFIG_DIR == _REPO / "config"
        assert (cfg.CONFIG_DIR_IS_DEFAULT, cfg.DB_PATH_IS_DEFAULT) == (True, False)


class TestTheTokenRule:
    """RFC 6749: `VSCHAR = %x20-7E`, `access-token = 1*VSCHAR`, `refresh-token = 1*VSCHAR`.

    Refusing a token of nothing but spaces is this package's addition.
    """

    def test_inside_a_token_exactly_the_vschar_range_is_accepted(self):
        accepted = {code for code in range(0x80) if config.is_token(f"a{chr(code)}b")}
        assert accepted == set(range(0x20, 0x7F))

    def test_on_its_own_a_space_is_blank(self):
        accepted = {code for code in range(0x80) if config.is_token(chr(code))}
        assert accepted == set(range(0x21, 0x7F))

    @pytest.mark.parametrize("char", ["é", " ", " ", "€", "😀"])
    def test_nothing_outside_ascii_is_accepted(self, char):
        assert not config.is_token(f"a{char}b")

    @pytest.mark.parametrize("value", ["", "   ", None, True, 12345, 1.5, b"abc", ["x"], {"a": 1}])
    def test_blank_and_anything_but_a_string_are_refused(self, value):
        assert not config.is_token(value)


class TestStaticConstants:
    def test_callback_port_and_redirect_uri_are_pinned(self):
        # Registered Withings apps whitelist this exact callback; pin it literally.
        cfg = _reload_with({})
        assert cfg.WITHINGS_CALLBACK_PORT == 8585
        assert cfg.WITHINGS_REDIRECT_URI == "http://localhost:8585"

    def test_scopes_cover_metrics_and_activity(self):
        cfg = _reload_with({})
        scopes = cfg.WITHINGS_SCOPES.split(",")
        assert "user.metrics" in scopes
        assert "user.activity" in scopes
