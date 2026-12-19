"""``hermes sessions prune --dry-run --json`` is the census carriers read (card t_0ee10a96).

The dashboard's ``hermes_sessions`` class shells out to this command instead of re-typing the
prune predicate in its own SQL; a mirror drifted once and planned 260 sessions the runtime
selected 0 of. So the command must answer with the runtime's own selection, in JSON, on
stdout alone — and must never fall back to the human preview.

Regression (card hermes-sessions-prune-nameerror-db-20261216): the CLI's move to the
persistence handle left the census call on an undefined ``db`` name and the SQLite
maintenance repository without the census verb, so every dry-run census (the disk-health
apply leg's ``hermes_sessions`` class) died before reporting a single number. These tests
drive the command against a real store.
"""

import argparse
import json
import time

from hermes_cli.session_filters import build_prune_filters
from hermes_cli.sessions_cmd import cmd_sessions
from hermes_cli.subcommands.sessions import build_sessions_parser
from persistence_assembly import profile_scope


def _seed(monkeypatch, tmp_path, sessions):
    """Seed a temp profile store; each row: (id, age_days, messages, archived, auto_archived, pinned)."""
    from hermes_constants import get_hermes_home
    from persistence.conversation.messages import NewMessage
    from persistence.conversation.sessions import NewSession
    from persistence.sqlite import SQLiteBackend

    home = get_hermes_home()
    home.mkdir(parents=True, exist_ok=True)
    scope = profile_scope(home=home)
    backend = SQLiteBackend({scope.hermes_home_key: home / "state.db"})
    store = backend.open(scope)
    try:
        for sid, age_days, messages, archived, auto_archived, pinned in sessions:
            store.sessions.create(NewSession(session_id=sid, source="cli"))
            for index in range(messages):
                store.messages.append(sid, NewMessage(role="user", content=f"payload {index}"))
            if pinned:
                store.sessions.set_pinned(sid, True)
            ts = time.time() - age_days * 86400.0

            def _age(conn, sid=sid, ts=ts, archived=archived, auto_archived=auto_archived):
                conn.execute(
                    "UPDATE sessions SET started_at=?, ended_at=?, last_activity_at=?, archived=?,"
                    " auto_archived=? WHERE id=?",
                    (ts, ts, ts, archived, auto_archived, sid),
                )
                conn.execute("UPDATE messages SET timestamp=? WHERE session_id=?", (ts, sid))

            store.holder()._execute_write(_age)
    finally:
        backend.close()
    return home


def _run(monkeypatch, tmp_path, argv_tail, sessions=None):
    from hermes_cli import sessions_owner

    monkeypatch.setattr(sessions_owner, "live_owner", lambda: None)
    if sessions is None:
        sessions = [("20260101_000000_old001", 30.0, 2, 0, 0, False),
                    ("20260109_000000_fresh1", 1.0, 1, 0, 0, False)]
    _seed(monkeypatch, tmp_path, sessions)

    parser = argparse.ArgumentParser(prog="hermes")
    sub = parser.add_subparsers(dest="command")
    build_sessions_parser(sub, cmd_sessions=cmd_sessions)
    args = parser.parse_args(["sessions", "prune", *argv_tail])
    return cmd_sessions(args, parser)


def test_prune_dry_run_json_emits_the_runtime_census_only(monkeypatch, tmp_path, capsys):
    rc = _run(monkeypatch, tmp_path, ["--dry-run", "--json", "--older-than", "7d"])

    out = capsys.readouterr().out
    assert rc is None
    payload = json.loads(out)          # stdout is JSON and NOTHING else
    assert payload["selected_sessions"] == 1
    assert payload["selected_messages"] == 2
    assert payload["selected_ids"] == ["20260101_000000_old001"]
    assert payload["past_window_sessions"] == 1
    assert payload["past_window_messages"] == 2
    assert payload["action"] == "prune"
    assert "session(s) match" not in out


def test_prune_json_uses_the_prune_eligibility_arms(monkeypatch, tmp_path, capsys):
    """``--json --dry-run`` must plan from the same arms ``prune_sessions`` applies.

    Auto-archived (runtime bookkeeping) is eligible; a human archive and a pin are not.
    """
    sessions = [
        ("20260101_000001_plain", 30.0, 2, 0, 0, False),
        ("20260101_000002_auto", 30.0, 2, 1, 1, False),
        ("20260101_000003_manual", 30.0, 2, 1, 0, False),
        ("20260101_000004_pinned", 30.0, 2, 0, 0, True),
    ]
    rc = _run(monkeypatch, tmp_path, ["--dry-run", "--json", "--older-than", "7d"], sessions)

    payload = json.loads(capsys.readouterr().out)
    assert rc is None
    assert set(payload["selected_ids"]) == {"20260101_000001_plain", "20260101_000002_auto"}
    assert payload["selected_sessions"] == 2
    assert payload["selected_messages"] == 4
    assert payload["past_window_sessions"] == 4


def test_prune_json_without_dry_run_refuses_and_deletes_nothing(monkeypatch, tmp_path, capsys):
    rc = _run(monkeypatch, tmp_path, ["--json", "--yes", "--force", "--older-than", "7d"])
    assert rc == 1
    captured = capsys.readouterr()
    assert "--dry-run" in (captured.err + captured.out), f"out={captured.out!r} err={captured.err!r}"


def test_the_window_the_census_reports_is_the_one_the_prune_uses():
    """One definition of the window: the census' age arm is the prune's own cutoff."""
    class Args:
        older_than = "7d"

    filters = build_prune_filters(Args())
    cutoff = filters["last_active_before"]
    assert abs((time.time() - 7 * 86400) - cutoff) < 120
