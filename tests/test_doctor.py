"""Tests for the doctor subcommand.

The properties under test are the ones that make a diagnostic trustworthy
rather than merely informative: it must not create the database it is asked to
inspect, it must not print a credential, and it must survive the broken setups
it exists to describe.

The credential placeholders below are defined here rather than in
`tests/fixtures.py`: that module is the factory for health measurements, and
putting token-shaped strings in it would invite exactly the confusion its rule
exists to prevent. No measurement value appears in this file.
"""

import contextlib
import json
import os
import sqlite3
import sys
import threading
import time
from datetime import date, timedelta
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from tests.fixtures import DEEP_JSON
from tests.layouts import fake_env, install_copy, purelib, run_child
from withings_mcp import auth, config, db, doctor

FAKE_CLIENT_SECRET = "not-a-real-secret-0000"
FAKE_ACCESS_TOKEN = "fake-access-token-0000"
FAKE_REFRESH_TOKEN = "fake-refresh-token-0000"
FAKE_USER_ID = 12345678

_POSIX = sys.platform != "win32"

# Windows has no mode bits, and os.access there consults neither those nor ACLs,
# so the permission findings cannot fire at all. These tests assert a semantics
# the platform does not have, and skip rather than being made to pass.
skip_non_posix = pytest.mark.skipif(not _POSIX, reason="POSIX-only file semantics")

# A separate reason from the one above: the case cannot even be constructed.
skip_illegal_on_windows = pytest.mark.skipif(
    not _POSIX, reason="`?` is not a legal Windows filename"
)

# os.access ignores permission bits under CAP_DAC_OVERRIDE, so every permissions
# test below is meaningless as root. os.geteuid is POSIX-only and this is
# evaluated at import, so the platform test has to be the left operand or a
# Windows run dies here rather than skipping.
skip_as_root = pytest.mark.skipif(
    _POSIX and os.geteuid() == 0, reason="root bypasses permission bits"
)


def _write_client(config_dir, client_id="fake-client-id-0000"):
    config_dir.mkdir(parents=True, exist_ok=True)
    (config_dir / "withings_client.json").write_text(
        json.dumps({"client_id": client_id, "client_secret": FAKE_CLIENT_SECRET})
    )


def _write_tokens(config_dir, expires_at=None, **overrides):
    config_dir.mkdir(parents=True, exist_ok=True)
    payload = {
        "access_token": FAKE_ACCESS_TOKEN,
        "refresh_token": FAKE_REFRESH_TOKEN,
        "userid": FAKE_USER_ID,
        "expires_at": time.time() + 3600 if expires_at is None else expires_at,
    }
    payload.update(overrides)
    (config_dir / "withings_tokens.json").write_text(json.dumps(payload))
    return config_dir / "withings_tokens.json"


@pytest.fixture
def setup(tmp_path, monkeypatch):
    """Point config at a throwaway directory, credentials absent by default."""
    config_dir = tmp_path / "config"
    db_path = tmp_path / "withings.db"
    monkeypatch.setattr(config, "CONFIG_DIR", config_dir)
    monkeypatch.setattr(config, "DB_PATH", db_path)
    monkeypatch.setattr(config, "WITHINGS_CLIENT_PATH", config_dir / "withings_client.json")
    monkeypatch.setattr(config, "WITHINGS_TOKENS_PATH", config_dir / "withings_tokens.json")
    return config_dir, db_path


def _named(findings, name):
    return [f for f in findings if f.name == name]


def _severities(findings, name):
    return {f.severity for f in _named(findings, name)}


def _advice(findings):
    """Everything the findings say. `format_report` drops an OK finding's fix, so not that."""
    return " ".join(f"{f.detail} {f.fix or ''}" for f in findings)


# The way out for a cache in use that cannot be used, with no previous install's
# cache to come. The sync comes before the clients start: their first read syncs
# the default span, and `--days` reaches back on a type's first sync only.
_SET_ASIDE = (
    "Quit every MCP client, and move {} out of its folder. Then run `withings-mcp sync "
    "--days N` to fetch N days of history, and start them again. Whatever the cache you moved "
    "holds stays in that file. Or restore the database from a backup."
)


class TestNeverCreatesTheDatabase:
    """Invariant 1 and 2 - the reason the command exists.

    A wrong path must still report as missing. Opening it through db.get_db()
    would manufacture an empty database there and destroy the evidence.
    """

    def test_run_against_absent_db_creates_nothing(self, setup):
        _, db_path = setup
        doctor.run_checks()
        assert not db_path.exists()

    def test_absent_db_is_reported_not_created(self, setup):
        _, db_path = setup
        findings = doctor.check_database()
        assert _severities(findings, "database") == {doctor.WARN}
        assert str(db_path) in findings[0].detail

    def test_full_run_leaves_no_new_files(self, setup):
        config_dir, _ = setup
        before = set(config_dir.parent.rglob("*"))
        doctor.run_checks()
        assert set(config_dir.parent.rglob("*")) == before


class TestResolvedPaths:
    """The first thing to establish when a working setup looks empty.

    The source is read from what config decided at import, not from the
    environment now, which can differ from what the paths were built from.
    """

    def test_a_path_set_by_its_variable_is_named_as_the_source(self, setup, monkeypatch):
        monkeypatch.setattr(config, "DB_PATH_IS_DEFAULT", False)
        detail = _named(doctor.check_environment(), "database path")[0].detail
        assert "from $WITHINGS_MCP_DB_PATH" in detail

    def test_a_default_path_says_which_default(self, setup, monkeypatch):
        monkeypatch.setattr(config, "CONFIG_DIR_IS_DEFAULT", True)
        monkeypatch.setattr(config, "DB_PATH_IS_DEFAULT", True)
        findings = doctor.check_environment()
        details = [f.detail for f in findings if f.name in ("config path", "database path")]
        assert len(details) == 2
        assert all("(default for a source checkout)" in d for d in details)

    def test_an_empty_variable_is_not_reported_as_the_default(self, setup, monkeypatch):
        """config.py takes the variable as it is, so empty means the working directory.

        Calling that "default" sends the reader hunting the wrong fault.
        """
        monkeypatch.setattr(config, "DB_PATH_IS_DEFAULT", False)
        monkeypatch.setattr(config, "DB_PATH", Path(""))
        detail = _named(doctor.check_environment(), "database path")[0].detail
        assert "default" not in detail
        assert "working directory" in detail


class TestStaysOffline:
    """Invariant: no code path can reach the token-writing half of the server.

    Asserted structurally rather than by behaviour. `auth.refresh_token` sends
    the stored refresh token and rewrites the file, so a diagnostic that
    imported it could disturb whichever host owns the
    credentials - and no test watching a healthy setup would notice.
    """

    def _imported_names(self):
        """Every module name doctor.py imports, dotted forms included."""
        import ast
        from pathlib import Path

        tree = ast.parse(Path(doctor.__file__).read_text())
        names = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom):
                # `from . import x` has no module; `from .x import y` has both.
                for alias in node.names:
                    names.add(f"{node.module}.{alias.name}" if node.module else alias.name)
                if node.module:
                    names.add(node.module)
            elif isinstance(node, ast.Import):
                names.update(a.name for a in node.names)
        return names

    def test_doctor_imports_neither_auth_nor_api(self):
        # Match on the last dotted segment so `import withings_mcp.auth` is
        # caught as well as `from . import auth`.
        segments = {seg for name in self._imported_names() for seg in name.split(".")}
        assert "auth" not in segments
        assert "api" not in segments

    def test_doctor_imports_nothing_else_from_the_package(self):
        """A subset assertion would pass for any new sibling import.

        The siblings are read from the package directory, so every module is
        covered without a list to keep up, `migrate`, which moves files, among them.
        """
        package = Path(doctor.__file__).parent
        modules = {p.stem for p in package.glob("*.py")} | {
            p.name for p in package.iterdir() if (p / "__init__.py").exists()
        }
        modules -= {"__init__", "doctor"}
        assert {"auth", "api", "migrate", "tools"} <= modules
        siblings = {
            seg for name in self._imported_names() for seg in name.split(".") if seg in modules
        }
        assert siblings == {"config", "db"}


class TestNoCredentialLeaks:
    """No credential value reaches the report."""

    def test_no_fragment_of_any_credential_appears(self, setup):
        """Whole-string absence would miss a truncated token or a user id.

        Both are things a well-meaning edit adds - "tokens present (abc12345)" -
        and both are named as identifiers by this repo's data-safety rules.
        """
        config_dir, _ = setup
        _write_client(config_dir)
        _write_tokens(config_dir)
        report = doctor.format_report(doctor.run_checks())

        for secret in (FAKE_CLIENT_SECRET, FAKE_ACCESS_TOKEN, FAKE_REFRESH_TOKEN):
            runs = {secret[i : i + 8] for i in range(len(secret) - 7)}
            assert not any(run in report for run in runs)
        assert str(FAKE_USER_ID) not in report

    def test_malformed_credential_file_content_is_not_echoed(self, setup):
        config_dir, _ = setup
        config_dir.mkdir(parents=True, exist_ok=True)
        (config_dir / "withings_tokens.json").write_text(
            '{"access_token": "' + FAKE_ACCESS_TOKEN + '", oops'
        )
        report = doctor.format_report(doctor.check_credentials())
        assert FAKE_ACCESS_TOKEN not in report


