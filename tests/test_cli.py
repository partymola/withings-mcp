"""Tests for the withings-mcp command-line entry point."""

import argparse
import logging
from importlib.metadata import version
from unittest.mock import Mock, patch

import pytest

from withings_mcp import cli as main


def test_version_flag_prints_package_version(capsys):
    with patch("sys.argv", ["withings-mcp", "--version"]):
        with pytest.raises(SystemExit) as exc_info:
            main.main()

    assert exc_info.value.code == 0
    assert capsys.readouterr().out.strip() == f"withings-mcp {version('withings-mcp')}"


def test_version_flag_takes_precedence_over_subcommand(capsys):
    with patch("sys.argv", ["withings-mcp", "auth", "--version"]):
        with pytest.raises(SystemExit) as exc_info:
            main.main()

    assert exc_info.value.code == 0
    assert capsys.readouterr().out.strip() == f"withings-mcp {version('withings-mcp')}"


def test_version_flag_does_not_mask_invalid_subcommand_args(capsys):
    with patch("sys.argv", ["withings-mcp", "bogus", "--version"]):
        with pytest.raises(SystemExit) as exc_info:
            main.main()

    captured = capsys.readouterr()
    assert exc_info.value.code != 0
    assert f"withings-mcp {version('withings-mcp')}" not in captured.out


def test_no_args_starts_stdio_server():
    run_mock = Mock()

    with patch("sys.argv", ["withings-mcp"]), patch.object(main.mcp, "run", run_mock):
        main.main()

    run_mock.assert_called_once_with(transport="stdio")


def test_auth_subcommand_runs_setup_auth():
    with (
        patch("sys.argv", ["withings-mcp", "auth"]),
        patch("withings_mcp.auth.setup_auth") as setup_auth,
    ):
        main.main()

    setup_auth.assert_called_once_with()


def test_sync_subcommand_defaults_to_all_types_and_no_days():
    run_sync = Mock(return_value={})
    with (
        patch("sys.argv", ["withings-mcp", "sync"]),
        patch.object(main.sync_tools, "run_sync", run_sync),
    ):
        main.main()

    run_sync.assert_called_once_with(["body", "sleep", "activity", "workouts"], None)


def test_sync_subcommand_all_expands_to_four_types():
    run_sync = Mock(return_value={})
    with (
        patch("sys.argv", ["withings-mcp", "sync", "--types", "all"]),
        patch.object(main.sync_tools, "run_sync", run_sync),
    ):
        main.main()

    run_sync.assert_called_once_with(["body", "sleep", "activity", "workouts"], None)


def test_sync_subcommand_accepts_type_subset():
    run_sync = Mock(return_value={})
    with (
        patch("sys.argv", ["withings-mcp", "sync", "--types", "body,sleep"]),
        patch.object(main.sync_tools, "run_sync", run_sync),
    ):
        main.main()

    run_sync.assert_called_once_with(["body", "sleep"], None)


def test_sync_subcommand_days_flag_controls_history():
    run_sync = Mock(return_value={})
    with (
        patch("sys.argv", ["withings-mcp", "sync", "--days", "7"]),
        patch.object(main.sync_tools, "run_sync", run_sync),
    ):
        main.main()

    run_sync.assert_called_once_with(["body", "sleep", "activity", "workouts"], 7)


def test_sync_subcommand_refuses_days_below_one_as_a_usage_error(capsys):
    with (
        patch("sys.argv", ["withings-mcp", "sync", "--days", "0"]),
        patch.object(main.sync_tools.db, "get_db", side_effect=AssertionError("opened the cache")),
        pytest.raises(SystemExit) as exc_info,
    ):
        main.main()

    assert exc_info.value.code == 2
    assert "days=0 " in capsys.readouterr().err


def test_sync_subcommand_does_not_start_server():
    run_mock = Mock()
    with (
        patch("sys.argv", ["withings-mcp", "sync"]),
        patch.object(main.sync_tools, "run_sync", Mock(return_value={})),
        patch.object(main.mcp, "run", run_mock),
    ):
        main.main()

    run_mock.assert_not_called()


def test_sync_subcommand_prints_per_type_summary(capsys):
    results = {"body": {"status": "ok", "records": 3, "range": "2026-03-01 to 2026-03-10"}}
    with (
        patch("sys.argv", ["withings-mcp", "sync", "--types", "body"]),
        patch.object(main.sync_tools, "run_sync", Mock(return_value=results)),
    ):
        main.main()

    assert "body: 3 records (2026-03-01 to 2026-03-10)" in capsys.readouterr().out


