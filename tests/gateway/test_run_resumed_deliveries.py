"""Gateway side of resumed peer-delivery claims: adopt at resume, settle with the turn's result."""
from __future__ import annotations

import json
import time
from pathlib import Path

import pytest

from gateway import run_resumed_deliveries as rrd
from tools import bot_delivery_queue as q

DEFAULTS = dict(q._DEFAULTS)


@pytest.fixture(autouse=True)
def _pin_config(monkeypatch):
    monkeypatch.setattr(q, "_cfg", lambda key, **kw: DEFAULTS[key])


def _did(n: int) -> str:
    return f"{n:032x}"


def _claimed(root: Path, n=1, *, target_session_id="sess-1"):
    q.admit(
        root,
        sender_profile="alpha",
        target_profile="bravo",
        target_session_id=target_session_id,
        idempotency_key=f"peer-{_did(n)}",
        fingerprint=f"fp-{_did(n)}",
        delivery_id=_did(n),
        message=f"hello {n}",
        now_ns=time.time_ns(),
    )
    assert q.claim_next(root, target_profile="bravo", lease_ok=True) is not None
    q.note_turn_start(root, _did(n))
    return root / "runtime" / q.DELIVERY_DIR_NAME / q.CLAIMED_DIR / f"{_did(n)}.json"


@pytest.fixture()
def home(tmp_path, monkeypatch):
    root = tmp_path / "hermes"
    spool = root / "runtime" / q.DELIVERY_DIR_NAME
    spool.mkdir(parents=True)
    import hermes_constants
    monkeypatch.setattr(hermes_constants, "get_process_hermes_home", lambda: root)
    return root


class _Runner:
    pass


def test_adopt_then_settle_delivered_with_the_resumed_turns_reply(home):
    runner = _Runner()
    path = _claimed(home)
    # Age the claim onto a pid that is not us, as a restart would leave it.
    record = json.loads(path.read_text(encoding="utf-8"))
    for entry in record["attempts_log"]:
        if entry.get("ended_at") is None:
            entry["pid"] = 1
    path.write_text(json.dumps(record), encoding="utf-8")

    adopted = rrd.adopt_for_resumed_session(runner, "sess-1")
    assert adopted == [(str(home), _did(1))]
    record = json.loads(path.read_text(encoding="utf-8"))
    entry = q._open_attempt(record)
    assert entry is not None and entry["pid"] == __import__("os").getpid()

    settled = rrd.settle_for_resumed_session(runner, "sess-1", delivered=True, reply="the answer")
    assert settled == 1
    done = json.loads(
        (home / "runtime" / q.DELIVERY_DIR_NAME / q.SETTLED_DIR / f"{_did(1)}.json").read_text(encoding="utf-8")
    )
    assert done["status"] == q.STATUS_DELIVERED
    assert done["reply"] == "the answer"
    # Settling twice is a no-op: the adopted claims are popped.
    assert rrd.settle_for_resumed_session(runner, "sess-1", delivered=True, reply="again") == 0


def test_a_session_with_no_claims_adopts_nothing(home):
    runner = _Runner()
    _claimed(home, target_session_id="another-session")
    assert rrd.adopt_for_resumed_session(runner, "sess-1") == []
    assert rrd.settle_for_resumed_session(runner, "sess-1", delivered=True) == 0


def test_failed_resumed_turn_settles_the_claim_failed(home):
    runner = _Runner()
    _claimed(home)
    rrd.adopt_for_resumed_session(runner, "sess-1")
    assert rrd.settle_for_resumed_session(runner, "sess-1", delivered=False, error="boom") == 1
    done = json.loads(
        (home / "runtime" / q.DELIVERY_DIR_NAME / q.SETTLED_DIR / f"{_did(1)}.json").read_text(encoding="utf-8")
    )
    assert done["status"] == q.STATUS_FAILED
    assert done["error"] == "boom"