class TestExitStatus:
    """Invariant 4."""

    def test_failures_exit_nonzero(self):
        findings = [doctor.Finding("x", doctor.FAIL, "broken")]
        assert doctor.exit_code(findings) == 1

    def test_warnings_alone_exit_zero(self):
        findings = [doctor.Finding("x", doctor.WARN, "odd"), doctor.Finding("y", doctor.OK, "fine")]
        assert doctor.exit_code(findings) == 0


class TestNoCheckCanEndTheRun:
    """Invariant 5 - a diagnostic that dies on a broken setup is worthless."""

    def test_raising_check_becomes_a_finding(self, setup, monkeypatch):
        def check_database():
            raise RuntimeError(FAKE_ACCESS_TOKEN)

        monkeypatch.setattr(doctor, "check_database", check_database)
        findings = doctor.run_checks()
        assert any(f.severity == doctor.FAIL and f.name == "check_database" for f in findings)
        # The run continues: later checks still contribute.
        assert _named(findings, "config path")

    def test_exception_message_is_not_reported(self, setup, monkeypatch):
        """The checks read token files; a message could carry one."""

        def check_credentials():
            raise RuntimeError(FAKE_REFRESH_TOKEN)

        monkeypatch.setattr(doctor, "check_credentials", check_credentials)
        report = doctor.format_report(doctor.run_checks())
        assert FAKE_REFRESH_TOKEN not in report
        assert "RuntimeError" in report


class TestAwkwardPaths:
    """Invariant 6 - the read-only URI must survive characters with URI meaning."""

    # `#` is legal on both platforms and is the character the escaping exists
    # for, so the Windows run still exercises `quote(os.fsencode(...))`.
    @pytest.mark.parametrize(
        "name",
        [
            "with#hash.db",
            pytest.param("with?query.db", marks=skip_illegal_on_windows),
            "plain.db",
        ],
    )
    def test_existing_db_is_read_without_being_touched(self, tmp_path, monkeypatch, name):
        """An unescaped `#` truncates the URI and reopens the file writable.

        The database must exist for this to mean anything: on a missing path
        check_database returns before opening anything, which would pass
        whatever the encoding did.
        """
        target = tmp_path / name
        db.get_db(target).close()
        before = (target.stat().st_mtime_ns, target.read_bytes())

        monkeypatch.setattr(config, "DB_PATH", target)
        findings = doctor.check_database()

        assert doctor.OK in _severities(findings, "schema")
        assert (target.stat().st_mtime_ns, target.read_bytes()) == before
        assert not list(tmp_path.glob("*-journal")) and not list(tmp_path.glob("*-wal"))

    def test_readonly_connection_refuses_writes(self, tmp_path):
        target = tmp_path / "with#hash.db"
        conn = db.get_db(target)
        conn.close()
        with doctor._open_db_readonly(target) as ro:
            with pytest.raises(sqlite3.OperationalError):
                ro.execute("CREATE TABLE nope (x INTEGER)")


class TestFreshness:
    """Invariant 7 - staleness is judged on the newest row across all types."""

    def _seed(self, db_path, when, table="activities"):
        """Insert directly: the property under test is MAX(date), not the writers."""
        conn = db.get_db(db_path)
        conn.execute(f"INSERT INTO {table} (date) VALUES (?)", (when,))
        conn.commit()
        conn.close()

    def test_recent_data_reads_ok(self, setup):
        _, db_path = setup
        self._seed(db_path, date.today().isoformat())
        assert _severities(doctor.check_database(), "cache") == {doctor.OK}

    def test_long_stale_data_warns(self, setup):
        _, db_path = setup
        self._seed(db_path, (date.today() - timedelta(days=30)).isoformat())
        assert _severities(doctor.check_database(), "cache") == {doctor.WARN}

    def test_one_fresh_type_keeps_the_cache_ok(self, setup):
        """Body and workouts lag by design when nothing was logged."""
        _, db_path = setup
        self._seed(db_path, date.today().isoformat())
        conn = db.get_db(db_path)
        conn.execute(
            "INSERT INTO workouts (date, startdate, enddate) VALUES (?, ?, ?)",
            ((date.today() - timedelta(days=90)).isoformat(), "2026-01-01", "2026-01-01"),
        )
        conn.commit()
        conn.close()
        assert _severities(doctor.check_database(), "cache") == {doctor.OK}

    def test_empty_database_warns(self, setup):
        _, db_path = setup
        db.get_db(db_path).close()
        assert _severities(doctor.check_database(), "cache") == {doctor.WARN}


class TestSchemaDrift:
    """Invariant 8 - report only what the next ordinary open will not repair."""

    def test_matching_schema_is_ok(self, setup):
        _, db_path = setup
        db.get_db(db_path).close()
        assert _severities(doctor.check_database(), "schema") == {doctor.OK}

    def test_missing_table_warns(self, setup):
        _, db_path = setup
        conn = db.get_db(db_path)
        conn.execute("DROP TABLE workouts")
        conn.commit()
        conn.close()
        (found,) = _named(doctor.check_database(), "schema")
        assert found.severity == doctor.WARN
        # Once a type has synced, a sync starts from its last success.
        assert found.detail == (
            "1 table(s) absent: workouts. They are recreated empty on the next open, and a "
            "sync only fetches from each type's last success."
        )
        assert found.fix == _SET_ASIDE.format(db_path)

    def test_missing_column_fails(self, setup):
        """withings-mcp has no migration step, so a missing column stays missing."""
        _, db_path = setup
        conn = db.get_db(db_path)
        conn.execute("DROP TABLE activities")
        conn.execute("CREATE TABLE activities (id INTEGER PRIMARY KEY, date TEXT NOT NULL)")
        conn.commit()
        conn.close()
        found = _named(doctor.check_database(), "schema")
        lacking = "/".join(sorted(doctor._reference_schema()["activities"] - {"id", "date"}))
        assert [(f.detail, f.fix) for f in found if f.severity == doctor.FAIL] == [
            (
                f"The database lacks columns this version uses: activities.{lacking}. "
                "Syncing those tables will fail.",
                _SET_ASIDE.format(db_path),
            )
        ]

    def test_corrupt_file_fails_without_raising(self, setup):
        _, db_path = setup
        db_path.write_bytes(b"this is not a database")
        assert doctor.FAIL in _severities(doctor.check_database(), "database")


