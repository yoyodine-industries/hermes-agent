"""A peer delivery whose turn a restart interrupted is adopted by the process that resumes it.

The defect this pins, measured live on 2026-12-21: delivery d92e1520 was claimed by the gateway
process, its turn started, and the process exited mid-turn (gateway restart). The restarted
gateway resumed the interrupted session from the transcript and answered the message, but the
claim still named the dead pid -- so the next sweep settled the delivery ``ambiguous`` and told
the sender the payload MAY never have been read, although it had just been answered. Two harms:
a false uncertainty notice to the sender, and no record of the reply that was actually produced.

``adopt_resumed_claims`` is the fix at the queue: the resuming process re-stamps the open claim
with its own pid, so the lease stays held, and settles the record with the resumed turn's own
outcome (``settle_resumed_deliveries``).
"""

from __future__ import annotations

import json
import subprocess
import sys
import time
from pathlib import Path

import pytest

from tools import bot_delivery_queue as q
from bots import relay as bot_relay

DEFAULTS = dict(q._DEFAULTS)


@pytest.fixture(autouse=True)
def _pin_config(monkeypatch):
    monkeypatch.setattr(q, "_cfg", lambda key, **kw: DEFAULTS[key])


def _did(n: int) -> str:
    return f"{n:032x}"


def _spool(home) -> Path:
    return Path(home) / "runtime" / q.DELIVERY_DIR_NAME


def _dead_pid() -> int:
    proc = subprocess.Popen([sys.executable, "-c", "pass"])
    proc.wait(timeout=30)
    assert bot_relay._pid_alive(proc.pid) is False
    return proc.pid


def _claimed(home, n=1, *, target_session_id="sess-1", turn_started=True, pid=None):
    q.admit(
        home,
        sender_profile="alpha",
        target_profile="bravo",
        target_session_id=target_session_id,
        idempotency_key=f"peer-{_did(n)}",
        fingerprint=f"fp-{_did(n)}",
        delivery_id=_did(n),
        message=f"hello {n}",
        now_ns=time.time_ns(),
    )
    record = q.claim_next(home, target_profile="bravo", lease_ok=True)
    assert record is not None
    q.note_turn_start(home, _did(n))
    path = _spool(home) / q.CLAIMED_DIR / f"{_did(n)}.json"
    record = json.loads(path.read_text(encoding="utf-8"))
    for entry in record["attempts_log"]:
        if entry.get("ended_at") is None:
            if not turn_started:
                entry.pop("turn_started_at", None)
            if pid is not None:
                entry["pid"] = pid
    path.write_text(json.dumps(record), encoding="utf-8")
    return path


def test_adoption_restamps_the_dead_claimers_pid_with_the_resuming_process(tmp_path):
    dead = _dead_pid()
    _claimed(tmp_path, pid=dead)

    adopted = q.adopt_resumed_claims(tmp_path, session_id="sess-1")

    assert adopted == [_did(1)]
    record = json.loads((_spool(tmp_path) / q.CLAIMED_DIR / f"{_did(1)}.json").read_text(encoding="utf-8"))
    entry = q._open_attempt(record)
    assert entry is not None
    assert entry["pid"] != dead
    assert entry["adopted_at"] is not None
    # The adopted claim is no longer a lost lease: the lease stays held by a live pid.
    assert q.lease_lost(record, home=tmp_path) is False


def test_adoption_ignores_other_sessions_and_already_settled_records(tmp_path):
    dead = _dead_pid()
    _claimed(tmp_path, 1, target_session_id="other-session", pid=dead)
    _claimed(tmp_path, 2, target_session_id="sess-1", pid=dead)

    adopted = q.adopt_resumed_claims(tmp_path, session_id="sess-1")

    assert adopted == [_did(2)]
    untouched = json.loads((_spool(tmp_path) / q.CLAIMED_DIR / f"{_did(1)}.json").read_text(encoding="utf-8"))
    untouched_entry = q._open_attempt(untouched)
    assert untouched_entry is not None and untouched_entry["pid"] == dead


def test_a_resumed_turn_settles_the_adopted_delivery_delivered_with_its_reply(tmp_path):
    dead = _dead_pid()
    _claimed(tmp_path, pid=dead)
    assert q.adopt_resumed_claims(tmp_path, session_id="sess-1") == [_did(1)]

    settled = q.settle_resumed_deliveries(tmp_path, [_did(1)], delivered=True, reply="the answer")

    assert len(settled) == 1
    assert settled[0]["status"] == q.STATUS_DELIVERED
    assert settled[0]["reply"] == "the answer"
    record = json.loads((_spool(tmp_path) / q.SETTLED_DIR / f"{_did(1)}.json").read_text(encoding="utf-8"))
    assert record["status"] == q.STATUS_DELIVERED
    assert record["reply"] == "the answer"
    assert not (_spool(tmp_path) / q.CLAIMED_DIR / f"{_did(1)}.json").exists()


def test_a_failed_resumed_turn_settles_the_adopted_delivery_failed_and_terminal(tmp_path):
    dead = _dead_pid()
    _claimed(tmp_path, pid=dead)
    q.adopt_resumed_claims(tmp_path, session_id="sess-1")

    settled = q.settle_resumed_deliveries(tmp_path, [_did(1)], delivered=False, error="model error")

    assert settled[0]["status"] == q.STATUS_FAILED
    assert settled[0]["error"] == "model error"
    assert settled[0]["status"] in q.TERMINAL_STATUSES


def test_a_claim_that_was_not_adopted_becomes_ambiguous_not_delivered(tmp_path):
    """The old outcome is still what an un-adopted dead claimer earns: the sweep cannot know
    whether the payload was read, so it must not claim delivery."""
    dead = _dead_pid()
    path = _claimed(tmp_path, pid=dead)
    record = json.loads(path.read_text(encoding="utf-8"))
    aged = time.time_ns() - int((2 * DEFAULTS["delivery_queue_ttl_seconds"] + 600) * 1e9)
    record["claimed_at"] = aged
    for entry in record["attempts_log"]:
        if entry.get("ended_at") is None:
            entry["started_at"] = aged
    path.write_text(json.dumps(record), encoding="utf-8")
    notices = []

    result = q.sweep_delivery_queue(tmp_path, on_lease_lost=notices.append)

    assert result == 1
    assert [r["delivery_id"] for r in notices] == [_did(1)]

    record = json.loads((_spool(tmp_path) / q.SETTLED_DIR / f"{_did(1)}.json").read_text(encoding="utf-8"))
    assert record["status"] == q.STATUS_AMBIGUOUS
