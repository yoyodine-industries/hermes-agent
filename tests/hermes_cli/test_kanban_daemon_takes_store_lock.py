"""The standalone dispatcher must REFUSE to race the gateway, not warn about it.

``hermes kanban daemon --force`` used to print a banner saying that with a gateway
running "you have two dispatchers racing for claims" and then start the race
anyway. The gateway's embedded dispatcher holds ``<store>/kanban/.dispatcher.lock``;
the standalone loop now takes that same singleton lock, so a second dispatcher is a
refusal (exit 2), never a permitted duplicate. Two dispatch loops double reclaim
frequency and claim events, and concurrent manual checkpoints under
``wal_autocheckpoint=0`` can corrupt index pages.
"""
from __future__ import annotations

import argparse
from pathlib import Path

import pytest


@pytest.fixture()
def store_home(tmp_path, monkeypatch):
    """Isolated store: HERMES_HOME and HERMES_KANBAN_HOME both point at it."""
    home = tmp_path / ".hermes"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setenv("HERMES_KANBAN_HOME", str(home))
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    from hermes_cli import kanban_db as kb

    kb.init_db()
    return home


def _args(**over):
    base = dict(force=True, interval=5, max=4, failure_limit=2, pidfile=None, verbose=False)
    base.update(over)
    return argparse.Namespace(**base)


def _lock_path(home: Path) -> Path:
    return home / "kanban" / ".dispatcher.lock"


def test_a_held_store_lock_refuses_to_start_the_loop(store_home, monkeypatch, capsys):
    """The gateway (here: this process) holds the lock -> exit 2, zero ticks run."""
    from gateway import kanban_watchers_common as kw
    from hermes_cli import kanban_db_dispatch as kbd
    from hermes_cli import kanban_ops

    started = []
    monkeypatch.setattr(kbd, "run_daemon", lambda **kwargs: started.append(kwargs))

    handle, state = kw._acquire_singleton_lock(_lock_path(store_home))
    assert state == "held", state  # this test process stands in for the gateway
    try:
        rc = kanban_ops._cmd_daemon(_args())
    finally:
        kw._release_singleton_lock(handle)

    assert rc == 2
    assert not started, "a contended daemon must not run a single dispatch tick"
    err = capsys.readouterr().err
    # The refusal names the lock and the holder, so the operator knows what to stop.
    assert str(_lock_path(store_home)) in err
    assert "gateway" in err.lower()
    assert "already holds" in err


def test_the_first_daemon_holds_the_lock_while_it_runs_and_releases_it_after(
    store_home, monkeypatch, capsys
):
    from gateway import kanban_watchers_common as kw
    from hermes_cli import kanban_db_dispatch as kbd
    from hermes_cli import kanban_ops

    observed = {}

    def fake_run_daemon(**kwargs):
        # While the loop runs this process IS the store's dispatcher: a second
        # acquirer (a gateway booting, another daemon) sees contention.
        other, state = kw._acquire_singleton_lock(_lock_path(store_home))
        observed["inside"] = state
        kw._release_singleton_lock(other)
        return None

    monkeypatch.setattr(kbd, "run_daemon", fake_run_daemon)

    rc = kanban_ops._cmd_daemon(_args())

    assert rc == 0
    assert observed["inside"] == "contended"
    # Released on the way out, or the next daemon/gateway could never start.
    handle, state = kw._acquire_singleton_lock(_lock_path(store_home))
    assert state == "held", state
    kw._release_singleton_lock(handle)

    err = capsys.readouterr().err
    assert "HOLDING this store's dispatcher lock" in err
    assert "two dispatchers racing" not in err