class TestCredentials:
    """Invariants 9 and 10."""

    def test_missing_client_file_fails(self, setup):
        assert doctor.FAIL in _severities(doctor.check_credentials(), "app config")

    @pytest.mark.parametrize(
        "file_name, finding",
        [("withings_client.json", "app config"), ("withings_tokens.json", "credentials")],
        ids=["client-file", "token-file"],
    )
    def test_a_credential_file_nested_too_deeply_is_reported_as_unreadable(
        self, setup, file_name, finding
    ):
        """It raises RecursionError at the parse, which is not a ValueError, and
        "this check could not run, please report a bug" is the wrong answer."""
        config_dir, _ = setup
        _write_client(config_dir)
        _write_tokens(config_dir)
        (config_dir / file_name).write_text(DEEP_JSON)
        findings = doctor.check_credentials()
        assert _severities(findings, finding) == {doctor.FAIL}
        assert "unreadable or malformed" in _named(findings, finding)[0].detail

    def test_client_file_without_secret_fails(self, setup):
        config_dir, _ = setup
        config_dir.mkdir(parents=True, exist_ok=True)
        (config_dir / "withings_client.json").write_text(json.dumps({"client_id": "abc"}))
        assert doctor.FAIL in _severities(doctor.check_credentials(), "app config")

    def test_complete_credentials_read_ok(self, setup):
        config_dir, _ = setup
        _write_client(config_dir)
        _write_tokens(config_dir)
        findings = doctor.check_credentials()
        assert _severities(findings, "app config") == {doctor.OK}
        assert _severities(findings, "credentials") == {doctor.OK}

    def test_missing_refresh_token_fails(self, setup):
        config_dir, _ = setup
        _write_client(config_dir)
        _write_tokens(config_dir, refresh_token="")
        assert doctor.FAIL in _severities(doctor.check_credentials(), "credentials")

    @pytest.mark.parametrize(
        "access", ["", "   ", 12345], ids=["blank", "whitespace", "not-a-string"]
    )
    def test_a_refresh_token_with_no_access_token_is_not_a_reason_to_re_authorise(
        self, setup, access
    ):
        """A refresh that delivers only a refresh token saves this on purpose,
        and the next call refreshes from it; `auth` would rotate a shared file."""
        config_dir, _ = setup
        _write_client(config_dir)
        _write_tokens(config_dir, access_token=access, expires_at=0)
        findings = doctor.check_credentials()
        assert _severities(findings, "credentials") == {doctor.OK}
        assert "the next call refreshes from it" in _named(findings, "credentials")[0].detail
        assert _severities(findings, "access token") == {doctor.OK}
        assert "auth" not in _advice(findings)

    @pytest.mark.parametrize(
        "refresh", ["", "   ", 12345], ids=["blank", "whitespace", "not-a-string"]
    )
    def test_no_token_at_all_names_both(self, setup, refresh):
        config_dir, _ = setup
        _write_client(config_dir)
        _write_tokens(config_dir, access_token="", refresh_token=refresh)
        findings = doctor.check_credentials()
        assert _severities(findings, "credentials") == {doctor.FAIL}
        assert "access_token, refresh_token" in _named(findings, "credentials")[0].detail

    def test_a_token_holding_every_legal_character_class_is_present(self, setup):
        config_dir, _ = setup
        _write_client(config_dir)
        _write_tokens(
            config_dir, access_token="tok.a-b_c~d/e+f= g", refresh_token="ref.a-b_c~d/e+f="
        )
        findings = doctor.check_credentials()
        assert _named(findings, "credentials")[0].detail == "access and refresh tokens present"

    @pytest.mark.parametrize(
        "contents, refreshes",
        [
            ('{"refresh_token": "r"}', True),
            ('{"access_token": "a", "refresh_token": "r"}', True),
            ('{"access_token": "a", "refresh_token": "r", "expires_at": null}', True),
            ('{"access_token": "a", "refresh_token": "r", "expires_at": "soon"}', True),
            ('{"access_token": "a", "refresh_token": "r", "expires_at": Infinity}', True),
            ('{"access_token": "a", "refresh_token": "r", "expires_at": -Infinity}', True),
            ('{"access_token": "a", "refresh_token": "r", "expires_at": NaN}', True),
            ('{"access_token": "a", "refresh_token": "r", "expires_at": 1' + "0" * 400 + "}", True),
            ('{"access_token": "a", "refresh_token": "r", "expires_at": -1e308}', True),
            ('{"access_token": "", "refresh_token": "r", "expires_at": 1e308}', True),
            ('{"access_token": "", "refresh_token": "r", "expires_at": 9999999999}', True),
            ('{"access_token": "a\\nb", "refresh_token": "r", "expires_at": 9999999999}', True),
            ('{"access_token": "a", "refresh_token": "r", "expires_at": 1e308}', False),
            ('{"access_token": "a", "refresh_token": "r", "expires_at": 1700000000000}', False),
        ],
        ids=[
            "only-a-refresh-token",
            "absent",
            "null",
            "text",
            "infinity",
            "negative-infinity",
            "nan",
            "401-digits",
            "huge-and-negative",
            "huge-with-no-access-token",
            "future-with-a-blank-access-token",
            "future-with-a-malformed-access-token",
            "huge",
            "milliseconds",
        ],
    )
    def test_the_expiry_advice_agrees_with_what_the_next_call_does(
        self, setup, monkeypatch, contents, refreshes
    ):
        """Advising `auth` for a file the next call repairs rotates a token file
        other hosts may share. A finite expiry past the calendar is the opposite
        case: the token is sent until it is rejected, and no refresh runs."""
        config_dir, _ = setup
        _write_client(config_dir)
        path = config_dir / "withings_tokens.json"
        path.write_text(contents)

        findings = doctor.check_credentials()
        assert ("auth" not in _advice(findings)) == refreshes
        assert _severities(findings, "access token") == {doctor.OK if refreshes else doctor.WARN}

        monkeypatch.setattr(auth, "WITHINGS_TOKENS_PATH", path)
        monkeypatch.setattr(auth, "WITHINGS_CLIENT_PATH", config_dir / "withings_client.json")
        monkeypatch.setattr(auth, "_unsaved", None)
        answer = MagicMock()
        answer.__enter__.return_value.read.return_value = json.dumps(
            {"status": 0, "body": {"access_token": "tok-new", "refresh_token": "ref-new"}}
        ).encode()
        opener = MagicMock(return_value=answer)
        with patch.object(auth.urllib.request, "urlopen", opener):
            auth.refresh_token()
        assert opener.call_count == (1 if refreshes else 0)

    @pytest.mark.parametrize("access", ["", "   ", 12345, "a\nb"], ids=repr)
    def test_an_access_token_the_next_call_will_not_send_is_not_called_valid(self, setup, access):
        """Its expiry can be in the future, and the next call refreshes all the same."""
        config_dir, _ = setup
        _write_client(config_dir)
        _write_tokens(config_dir, access_token=access, expires_at=time.time() + 3600)
        found = _named(doctor.check_credentials(), "access token")[0]
        assert found.severity == doctor.OK
        assert "valid until" not in found.detail
        assert "the next call refreshes" in found.detail

    def test_an_access_token_the_next_call_will_send_is_called_valid(self, setup):
        config_dir, _ = setup
        _write_client(config_dir)
        _write_tokens(config_dir, expires_at=time.time() + 3600)
        found = _named(doctor.check_credentials(), "access token")[0]
        assert found.severity == doctor.OK
        assert "valid until" in found.detail

    @pytest.mark.parametrize(
        "contents",
        [
            '{"access_token": "a"}',
            '{"access_token": "a", "refresh_token": "   ", "expires_at": "x"}',
            '{"access_token": "", "refresh_token": "", "expires_at": 9999999999}',
        ],
        ids=["no-refresh-token", "malformed-refresh-token", "no-token-with-a-future-expiry"],
    )
    def test_an_unusable_expiry_with_nothing_to_refresh_from_still_advises_auth(
        self, setup, contents
    ):
        """The next call has nothing to send, so `auth` is the remedy here."""
        config_dir, _ = setup
        _write_client(config_dir)
        (config_dir / "withings_tokens.json").write_text(contents)
        findings = doctor.check_credentials()
        assert _severities(findings, "access token") == {doctor.WARN}
        assert "withings-mcp auth" in _named(findings, "access token")[0].fix

    def test_expired_access_token_is_normal(self, setup):
        """Withings access tokens last three hours; expiry between syncs is routine."""
        config_dir, _ = setup
        _write_client(config_dir)
        _write_tokens(config_dir, expires_at=time.time() - 60)
        assert _severities(doctor.check_credentials(), "access token") == {doctor.OK}

    def test_milliseconds_expiry_warns_without_raising(self, setup):
        config_dir, _ = setup
        _write_client(config_dir)
        _write_tokens(config_dir, expires_at=time.time() * 1000)
        assert _severities(doctor.check_credentials(), "access token") == {doctor.WARN}

    @skip_as_root
    @skip_non_posix
    def test_a_read_only_config_directory_fails(self, setup):
        """The save writes a new file in the directory and renames it over."""
        config_dir, _ = setup
        _write_client(config_dir)
        _write_tokens(config_dir)
        os.chmod(config_dir, 0o500)
        try:
            findings = doctor.check_credentials()
            assert doctor.FAIL in _severities(findings, "credentials")
            detail = " ".join(f.detail for f in _named(findings, "credentials"))
            assert "does not allow this user to create files in it" in detail
        finally:
            os.chmod(config_dir, 0o700)

    @skip_as_root
    @skip_non_posix
    def test_a_symlinked_token_file_is_checked_where_the_save_writes(self, setup):
        """The save follows the link, so the directory it needs is the
        target's; checking the link's own reports the opposite of the truth."""
        config_dir, _ = setup
        _write_client(config_dir)
        path = _write_tokens(config_dir)
        target_dir = config_dir.parent / "secrets"
        target_dir.mkdir()
        os.replace(path, target_dir / path.name)
        path.symlink_to(target_dir / path.name)
        os.chmod(target_dir, 0o500)
        try:
            assert doctor.FAIL in _severities(doctor.check_credentials(), "credentials")
        finally:
            os.chmod(target_dir, 0o700)

    @skip_as_root
    @skip_non_posix
    def test_a_read_only_token_file_is_not_a_problem(self, setup):
        """os.replace needs nothing on the file, so reporting this would be false."""
        config_dir, _ = setup
        _write_client(config_dir)
        path = _write_tokens(config_dir)
        os.chmod(path, 0o400)
        try:
            findings = doctor.check_credentials()
            assert doctor.FAIL not in _severities(findings, "credentials")
        finally:
            os.chmod(path, 0o600)