def test_sync_subcommand_exits_nonzero_when_a_type_fails():
    results = {"body": {"status": "error", "message": "boom"}}
    with (
        patch("sys.argv", ["withings-mcp", "sync", "--types", "body"]),
        patch.object(main.sync_tools, "run_sync", Mock(return_value=results)),
    ):
        with pytest.raises(SystemExit) as exc_info:
            main.main()

    assert exc_info.value.code == 1


def test_doctor_subcommand_exits_with_the_check_status():
    with (
        patch("sys.argv", ["withings-mcp", "doctor"]),
        patch("withings_mcp.doctor.run_doctor", Mock(return_value=1)) as run_doctor,
    ):
        with pytest.raises(SystemExit) as exc_info:
            main.main()

    assert exc_info.value.code == 1
    run_doctor.assert_called_once_with()


def test_doctor_subcommand_exits_zero_on_a_healthy_setup():
    with (
        patch("sys.argv", ["withings-mcp", "doctor"]),
        patch("withings_mcp.doctor.run_doctor", Mock(return_value=0)),
    ):
        with pytest.raises(SystemExit) as exc_info:
            main.main()

    assert exc_info.value.code == 0


def test_doctor_subcommand_does_not_start_server():
    run_mock = Mock()
    with (
        patch("sys.argv", ["withings-mcp", "doctor"]),
        patch("withings_mcp.doctor.run_doctor", Mock(return_value=0)),
        patch.object(main.mcp, "run", run_mock),
    ):
        with pytest.raises(SystemExit):
            main.main()

    run_mock.assert_not_called()


def _calls_in_order(argv, parsed=None):
    """Run main and return the names of the recorded calls, in order."""
    order = Mock()
    order.run_sync.return_value = {}
    order.run_doctor.return_value = 0
    patches = [
        patch("sys.argv", ["withings-mcp", *argv]),
        patch.object(main.migrate, "run", order.move),
        patch.object(main.mcp, "run", order.serve),
        patch("withings_mcp.auth.setup_auth", order.setup_auth),
        patch.object(main.sync_tools, "run_sync", order.run_sync),
        patch("withings_mcp.doctor.run_doctor", order.run_doctor),
    ]
    if parsed is not None:
        patches.append(patch.object(argparse.ArgumentParser, "parse_args", return_value=parsed))
    for p in patches:
        p.start()
    try:
        main.main()
    except SystemExit:
        pass
    finally:
        for p in reversed(patches):
            p.stop()
    return [call[0] for call in order.mock_calls]


@pytest.mark.parametrize(
    "argv, parsed, then",
    [
        ([], None, "serve"),
        (["auth"], None, "setup_auth"),
        (["sync"], None, "run_sync"),
        (["unreached"], argparse.Namespace(cmd=None), "serve"),
    ],
    ids=["server", "auth", "sync", "server-after-parsing"],
)
def test_the_move_runs_before_the_server_auth_and_sync(argv, parsed, then):
    assert _calls_in_order(argv, parsed)[:2] == ["move", then]


@pytest.mark.parametrize("argv", [["doctor"], ["--version"], ["auth", "--version"]])
def test_doctor_and_version_never_move_anything(argv):
    assert "move" not in _calls_in_order(argv)


@pytest.mark.parametrize(
    "argv, then",
    [([], "serve"), (["auth"], "setup_auth"), (["sync"], "run_sync")],
    ids=["server", "auth", "sync"],
)
def test_a_move_that_raises_does_not_stop_the_start(argv, then, caplog):
    order = Mock()
    order.run_sync.return_value = {}
    with (
        patch("sys.argv", ["withings-mcp", *argv]),
        patch.object(main.migrate.config, "pending_migration", side_effect=RuntimeError("x")),
        patch.object(main.mcp, "run", order.serve),
        patch("withings_mcp.auth.setup_auth", order.setup_auth),
        patch.object(main.sync_tools, "run_sync", order.run_sync),
        caplog.at_level(logging.INFO, logger="withings_mcp.migrate"),
    ):
        main.main()
    assert [call[0] for call in order.mock_calls] == [then]
    assert [r.getMessage() for r in caplog.records] == [
        "could not look for files from the previous install's location (RuntimeError)"
    ]
