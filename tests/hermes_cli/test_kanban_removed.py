"""Regression tests for the retired kanban API surface."""

import argparse
import logging

import pytest

from hermes_cli.kanban import kanban_command, run_slash
from hermes_cli.kanban_parser import KANBAN_REMOVED_MESSAGE, build_parser


def _parse(argv):
    parser = argparse.ArgumentParser(prog="hermes")
    sub = parser.add_subparsers(dest="command")
    kanban_parser = build_parser(sub)
    kanban_parser.set_defaults(func=kanban_command)
    return parser.parse_args(argv)


def _assert_refusal(msg: str) -> None:
    assert "removed" in msg
    assert "yaanban" in msg
    assert "board of record" in msg
    assert "/opt/hermes_prod/state/yaanban.db" in msg
    assert "yaanban_*" in msg


@pytest.mark.parametrize(
    "argv",
    [
        ["kanban"],
        ["kanban", "--help"],
        ["kanban", "list", "--json"],
        ["kanban", "--board", "atm10-server", "boards", "list"],
    ],
)
def test_parser_keeps_command_registered_and_captures_any_invocation(argv):
    args = _parse(argv)
    assert args.command == "kanban"
    assert args.func is kanban_command
    assert args.kanban_args == argv[1:]


@pytest.mark.parametrize(
    "argv",
    [["kanban"], ["kanban", "--help"], ["kanban", "list"]],
)
def test_kanban_command_refuses_nonzero(argv, capsys):
    rc = kanban_command(_parse(argv))
    captured = capsys.readouterr()
    assert rc != 0
    _assert_refusal(captured.err + captured.out)


def test_removed_message_names_yaanban():
    _assert_refusal(KANBAN_REMOVED_MESSAGE)


@pytest.mark.parametrize("rest", ["", "help", "list", "--help"])
def test_slash_kanban_refuses(rest):
    _assert_refusal(run_slash(rest))


def test_dispatch_in_gateway_default_off():
    from hermes_cli.config_defaults import DEFAULT_CONFIG

    assert DEFAULT_CONFIG["kanban"]["dispatch_in_gateway"] is False


def test_gateway_dispatcher_boot_always_refuses(monkeypatch, caplog):
    import gateway.kanban_watchers as watchers

    # Even if a config says true, boot must refuse without touching kanban_db.
    monkeypatch.setattr(watchers, "_acquire_singleton_lock",
                        lambda *a, **k: pytest.fail("dispatcher lock must not be acquired"))
    with caplog.at_level(logging.WARNING, logger=watchers.logger.name):
        dummy = watchers.GatewayKanbanWatchersMixin()
        assert dummy._kanban_dispatcher_boot() is None
    assert any("kanban is removed" in rec.getMessage() for rec in caplog.records)