class TestSyncLog:
    def _log(self, db_path, rows):
        conn = db.get_db(db_path)
        for data_type, status, notes in rows:
            db.log_sync(conn, data_type, status, notes=notes)
        conn.commit()
        conn.close()

    def test_clean_log_is_ok(self, setup):
        _, db_path = setup
        self._log(db_path, [("activity", "ok", None)])
        assert _severities(doctor.check_sync_health(), "sync log") == {doctor.OK}

    def test_auth_failure_fails(self, setup):
        """Plain `sync`: once a type has synced, a sync starts from its last success."""
        _, db_path = setup
        self._log(db_path, [("activity", "auth_error", None)])
        (found,) = _named(doctor.check_sync_health(), "sync log")
        assert found.severity == doctor.FAIL
        assert found.fix == (
            "Run `withings-mcp auth` if this is an auth failure, then `withings-mcp sync`."
        )

    def test_rate_limit_warns(self, setup):
        _, db_path = setup
        self._log(db_path, [("body", "partial", "rate limited")])
        assert _severities(doctor.check_sync_health(), "sync log") == {doctor.WARN}

    def test_only_the_latest_attempt_per_type_counts(self, setup):
        """A fault fixed last week must stop being reported."""
        _, db_path = setup
        self._log(db_path, [("activity", "error", "boom"), ("activity", "ok", None)])
        assert _severities(doctor.check_sync_health(), "sync log") == {doctor.OK}

    def test_a_backfill_mark_is_not_read_as_a_failure(self, setup):
        """A merge writes one where the cache in use may have no row of that type yet."""
        _, db_path = setup
        self._log(db_path, [("activity", "backfill", None)])
        assert _severities(doctor.check_sync_health(), "sync log") == {doctor.OK}

    def test_absent_database_reports_nothing(self, setup):
        assert doctor.check_sync_health() == []


class TestTheCommandItself:
    """run_doctor joins run_checks, format_report and exit_code.

    Tested end to end because each of those passing separately says nothing
    about the command a user runs: a run_doctor reduced to `return 0` would
    leave the rest of this file green.
    """

    def test_a_broken_setup_prints_findings_and_exits_one(self, setup, capsys):
        assert doctor.run_doctor() == 1
        out = capsys.readouterr().out
        assert "app config" in out
        assert "need fixing" in out

    def test_remediation_is_printed_for_a_failure(self, setup, capsys):
        """The fix line is half of what the command is for."""
        doctor.run_doctor()
        out = capsys.readouterr().out
        assert "->" in out
        assert "withings-mcp auth" in out

    def test_a_healthy_setup_prints_no_remediation(self, setup, capsys, monkeypatch):
        monkeypatch.setattr(doctor, "run_checks", lambda: [doctor.Finding("x", doctor.OK, "fine")])
        assert doctor.run_doctor() == 0
        out = capsys.readouterr().out
        assert "All checks passed." in out
        assert "->" not in out


class TestEveryCheckRuns:
    def test_a_raising_check_does_not_stop_the_ones_after_it(self, setup, monkeypatch):
        """Asserting on an EARLIER check cannot observe continuation."""
        sentinel = doctor.Finding("sentinel", doctor.OK, "ran")

        def check_database():
            raise RuntimeError(FAKE_ACCESS_TOKEN)

        monkeypatch.setattr(doctor, "check_database", check_database)
        monkeypatch.setattr(doctor, "check_sync_health", lambda: [sentinel])

        findings = doctor.run_checks()
        assert sentinel in findings
        assert any(f.name == "check_database" and f.severity == doctor.FAIL for f in findings)

    def test_no_check_is_dropped_from_the_run(self, setup, monkeypatch):
        """Deleting a check from the tuple otherwise passes silently."""
        expected = (
            "check_environment",
            "check_credentials",
            "check_database",
            "check_sync_health",
            "check_auth_prerequisites",
        )
        for name in expected:
            monkeypatch.setattr(
                doctor, name, (lambda n: lambda: [doctor.Finding(n, doctor.OK, "")])(name)
            )
        assert {f.name for f in doctor.run_checks()} == set(expected)


class TestUnreadableOrLockedDatabase:
    """A database that cannot be opened is not a corrupt one.

    Both raise from sqlite3, and the corruption remedy is to set the cache
    aside - the wrong advice for a healthy database owned by root.
    """

    @skip_as_root
    @skip_non_posix
    def test_unreadable_database_is_not_called_corrupt(self, setup):
        _, db_path = setup
        db.get_db(db_path).close()
        os.chmod(db_path, 0o000)
        try:
            findings = doctor.check_database()
            detail = " ".join(f.detail for f in _named(findings, "database"))
            fixes = " ".join(f.fix or "" for f in _named(findings, "database"))
            assert doctor.FAIL in _severities(findings, "database")
            assert "not readable" in detail
            assert "delete" not in fixes.replace("Do not delete it.", "")
        finally:
            os.chmod(db_path, 0o600)

    @skip_as_root
    @skip_non_posix
    def test_read_only_directory_is_reported_as_unwritable(self, setup):
        """SQLite writes a journal beside the database, so the directory counts."""
        _, db_path = setup
        db.get_db(db_path).close()
        os.chmod(db_path.parent, 0o500)
        try:
            findings = doctor.check_database()
            assert doctor.WARN in _severities(findings, "database")
            assert "sync will fail" in " ".join(f.detail for f in _named(findings, "database"))
        finally:
            os.chmod(db_path.parent, 0o700)

    @skip_non_posix
    def test_a_fifo_does_not_hang_the_run(self, setup):
        """sqlite3.connect on a named pipe blocks forever."""
        _, db_path = setup
        os.mkfifo(db_path)
        try:
            findings = doctor.check_database()
            assert doctor.FAIL in _severities(findings, "database")
            assert "not a regular file" in " ".join(f.detail for f in _named(findings, "database"))
        finally:
            db_path.unlink()

    @skip_non_posix
    def test_a_fifo_does_not_hang_a_whole_run(self, setup, monkeypatch):
        """Every check that opens the database must look first, the sync log's included."""
        _, db_path = setup
        os.mkfifo(db_path)
        monkeypatch.setattr(config, "pending_migration", lambda: None)
        findings = []
        try:
            runner = threading.Thread(
                target=lambda: findings.extend(doctor.run_checks()), daemon=True
            )
            runner.start()
            runner.join(timeout=30)
            assert not runner.is_alive(), "doctor hung on a pipe at the database path"
        finally:
            with contextlib.suppress(OSError):
                fd = os.open(db_path, os.O_WRONLY | os.O_NONBLOCK)
                os.close(fd)
            db_path.unlink()
        assert doctor.FAIL in _severities(findings, "database")


class TestFreshnessEdges:
    def _seed(self, db_path, when):
        conn = db.get_db(db_path)
        conn.execute("INSERT INTO activities (date) VALUES (?)", (when,))
        conn.commit()
        conn.close()

    def test_at_the_threshold_is_still_ok(self, setup):
        _, db_path = setup
        self._seed(db_path, (date.today() - timedelta(days=3)).isoformat())
        assert _severities(doctor.check_database(), "cache") == {doctor.OK}

    def test_one_day_past_the_threshold_warns(self, setup):
        _, db_path = setup
        self._seed(db_path, (date.today() - timedelta(days=4)).isoformat())
        assert _severities(doctor.check_database(), "cache") == {doctor.WARN}

    def test_a_malformed_date_does_not_read_as_fresh(self, setup):
        """Dates come from the API verbatim, and a junk value sorts high."""
        _, db_path = setup
        self._seed(db_path, "not-a-date")
        findings = doctor.check_database()
        assert _severities(findings, "cache") == {doctor.WARN}
        assert "not a calendar date" in " ".join(f.detail for f in _named(findings, "cache"))


class TestAuthPrerequisites:
    def test_headless_host_is_told_how_to_tunnel(self, monkeypatch):
        monkeypatch.setattr(doctor.sys, "platform", "linux")
        monkeypatch.delenv("DISPLAY", raising=False)
        monkeypatch.delenv("WAYLAND_DISPLAY", raising=False)
        findings = doctor.check_auth_prerequisites()
        assert _severities(findings, "auth browser") == {doctor.WARN}
        assert "ssh -L 8585:localhost:8585" in _named(findings, "auth browser")[0].fix

    def test_a_display_means_no_warning(self, monkeypatch):
        monkeypatch.setattr(doctor.sys, "platform", "linux")
        monkeypatch.setenv("DISPLAY", ":0")
        assert not _named(doctor.check_auth_prerequisites(), "auth browser")

    def test_macos_is_not_reported_as_headless(self, monkeypatch):
        """Neither variable is set on macOS, yet the browser opens fine."""
        monkeypatch.setattr(doctor.sys, "platform", "darwin")
        monkeypatch.delenv("DISPLAY", raising=False)
        monkeypatch.delenv("WAYLAND_DISPLAY", raising=False)
        assert not _named(doctor.check_auth_prerequisites(), "auth browser")

    def test_a_bound_callback_port_is_reported(self, monkeypatch):
        import socket

        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as held:
            held.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            try:
                held.bind(("localhost", config.WITHINGS_CALLBACK_PORT))
            except OSError:
                pytest.skip("callback port already in use by something else")
            held.listen(1)
            assert _severities(doctor.check_auth_prerequisites(), "auth callback") == {doctor.WARN}

    def test_a_free_callback_port_is_silent(self):
        import socket

        # Same guard as the sibling above: the real port may legitimately be
        # taken on whichever machine this runs on, and six runners is six
        # chances of it.
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
            try:
                probe.bind(("localhost", config.WITHINGS_CALLBACK_PORT))
            except OSError:
                pytest.skip("callback port already in use by something else")

        assert not _named(doctor.check_auth_prerequisites(), "auth callback")


