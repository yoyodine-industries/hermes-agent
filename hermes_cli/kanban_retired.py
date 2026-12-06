"""The RETIRED ``hermes kanban`` surface - one refusal, shared by every entry path.

Operator order 2026-12-05: the board of record is yaanban, and no profile may create a kanban
card. This module is what remains of the CLI: it registers the subcommand so a caller gets a
NAMED refusal instead of argparse's "invalid choice" (which reads as a typo, not a retirement),
and it refuses before importing anything from the retired package.

WHY A REFUSAL AND NOT A REMOVAL: ``hermes_cli.kanban`` is 55 modules / ~46.5k lines that are
still imported by the tools layer and by prod scripts; deleting the package in one commit would
redden those imports without closing the door. The door is the dispatch: as long as the CLI and
the console resolve ``kanban`` to THIS module, no verb reaches a store. The deletions that
follow (tools surface, prod callers, the modules themselves) each land behind their own card.

Every entry path must point here - ``hermes_cli.main`` (the CLI) and
``hermes_cli.console_engine`` (the console). A path that still mounts ``hermes_cli.kanban`` is a
back door, and the test for that is ``tests/hermes_cli/test_kanban_cli_retired.py``.
"""

from __future__ import annotations

import sys

#: FIXED and non-empty on purpose: it is what callers grep and what the retirement proof asserts.
KANBAN_CLI_RETIRED_MESSAGE = (
    "hermes kanban is RETIRED as of 2026-12-05: the board of record is yaanban.\n"
    "No store was opened and no card was created by this command.\n"
    "File work with the yaanban tools (yaanban_task create / yaanban_read), not the CLI.\n"
    "Exit code 2 is the retirement, not a usage error."
)

#: The exit code the shell sees. 2 is argparse's usage-error code too, which is why the message
#: says so explicitly - a caller must not read the retirement as a mistyped flag.
EXIT_RETIRED = 2


def kanban_command(args=None) -> int:
    """Refuse ``hermes kanban …``. Prints the fixed message to stderr; never touches a store."""
    print(KANBAN_CLI_RETIRED_MESSAGE, file=sys.stderr)
    return EXIT_RETIRED


#: The console's command-family surface names the handler ``cmd_kanban``.
cmd_kanban = kanban_command


def first_command_token(parser, argv):
    """The token argparse will read as the subcommand: the first bare token after global flags.

    ``hermes kanban …`` and ``hermes -m <model> kanban …`` must be refused the same way. Keying the
    refusal on ``argv[0]`` (the first cut) let every flag-first spelling past the guard into
    argparse, where the answer is a usage error - or, worse, a different command entirely. The
    value-taking flags are read off the parser itself, so this cannot drift from the CLI's own
    definition of them, and ``-c/--continue`` (``nargs='?'``) is treated as an optional value so
    ``hermes -c kanban`` stays "resume the session named kanban", not a refused subcommand.
    """
    values, optional = set(), set()
    for action in getattr(parser, "_actions", ()):  # never raise on a foreign parser
        opts = getattr(action, "option_strings", ())
        if not opts:
            continue
        nargs = getattr(action, "nargs", None)
        if nargs == "?":
            optional.update(o.split("=", 1)[0] for o in opts)
        elif nargs != 0:
            values.update(o.split("=", 1)[0] for o in opts)
    i = 0
    while i < len(argv):
        tok = argv[i]
        if tok == "--":
            return argv[i + 1] if i + 1 < len(argv) else None
        if tok.startswith("-") and tok != "-":
            name = tok.split("=", 1)[0]
            if "=" not in tok:
                if name in values:
                    i += 2
                    continue
                if name in optional and i + 1 < len(argv) and not argv[i + 1].startswith("-"):
                    i += 2
                    continue
            i += 1
            continue
        return tok
    return None


def refuse_if_retired(parser, argv) -> None:
    """Exit 2 with the fixed message when the subcommand is ``kanban`` - before argparse runs."""
    if first_command_token(parser, argv) == "kanban":
        print(KANBAN_CLI_RETIRED_MESSAGE, file=sys.stderr)
        raise SystemExit(EXIT_RETIRED)


def build_parser(subparsers):
    """Register the ``kanban`` subcommand as a refusal, for the CLI and the console alike."""
    parser = subparsers.add_parser(
        "kanban", help="RETIRED - the board of record is yaanban",
        description=KANBAN_CLI_RETIRED_MESSAGE)
    # Swallow whatever the caller typed (`create`, `boards rm`, `--board x` after the verb) so the
    # answer is the retirement message rather than argparse's "unrecognized arguments", which
    # reads as a syntax mistake and invites a retry with different flags.
    try:
        parser.add_argument("kanban_retired_args", nargs="*")
    except Exception:  # noqa: BLE001 - a parser that cannot take extras still refuses
        pass
    parser.set_defaults(func=cmd_kanban)
    return parser
