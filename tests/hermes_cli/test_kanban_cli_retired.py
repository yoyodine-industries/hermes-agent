"""`hermes kanban` is RETIRED: the CLI refuses every verb and opens nothing.

The property under test is not "the command prints a message". It is that the retirement is a
REFUSAL rather than a wrapper: no store is opened, no card is created, and the retired package
(55 modules, ~46.5k lines) is not even imported - because a command that loads the writer is a
command that can still write, which is exactly how the last retirement survived.
"""

from __future__ import annotations

import subprocess
import sys

import pytest

from hermes_cli.main import (KANBAN_CLI_RETIRED_MESSAGE, _build_cli_parser, _parse_cli_args,
                             cmd_kanban)


ARGVS = [
    ["kanban"],
    ["kanban", "create", "a card", "--board", "platform"],
    ["kanban", "--board", "platform", "list", "--json"],
    ["kanban", "init"],
    ["kanban", "boards", "show"],
    ["kanban", "--help"],
]


@pytest.mark.parametrize("argv", ARGVS)
def test_every_kanban_invocation_is_refused_with_exit_2(argv, capsys):
    """Every spelling - including option-first and --help - gets the same named refusal."""
    parser, subparsers = _build_cli_parser()
    with pytest.raises(SystemExit) as exc:
        _parse_cli_args(parser, subparsers, argv)
    assert exc.value.code == 2, f"expected the retirement exit code for {argv}"
    err = capsys.readouterr().err
    assert KANBAN_CLI_RETIRED_MESSAGE in err
    assert "yaanban" in err


def test_the_refusal_does_not_import_the_retired_package(capsys):
    """A refusal that imports the writer can still write. Prove the import never happens."""
    parser, subparsers = _build_cli_parser()
    already = "hermes_cli.kanban" in sys.modules
    with pytest.raises(SystemExit):
        _parse_cli_args(parser, subparsers, ["kanban", "create", "a card"])
    capsys.readouterr()
    if not already:
        assert "hermes_cli.kanban" not in sys.modules, (
            "dispatching `hermes kanban` imported hermes_cli.kanban; a retirement must not load "
            "the retired package at all")


def test_the_handler_itself_refuses_and_opens_nothing(tmp_path, monkeypatch, capsys):
    home = tmp_path / ".hermes"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    assert cmd_kanban(object()) == 2
    assert KANBAN_CLI_RETIRED_MESSAGE in capsys.readouterr().err
    assert not (home / "kanban").exists()
    assert [p for p in home.rglob("*.db")] == [], "the retired CLI created a store"


def test_no_kanban_store_is_created_by_the_refusal(tmp_path, monkeypatch, capsys):
    home = tmp_path / ".hermes"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    parser, subparsers = _build_cli_parser()
    with pytest.raises(SystemExit):
        _parse_cli_args(parser, subparsers, ["kanban", "create", "a card", "--board", "platform"])
    capsys.readouterr()
    assert not (home / "kanban").exists()
    assert [p for p in home.rglob("*.db")] == []


def test_the_real_entry_point_refuses_in_a_fresh_process(tmp_path):
    """End-to-end in a clean interpreter: the exit code a shell sees, and no import."""
    home = tmp_path / ".hermes"
    home.mkdir()
    code = (
        "import sys\n"
        "from hermes_cli.main import _build_cli_parser, _parse_cli_args\n"
        "p, s = _build_cli_parser()\n"
        "try:\n"
        "    _parse_cli_args(p, s, ['kanban', 'create', 'x', '--board', 'platform'])\n"
        "except SystemExit as exc:\n"
        "    assert 'hermes_cli.kanban' not in sys.modules, 'retired package imported'\n"
        "    raise SystemExit(exc.code)\n"
        "raise SystemExit(0)\n"
    )
    proc = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True,
                          timeout=300,
                          env={"HERMES_HOME": str(home), "HOME": str(tmp_path),
                               "PATH": "/usr/bin:/bin"})
    assert proc.returncode == 2, proc.stderr[-2000:]
    assert KANBAN_CLI_RETIRED_MESSAGE in proc.stderr