class TestSyncLogAcrossTypes:
    def _log(self, db_path, rows):
        conn = db.get_db(db_path)
        for data_type, status in rows:
            db.log_sync(conn, data_type, status)
        conn.commit()
        conn.close()

    def test_a_stale_failure_is_reported_when_another_type_succeeded_later(self, setup):
        """One data type cannot mask another's failure.

        With a single type the per-type maximum and the global maximum are the
        same row, so only two types tell them apart.
        """
        _, db_path = setup
        self._log(db_path, [("body", "error"), ("activity", "ok")])
        findings = doctor.check_sync_health()
        assert _severities(findings, "sync log") != {doctor.OK}
        assert "body" in _named(findings, "sync log")[0].detail

    def _log_at(self, db_path, rows):
        conn = db.get_db(db_path)
        conn.executemany(
            "INSERT INTO sync_log (synced_at, data_type, status) VALUES (?, ?, ?)", rows
        )
        conn.commit()
        conn.close()

    def test_an_old_failure_sharing_another_types_newest_time_is_not_reported(self, setup):
        """Each type is judged on its own newest row, not on any type's."""
        _, db_path = setup
        self._log_at(
            db_path,
            [
                ("2026-03-01T00:00:00+00:00", "body", "error"),
                ("2026-03-01T00:00:00+00:00", "activity", "ok"),
                ("2026-03-02T00:00:00+00:00", "body", "ok"),
            ],
        )
        assert _severities(doctor.check_sync_health(), "sync log") == {doctor.OK}

    @pytest.mark.parametrize("statuses", [("ok", "error"), ("error", "ok")])
    def test_a_failure_tied_for_newest_is_reported(self, setup, statuses):
        _, db_path = setup
        self._log_at(db_path, [("2026-03-01T00:00:00+00:00", "body", s) for s in statuses])
        assert _severities(doctor.check_sync_health(), "sync log") == {doctor.WARN}

    def test_the_log_is_not_rescanned_for_every_row(self, setup, monkeypatch):
        """The log grows with every sync, so the check's cost must not grow with its square.

        SQLite's own work is capped rather than timed, so a slow machine cannot
        fail this. Past the cap the query is interrupted and nothing is reported.
        """
        _, db_path = setup
        row_count = 3000
        self._log_at(
            db_path,
            [
                (f"2026-03-01T00:00:00.{i:06d}+00:00", ("body", "activity")[i % 2], "ok")
                for i in range(row_count)
            ],
        )
        real_open = doctor._open_db_readonly

        @contextlib.contextmanager
        def open_with_capped_work(path):
            with real_open(path) as conn:
                # Interrupts at the first call, after this many SQLite instructions.
                conn.set_progress_handler(lambda: 1, row_count * 200)
                yield conn

        monkeypatch.setattr(doctor, "_open_db_readonly", open_with_capped_work)
        assert _severities(doctor.check_sync_health(), "sync log") == {doctor.OK}


class TestIntegrityCheck:
    """A database that opens but reports damage is its own case.

    Not tested with a real corrupted file on purpose: whether SQLite answers a
    damaged page by returning a row from PRAGMA integrity_check or by raising
    depends on the library build, so a manufactured corruption pins the
    platform rather than this code. Both routes end in FAIL - the other one is
    covered by test_a_file_that_is_not_a_database_still_says_so.
    """

    def test_a_non_ok_integrity_result_is_reported_as_such(self, setup, monkeypatch):
        _, db_path = setup
        db.get_db(db_path).close()
        real_open = doctor._open_db_readonly

        class _DamagedReport:
            """Passes queries through, but answers integrity_check with damage."""

            def __init__(self, conn):
                self._conn = conn

            def execute(self, sql, *args):
                if "integrity_check" in sql:
                    return _OneRow(("row 42 missing from index idx_workout_date",))
                return self._conn.execute(sql, *args)

        class _OneRow:
            def __init__(self, row):
                self._row = row

            def fetchone(self):
                return self._row

        @contextlib.contextmanager
        def damaged(path):
            with real_open(path) as conn:
                yield _DamagedReport(conn)

        monkeypatch.setattr(doctor, "_open_db_readonly", damaged)
        findings = doctor.check_database()

        assert doctor.FAIL in _severities(findings, "database")
        assert "integrity check" in " ".join(f.detail for f in _named(findings, "database"))


class TestConfigPathSource:
    def test_config_path_reads_its_own_variable(self, setup, monkeypatch):
        """A copy-paste of the DB variable here would go unnoticed."""
        monkeypatch.setattr(config, "CONFIG_DIR_IS_DEFAULT", False)
        monkeypatch.setattr(config, "DB_PATH_IS_DEFAULT", True)
        findings = doctor.check_environment()
        assert "from $WITHINGS_MCP_CONFIG_DIR" in _named(findings, "config path")[0].detail
        assert "(default for" in _named(findings, "database path")[0].detail

    @pytest.mark.parametrize(
        "fell_back, named, variable",
        [
            ("config", "~/.config/withings-mcp", "WITHINGS_MCP_CONFIG_DIR"),
            ("db", "~/.local/share/withings-mcp", "WITHINGS_MCP_DB_PATH"),
        ],
        ids=["config-folder", "data-folder"],
    )
    def test_a_fallback_names_only_the_folder_that_fell_back(
        self, setup, monkeypatch, fell_back, named, variable
    ):
        monkeypatch.setattr(config, "FELL_BACK", True)
        monkeypatch.setattr(config, "CONFIG_DIR_FELL_BACK", fell_back == "config")
        monkeypatch.setattr(config, "DB_PATH_FELL_BACK", fell_back == "db")
        monkeypatch.setattr(config, "pending_migration", lambda: None)
        (found,) = _named(doctor.check_environment(), "location")
        assert found.detail == (
            f"{named} could not be used, so the old location in this environment is used."
        )
        assert found.fix == (
            f"Let this user create or write it, or set {variable} to where the files should go."
        )


def _snapshot(root):
    return {
        path: (path.is_symlink(), path.read_bytes() if path.is_file() else None)
        for path in sorted(root.rglob("*"))
    }


@pytest.fixture
def pending(tmp_path, monkeypatch):
    """A previous install's files, and config pointed at where they would go."""
    home = tmp_path / "home"
    home.mkdir()
    module_file = fake_env(tmp_path / "env")
    old = module_file.resolve().parent.parent.parent
    _write_client(old / "config")
    _write_tokens(old / "config")
    db.get_db(old / "withings.db").close()
    layout = config.resolve_layout(module_file, home, {})
    plan = config.plan_migration(module_file, layout, os.getuid() if _POSIX else None)
    assert [len(part.moves) for part in plan.parts] == [1, 2]
    monkeypatch.setattr(config, "CONFIG_DIR", layout.config_dir)
    monkeypatch.setattr(config, "DB_PATH", layout.db_path)
    monkeypatch.setattr(config, "WITHINGS_CLIENT_PATH", layout.config_dir / "withings_client.json")
    monkeypatch.setattr(config, "WITHINGS_TOKENS_PATH", layout.config_dir / "withings_tokens.json")
    monkeypatch.setattr(config, "pending_migration", lambda: plan)
    return tmp_path, plan


class TestAPendingMove:
    """`doctor` reports a move the next start will make, and makes none itself."""

    def _checks(self):
        return doctor.check_environment() + doctor.check_credentials() + doctor.check_database()

    def test_it_is_reported_and_auth_is_not_advised(self, pending):
        findings = self._checks()
        reported = _named(findings, "previous install")[0].detail
        assert "will be moved here on the next start" in reported
        assert "withings-mcp auth" not in _advice(findings)
        assert doctor.exit_code(findings) == 0
        for name in ("app config", "credentials", "database"):
            assert [(f.severity, "moves it there" in f.detail) for f in _named(findings, name)] == [
                (doctor.OK, True)
            ]

    def test_without_it_the_same_missing_files_advise_auth(self, pending, monkeypatch):
        monkeypatch.setattr(config, "pending_migration", lambda: None)
        findings = self._checks()
        assert not _named(findings, "previous install")
        assert "Run `withings-mcp auth`" in _advice(findings)

    def test_nothing_is_moved_or_created(self, pending):
        tmp_path, _ = pending
        before = _snapshot(tmp_path)
        doctor.run_checks()
        assert _snapshot(tmp_path) == before

    @pytest.mark.parametrize(
        "part, reason, way_out",
        [
            ("sign-in", "a file there is a symlink", "run `withings-mcp auth`"),
            ("sign-in", "a file there belongs to another user", "run `withings-mcp auth`"),
            ("cache", "a file there is not a regular file", "move it out of that folder. Either"),
            ("cache", "its folder can be written by any user", "that nobody else can write"),
        ],
    )
    def test_a_refused_part_is_reported_with_its_reason(
        self, pending, monkeypatch, part, reason, way_out
    ):
        left = (Path("an-old-env") / "config" / "withings_tokens.json",)
        refused = config.Plan(
            (config.Part(part, "refused", (), Path("m"), reason, sources=left),), None
        )
        monkeypatch.setattr(config, "pending_migration", lambda: refused)
        (found,) = _named(doctor.check_environment(), "previous install")
        assert found.severity == doctor.WARN
        assert found.detail == (
            f"The {part} from a previous install is left at {left[0]}, because {reason}."
        )
        assert way_out in found.fix
        assert "clears this warning" in found.fix
        if part == "cache":
            # Deleting an old cache deletes the history it holds.
            assert "delete" not in found.fix

    def _cache_part(self, monkeypatch, tmp_path, status, reason=None):
        old = tmp_path / "an-old-env" / "withings.db"
        moves = (("db", old, config.DB_PATH),) if status in ("move", "merge") else ()
        part = config.Part("cache", status, moves, tmp_path / "data" / ".migrated", reason)
        part = part._replace(sources=(old,))
        monkeypatch.setattr(config, "pending_migration", lambda: config.Plan((part,), None))
        (found,) = _named(doctor.check_environment(), "previous install")
        return found, old

    @pytest.mark.parametrize("status", ["merge", "move"])
    def test_a_cache_still_to_arrive_fails_only_once_a_start_has_tried(
        self, pending, monkeypatch, tmp_path, status
    ):
        """A start that tries leaves its sign; one that succeeds leaves no plan.

        The lock file is no such sign: 0.12.0 left one at every start that planned,
        so doctor run before the first start of this release would read it as one.
        """
        found, old = self._cache_part(monkeypatch, tmp_path, status)
        assert found.severity == doctor.OK
        assert ("will be merged into this one" in found.detail) == (status == "merge")

        (tmp_path / "data").mkdir()
        (tmp_path / "data" / ".move.lock").write_text("")
        found, _ = self._cache_part(monkeypatch, tmp_path, status)
        assert found.severity == doctor.OK, "the lock file 0.12.0 leaves read as a failed start"

        sign = tmp_path / "data" / config.TRIED_NAME
        other = "move" if status == "merge" else "merge"
        for unrelated in (
            b"",
            config.attempt_record(status, tmp_path / "another-env" / "withings.db"),
            config.attempt_record(other, old),
            config.attempt_record(status, old) + b"-another",
        ):
            sign.write_bytes(unrelated)
            found, _ = self._cache_part(monkeypatch, tmp_path, status)
            assert found.severity == doctor.OK, f"a sign for another try read as tried: {unrelated}"

        sign.write_bytes(config.attempt_record(status, old))
        found, _ = self._cache_part(monkeypatch, tmp_path, status)
        assert found.severity == doctor.FAIL
        assert str(old) in found.detail and "a start has already tried" in found.detail
        if status == "merge":
            # The cache in use has synced, so `--days` would reach back no further.
            assert (
                f"quit every MCP client, and move {config.DB_PATH} out of its folder. Start "
                "them again, and the next start brings the old cache there whole." in found.fix
            )
            assert "--days" not in found.fix
        else:
            assert f"quit every MCP client, and move {old} out of its folder" in found.fix
            assert "sync --days N" in found.fix

    @pytest.mark.skipif(not _POSIX, reason="a symlink needs a privilege on Windows")
    def test_a_sign_that_is_a_link_is_not_followed(self, pending, monkeypatch, tmp_path):
        found, old = self._cache_part(monkeypatch, tmp_path, "merge")
        (tmp_path / "data").mkdir()
        elsewhere = tmp_path / "elsewhere"
        elsewhere.write_bytes(config.attempt_record("merge", old))
        (tmp_path / "data" / config.TRIED_NAME).symlink_to(elsewhere)
        found, _ = self._cache_part(monkeypatch, tmp_path, "merge")
        assert found.severity == doctor.OK

    def test_a_start_replaces_a_longer_sign_whole(self, tmp_path):
        """Overwritten in part, the record would match no try, and no failure would show."""
        from withings_mcp import migrate

        folder = tmp_path / "data"
        folder.mkdir()
        old = tmp_path / "env" / "withings.db"
        sign = folder / config.TRIED_NAME
        sign.write_bytes(config.attempt_record("merge", tmp_path / ("a-longer-name" * 8)))
        moves = (("db", old, folder / "withings.db"),)
        migrate._note_attempt(config.Part("cache", "merge", moves, folder / ".migrated"))
        assert sign.read_bytes() == config.attempt_record("merge", old)

    @skip_non_posix
    def test_a_pipe_at_the_sign_does_not_hang_doctor(self, pending, monkeypatch, tmp_path):
        (tmp_path / "data").mkdir()
        sign = tmp_path / "data" / config.TRIED_NAME
        os.mkfifo(sign)
        found = []
        runner = threading.Thread(
            target=lambda: found.extend(self._cache_part(monkeypatch, tmp_path, "merge")[:1]),
            daemon=True,
        )
        try:
            runner.start()
            runner.join(timeout=30)
        finally:
            with contextlib.suppress(OSError):
                os.close(os.open(sign, os.O_WRONLY | os.O_NONBLOCK))
        assert not runner.is_alive(), "doctor waited on a pipe at the sign"
        assert [f.severity for f in found] == [doctor.OK]

    def test_a_damaged_cache_in_use_with_an_old_cache_waiting_is_not_sent_to_days(
        self, tmp_path, monkeypatch
    ):
        """Moved aside, the old cache arrives whole, so `--days` would fetch nothing."""
        home = tmp_path / "home"
        home.mkdir()
        module_file = fake_env(tmp_path / "env")
        db.get_db(module_file.resolve().parent.parent.parent / "withings.db").close()
        layout = config.resolve_layout(module_file, home, {})
        layout.db_path.parent.mkdir(parents=True)
        layout.db_path.write_bytes(b"this is not a database")
        plan = config.plan_migration(module_file, layout, os.getuid() if _POSIX else None)
        assert [(p.status, p.reason) for p in plan.parts] == [("waiting", config.CANNOT_READ)]
        monkeypatch.setattr(config, "DB_PATH", layout.db_path)
        monkeypatch.setattr(config, "pending_migration", lambda: plan)
        (found,) = _named(doctor.run_checks(), "database")
        assert found.fix == (
            f"Quit every MCP client, and move {layout.db_path} out of its folder. Start them "
            "again, and the next start brings the old cache there whole."
        )

    def test_the_way_out_of_a_failed_merge_is_not_read_as_tried(self, tmp_path, monkeypatch):
        """Once the cache in use is moved aside, the same old cache is planned as a move."""
        home = tmp_path / "home"
        home.mkdir()
        module_file = fake_env(tmp_path / "env")
        old = module_file.resolve().parent.parent.parent / "withings.db"
        db.get_db(old).close()
        layout = config.resolve_layout(module_file, home, {})
        layout.db_path.parent.mkdir(parents=True)
        (layout.db_path.parent / config.TRIED_NAME).write_bytes(config.attempt_record("merge", old))
        plan = config.plan_migration(module_file, layout, os.getuid() if _POSIX else None)
        assert [p.status for p in plan.parts] == ["move"]
        monkeypatch.setattr(config, "DB_PATH", layout.db_path)
        monkeypatch.setattr(config, "pending_migration", lambda: plan)
        (found,) = _named(doctor.check_environment(), "previous install")
        assert found.severity == doctor.OK

    def test_only_a_cache_still_to_arrive_is_read_as_tried(self, pending, monkeypatch, tmp_path):
        """No start leaves the sign in a sign-in's folder, so none found there means anything."""
        old = tmp_path / "an-old-env" / "config" / "withings_tokens.json"
        folder = tmp_path / "config"
        folder.mkdir()
        (folder / config.TRIED_NAME).write_bytes(config.attempt_record("move", old))
        moves = (("token", old, folder / "withings_tokens.json"),)
        part = config.Part("sign-in", "move", moves, folder / ".migrated", sources=(old,))
        monkeypatch.setattr(config, "pending_migration", lambda: config.Plan((part,), None))
        (found,) = _named(doctor.check_environment(), "previous install")
        assert found.severity == doctor.OK

    def test_an_old_cache_beside_a_sign_in_of_its_own_names_it_and_both_ways_out(
        self, pending, monkeypatch, tmp_path
    ):
        found, old = self._cache_part(monkeypatch, tmp_path, "refused", config.ANOTHER_SIGN_IN)
        token = old.parent / "config" / "withings_tokens.json"
        assert found.severity == doctor.WARN
        assert str(old) in found.detail and str(token) in found.detail
        assert "another Withings account" in found.detail
        assert (
            f"If that sign-in is for the same Withings account as this one, delete {token}"
            in found.fix
        )
        assert "move the old cache out of that folder" in found.fix

    def test_an_old_cache_sqlite_cannot_read_is_named_with_the_way_out(
        self, pending, monkeypatch, tmp_path
    ):
        found, old = self._cache_part(monkeypatch, tmp_path, "unreadable", config.UNREADABLE)
        assert found.severity == doctor.WARN
        assert str(old) in found.detail and "SQLite cannot read it" in found.detail
        assert found.fix.startswith("Move it out of that folder")

    @pytest.mark.parametrize("lacking", ["a-table", "a-column"])
    def test_a_cache_in_use_lacking_what_the_old_one_has_is_named_with_the_way_out(
        self, tmp_path, monkeypatch, lacking
    ):
        """One way out for both, since moving the cache in use aside brings the old one whole.

        Planned for real, so the schema check on the same cache is read beside it.
        """
        home = tmp_path / "home"
        home.mkdir()
        module_file = fake_env(tmp_path / "env")
        old = module_file.resolve().parent.parent.parent / "withings.db"
        conn = db.get_db(old)
        conn.execute("INSERT INTO workouts (date, startdate, enddate) VALUES ('d', 's', 'e')")
        conn.commit()
        conn.close()
        layout = config.resolve_layout(module_file, home, {})
        layout.db_path.parent.mkdir(parents=True)
        conn = sqlite3.connect(layout.db_path)
        if lacking == "a-column":
            schema = db.SCHEMA.replace("    steps INTEGER,\n", "")
            assert schema != db.SCHEMA, "the steps column is no longer where this test removes it"
            conn.executescript(schema)
        else:
            conn.executescript(db.SCHEMA)
            conn.execute("DROP TABLE workouts")
        conn.execute("INSERT INTO activities (date) VALUES ('2026-11-01')")
        conn.commit()
        conn.close()
        plan = config.plan_migration(module_file, layout, os.getuid() if _POSIX else None)
        assert [(p.status, p.reason) for p in plan.parts] == [("waiting", config.CANNOT_MERGE)]
        monkeypatch.setattr(config, "DB_PATH", layout.db_path)
        monkeypatch.setattr(config, "pending_migration", lambda: plan)

        findings = doctor.run_checks()

        (found,) = _named(findings, "previous install")
        assert (found.severity, found.detail, found.fix) == (
            doctor.WARN,
            f"A previous install's cache at {old} is not merged into {layout.db_path}. "
            "The cache in use lacks a table or a column the old cache has. "
            "A merge would leave out what the old cache holds there. Neither cache is changed.",
            f"Quit every MCP client, and move {layout.db_path} out of its folder. Start them "
            "again, and the next start brings the old cache there whole. Whatever the cache "
            "you moved holds stays in that file. That clears this warning.",
        )
        for sentence in f"{found.detail} {found.fix}".split(". "):
            assert len(sentence.split()) <= 20, sentence
        # The schema check on the same cache sends the user to that finding.
        (schema,) = _named(findings, "schema")
        assert schema.fix.startswith("The previous install finding above")

    def test_an_old_cache_in_wal_mode_is_named_with_the_way_out(
        self, pending, monkeypatch, tmp_path
    ):
        found, old = self._cache_part(monkeypatch, tmp_path, "refused", config.IN_WAL_MODE)
        assert found.severity == doctor.WARN
        assert str(old) in found.detail and "WAL mode" in found.detail
        assert "`PRAGMA journal_mode=DELETE;`" in found.fix
        assert "ends in `-wal`" in found.fix

    @pytest.mark.parametrize(
        "status, reason",
        [
            ("merge", None),
            ("unreadable", config.UNREADABLE),
            ("waiting", config.CANNOT_READ),
            ("waiting", config.CANNOT_MERGE),
            ("refused", config.ANOTHER_SIGN_IN),
            ("refused", config.IN_WAL_MODE),
            ("refused", "a file there is a symlink"),
        ],
    )
    def test_nothing_tells_the_user_to_delete_the_cache_in_use(
        self, pending, monkeypatch, tmp_path, status, reason
    ):
        old = tmp_path / "an-old-env" / "withings.db"
        (tmp_path / "data").mkdir()
        (tmp_path / "data" / config.TRIED_NAME).write_bytes(config.attempt_record(status, old))
        found, _ = self._cache_part(monkeypatch, tmp_path, status, reason)
        if status == "merge":
            assert found.severity == doctor.FAIL, "the sign was not read, so this is not the FAIL"
        fix = found.fix or ""
        assert str(config.DB_PATH) not in (fix.split("delete", 1)[1] if "delete" in fix else "")
        assert "either one" not in _advice([found]).lower()

    def test_no_advice_in_doctor_tells_the_user_to_delete_a_cache(self):
        """Every string doctor can print, read from its source, so no finding is missed.

        Deleting a cache deletes the history only it holds. What is left names a
        sign-in file, or the WAL journal mode, or says not to delete.
        """
        import ast

        tree = ast.parse(Path(doctor.__file__).read_text())
        docstrings = {
            id(node.body[0].value)
            for node in ast.walk(tree)
            if isinstance(node, (ast.Module, ast.FunctionDef, ast.ClassDef))
            and node.body
            and isinstance(node.body[0], ast.Expr)
            and isinstance(node.body[0].value, ast.Constant)
        }
        said = [
            node.value
            for node in ast.walk(tree)
            if isinstance(node, ast.Constant)
            and isinstance(node.value, str)
            and id(node) not in docstrings
            and "delet" in node.value.lower()
        ]
        allowed = (
            "If that sign-in is for the same Withings account as this one, delete ",
            "Otherwise delete them and run `withings-mcp auth`.",
            "`PRAGMA journal_mode=DELETE;`.",
            "Fix ownership/permissions. Do not delete it.",
        )
        assert len(said) == len(allowed), said
        for text in said:
            for phrase in allowed:
                text = text.replace(phrase, "")
            assert "delet" not in text.lower(), text

    @pytest.mark.parametrize("damage", ["not-a-database", "fails-its-integrity-check"])
    def test_a_damaged_cache_in_use_is_set_aside_not_deleted(self, setup, monkeypatch, damage):
        _, db_path = setup
        monkeypatch.setattr(config, "pending_migration", lambda: None)
        if damage == "not-a-database":
            db_path.write_bytes(b"this is not a database")
        else:
            db.get_db(db_path).close()
            real_open = doctor._open_db_readonly

            class Damaged:
                def __init__(self, conn):
                    self._conn = conn

                def execute(self, sql, *args):
                    if "integrity_check" in sql:
                        return self._conn.execute("SELECT 'row 1 missing from index'")
                    return self._conn.execute(sql, *args)

            @contextlib.contextmanager
            def damaged(path):
                with real_open(path) as conn:
                    yield Damaged(conn)

            monkeypatch.setattr(doctor, "_open_db_readonly", damaged)
        (found,) = _named(doctor.check_database(), "database")
        assert found.severity == doctor.FAIL
        # The sync comes before the clients start: their first read syncs 30 days,
        # and `--days` reaches back only on a type's first sync.
        assert found.fix == _SET_ASIDE.format(db_path)

    @pytest.mark.parametrize(
        "there", [pytest.param("a-pipe", marks=skip_non_posix), "a-file-sqlite-cannot-read"]
    )
    def test_a_cache_path_that_cannot_be_read_is_not_said_to_hold_data(
        self, tmp_path, monkeypatch, there
    ):
        home = tmp_path / "home"
        home.mkdir()
        module_file = fake_env(tmp_path / "env")
        old = module_file.resolve().parent.parent.parent / "withings.db"
        db.get_db(old).close()
        layout = config.resolve_layout(module_file, home, {})
        layout.db_path.parent.mkdir(parents=True)
        if there == "a-pipe":
            os.mkfifo(layout.db_path)
        else:
            layout.db_path.write_bytes(b"this is not a database")
        monkeypatch.setattr(config, "DB_PATH", layout.db_path)
        monkeypatch.setattr(
            config, "pending_migration", lambda: config.plan_migration(module_file, layout, None)
        )
        found = []
        runner = threading.Thread(
            target=lambda: found.extend(_named(doctor.check_environment(), "previous install")),
            daemon=True,
        )
        try:
            runner.start()
            runner.join(timeout=30)
        finally:
            if there == "a-pipe":
                with contextlib.suppress(OSError):
                    os.close(os.open(layout.db_path, os.O_WRONLY | os.O_NONBLOCK))

        assert not runner.is_alive(), "doctor hung on a pipe at the cache path"
        (finding,) = found
        assert finding.severity == doctor.WARN
        assert str(old) in finding.detail and str(layout.db_path) in finding.detail
        assert "could not be read as a cache" in finding.detail
        for cause in (
            "it is not a regular file",
            "this user cannot look at it",
            "SQLite cannot read it",
            "a sync held it locked",
        ):
            assert cause in finding.detail
        assert "holds data" not in finding.detail
        assert "If a sync was running" in finding.fix
        assert "clears this warning" in finding.fix

    def test_an_empty_cache_about_to_be_filled_is_not_sent_to_sync(self, tmp_path, monkeypatch):
        home = tmp_path / "home"
        home.mkdir()
        module_file = fake_env(tmp_path / "env")
        old = module_file.resolve().parent.parent.parent
        conn = sqlite3.connect(old / "withings.db")
        conn.execute("CREATE TABLE t (v TEXT)")
        conn.execute("INSERT INTO t VALUES ('a fictional row')")
        conn.commit()
        conn.close()
        layout = config.resolve_layout(module_file, home, {})
        conn = db.get_db(layout.db_path)
        db.log_sync(conn, "body", "auth_error", notes="a sync turned away by the move lock")
        conn.close()
        plan = config.plan_migration(module_file, layout, os.getuid() if _POSIX else None)
        assert plan.parts[0].replaces
        monkeypatch.setattr(config, "DB_PATH", layout.db_path)
        monkeypatch.setattr(config, "pending_migration", lambda: plan)

        findings = doctor.run_checks()

        cache = _named(findings, "cache")
        assert [f.severity for f in cache] == [doctor.OK]
        assert "brings the previous install's cache" in cache[0].detail
        assert "withings-mcp sync" not in _advice(cache)
        # A cache that cannot be copied stays empty at every start, so its log
        # is the only sign that sign-in is failing.
        (log,) = _named(findings, "sync log")
        assert log.severity == doctor.FAIL
        assert "If the next start brings the previous install's cache across" in log.detail

        monkeypatch.setattr(config, "pending_migration", lambda: None)
        (log,) = _named(doctor.run_checks(), "sync log")
        assert "previous install" not in log.detail

    def test_the_move_is_planned_once_per_run(self, pending, monkeypatch):
        _, plan = pending
        calls = []
        monkeypatch.setattr(config, "pending_migration", lambda: calls.append(1) or plan)
        findings = doctor.run_checks()
        assert len(calls) == 1
        assert _named(findings, "previous install")

    def test_a_planner_that_raises_costs_only_the_report_of_the_move(self, pending, monkeypatch):
        def broken():
            raise OSError("unreadable")

        monkeypatch.setattr(config, "pending_migration", broken)
        findings = doctor.run_checks()
        assert not [f for f in findings if f.name.startswith("check_")]
        assert _named(findings, "app config")

    def test_a_planner_that_raises_fails_naming_only_the_error_type(self, pending, monkeypatch):
        """Every start then moves nothing, and its log line names no path either."""

        def broken():
            raise PermissionError(13, "denied", "/a/fictional/path")

        monkeypatch.setattr(config, "pending_migration", broken)
        findings = doctor.run_checks()
        (found,) = _named(findings, "previous install")
        assert (found.severity, found.detail, found.fix) == (
            doctor.FAIL,
            "Could not look for files a previous install left (PermissionError), so nothing "
            "it left is moved.",
            "Check that this user can read the folder the package is installed in and the "
            "folders above it. If that is not the cause, please report this as a bug.",
        )
        assert "/a/fictional/path" not in doctor.format_report(findings)
        assert doctor.exit_code(findings) == 1


_DOCTOR = """
import sys
from withings_mcp import cli
sys.argv = ["withings-mcp", "doctor"]
cli.main()
"""


class TestTheCommandOnAnInstalledCopy:
    """The real `doctor`, imported from a copy in a fake installed tree."""

    def _run(self, tmp_path, plant):
        site = install_copy(purelib(tmp_path / "env", "venv"))
        home = tmp_path / "home"
        home.mkdir()
        if plant:
            old = site.parent
            _write_client(old / "config")
            _write_tokens(old / "config")
        before = _snapshot(tmp_path)
        result = run_child(site, home, _DOCTOR)
        assert _snapshot(tmp_path) == before, "doctor changed files"
        return result.stdout

    def test_a_pending_move_is_reported_without_auth_advice(self, tmp_path):
        out = self._run(tmp_path, plant=True)
        assert "(default for an installed package)" in out
        assert "will be moved here on the next start" in out
        assert "Run `withings-mcp auth`" not in out
        assert "Re-run `withings-mcp auth`" not in out

    def test_with_nothing_to_move_auth_is_advised(self, tmp_path):
        out = self._run(tmp_path, plant=False)
        assert "will be moved" not in out
        assert "Run `withings-mcp auth`" in out

    @skip_as_root
    @skip_non_posix
    def test_a_home_directory_that_cannot_take_the_files_is_reported(self, tmp_path):
        site = install_copy(purelib(tmp_path / "env", "venv"))
        home = tmp_path / "home"
        home.mkdir()
        os.chmod(home, 0o500)
        try:
            out = run_child(site, home, _DOCTOR).stdout
        finally:
            os.chmod(home, 0o700)
        assert "so the old location in this environment is used" in out
        assert "(the old location in this environment, as the home folder could not take it)" in out
        assert "(default for an installed package)" not in out


class TestOpenFailureIsNotCalledCorruption:
    """A database SQLite cannot open is not a database it found broken.

    Reached when a sync holds the write lock, or the file is unreadable in a
    way the earlier permission check cannot see. Neither belongs in the
    corruption branch, whose remedy is to set the cache aside.
    """

    def test_a_database_that_will_not_open_keeps_its_contents_unaccused(self, setup, monkeypatch):
        _, db_path = setup
        db.get_db(db_path).close()

        def refuse(path):
            raise sqlite3.OperationalError("database is locked")

        monkeypatch.setattr(doctor, "_open_db_readonly", refuse)
        findings = doctor.check_database()

        assert doctor.FAIL in _severities(findings, "database")
        detail = " ".join(f.detail for f in _named(findings, "database"))
        fixes = " ".join(f.fix or "" for f in _named(findings, "database"))
        assert "locked" in detail
        assert "not implicated" in detail
        assert "delete" not in fixes
        assert "backup" not in fixes

    def test_a_file_that_is_not_a_database_still_says_so(self, setup):
        _, db_path = setup
        db_path.write_bytes(b"this is not a database")
        findings = doctor.check_database()
        assert doctor.FAIL in _severities(findings, "database")
        assert "not a readable SQLite database" in " ".join(
            f.detail for f in _named(findings, "database")
        )


@skip_as_root
@skip_non_posix
@pytest.mark.parametrize(
    "dir_mode,file_mode",
    [
        (0o700, 0o600),
        (0o700, 0o400),
        (0o700, 0o000),
        (0o500, 0o600),
        (0o555, 0o600),
        (0o600, 0o600),
    ],
    ids=[
        "both-writable",
        "read-only-file",
        "unreadable-file",
        "read-only-dir",
        "r-x-dir",
        # Writable but not searchable: the only mode that isolates X_OK, since
        # 0o500 and 0o555 are the same from the owner's seat.
        "no-exec-dir",
    ],
)
def test_the_diagnostic_agrees_with_what_saving_actually_does(tmp_path, dir_mode, file_mode):
    """Run the real save, then ask doctor, and require them to agree.

    A diagnostic written from a reading of the save path drifts the moment
    the save path changes, and reads as correct throughout. Comparing the two
    by execution is the only form that cannot.
    """
    config_dir = tmp_path / "config"
    config_dir.mkdir()
    token_path = config_dir / "withings_tokens.json"
    token_path.write_text("{}")
    os.chmod(token_path, file_mode)
    os.chmod(config_dir, dir_mode)

    try:
        try:
            auth._save_json(token_path, {"refresh_token": "fictional"})
            save_failed = False
        except OSError:
            save_failed = True

        findings = doctor._check_token_file_writability(token_path)
        reported = bool(findings)
    finally:
        os.chmod(config_dir, 0o700)

    assert reported == save_failed, (
        f"dir={oct(dir_mode)} file={oct(file_mode)}: "
        f"save {'failed' if save_failed else 'succeeded'} but doctor "
        f"{'reported a problem' if reported else 'reported none'}"
    )

    # The check fires when either bit is missing, so naming only one sends
    # the user to fix a permission the directory already has. The boolean
    # alone would let that wording stand through the no-exec-dir case.
    if findings:
        detail = findings[0].detail
        assert "write and execute" in detail, detail
        # Both bits AND what they are on: blaming the file instead reads
        # plausibly and is wrong.
        assert "on the directory" in detail, detail
        assert "is not writable by this user" not in detail, detail
