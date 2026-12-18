"""Tests for tools/bot_delivery_queue.py (spec §2 queue + §1 envelope)."""

from __future__ import annotations

import json
import time
from pathlib import Path

import pytest

from tools import bot_delivery_queue as q

DEFAULTS = dict(q._DEFAULTS)


@pytest.fixture(autouse=True)
def _pin_config(monkeypatch):
    """Pin bot_mode config to the spec defaults so tests are deterministic."""
    monkeypatch.setattr(q, "_cfg", lambda key, **kw: DEFAULTS[key])
    yield


def _did(n: int) -> str:
    return format(n, "032x")


class _LogCapture:
    """The module logger, captured: the deferral events are the only trace there is."""

    def __init__(self):
        self.lines = []

    def info(self, msg, *args, **kwargs):
        self.lines.append(msg % args if args else str(msg))

    def exception(self, msg, *args, **kwargs):  # pragma: no cover - failure path
        self.lines.append("EXCEPTION " + (msg % args if args else str(msg)))

    def debug(self, msg, *args, **kwargs):
        self.lines.append("debug " + (msg % args if args else str(msg)))

    def warning(self, msg, *args, **kwargs):
        self.lines.append("warning " + (msg % args if args else str(msg)))

    def __contains__(self, needle):
        return any(needle in line for line in self.lines)


def _admit(home, n=1, *, sender="alpha", target="bravo", profile_hint=None, now_ns=None):
    return q.admit(
        home,
        sender_profile=sender,
        target_profile=target,
        target_session_id="sess-1",
        idempotency_key=f"peer-{_did(n)}",
        fingerprint=f"fp-{_did(n)}",
        delivery_id=_did(n),
        message=f"hello {n}",
        now_ns=now_ns,
    )


def _queued_path(home, n):
    return Path(home) / "runtime" / q.DELIVERY_DIR_NAME / q.QUEUE_DIR / f"{_did(n)}.json"


def _claimed_path(home, n):
    return Path(home) / "runtime" / q.DELIVERY_DIR_NAME / q.CLAIMED_DIR / f"{_did(n)}.json"


def _settled_path(home, n):
    return Path(home) / "runtime" / q.DELIVERY_DIR_NAME / q.SETTLED_DIR / f"{_did(n)}.json"


# ---------------------------------------------------------------- vocabulary
def test_no_target_busy_in_vocabulary():
    # 8 since t-76be5e4334: `deferred` is a first-class state (a retryable refusal waiting out
    # its backoff), and `target_busy` is still NOT a status -- contention is expressed as
    # `queued` + a status_detail, which is why the count is 8 and not 9.
    assert len(q.STATUSES) == 8
    assert "target_busy" not in q.STATUSES
    assert set(q.STATUSES) == {
        "queued",
        "deferred",
        "running",
        "delivered",
        "failed",
        "expired",
        "cancelled",
        "ambiguous",
    }
    assert set(q.RESULTS) == {"delivered", "receipt", "failed", "refused", "unknown"}


def test_failure_reason_vocabulary_adds_only_queue_full():
    from tools import bot_failure_reasons as reasons

    assert "queue_full" in reasons.ALL_REASONS
    assert "target_busy" not in reasons.ALL_REASONS
    assert "queue_full" not in reasons.AUTO_RETRYABLE


def test_field_counts():
    # 24 since t_f93b2489: `holder` (the call-time holder observation) is appended LAST, so
    # every existing envelope field keeps its index and "no extras" stays true by construction.
    assert len(q.ENVELOPE_FIELDS) == 24
    assert q.ENVELOPE_FIELDS[0] == "object"
    assert q.ENVELOPE_FIELDS[-1] == "holder"
    assert len(q.RECORD_FIELDS) == 20  # the DURABLE record is untouched: holder is never persisted


# ---------------------------------------------------------------- enqueue
def test_defaults_match_spec():
    assert DEFAULTS["receipt_after_seconds"] == 15
    assert DEFAULTS["delivery_queue_ttl_seconds"] == 1800
    assert DEFAULTS["delivery_queue_max_per_profile"] == 32
    assert DEFAULTS["delivery_queue_max_per_sender"] == 8
    assert DEFAULTS["delivery_retry_base_seconds"] == 2
    assert DEFAULTS["delivery_sweep_seconds"] == 30
    assert DEFAULTS["delivery_max_turn_attempts"] == 3
    assert DEFAULTS["delivery_probe_base_seconds"] == 0.5
    assert DEFAULTS["delivery_probe_max_seconds"] == 2.0
    assert DEFAULTS["lease_probe_seconds"] == 2


def test_admit_writes_twenty_field_record(tmp_path):
    record = _admit(tmp_path, 1)
    assert list(record) == list(q.RECORD_FIELDS)
    assert record["status"] == "queued"
    assert record["attempts"] == 0
    assert record["reoffer_count"] == 0
    assert record["queue_position"] == 1
    assert record["sequence"] == 1
    assert record["claimed_at"] is None
    assert record["attempts_log"] == []
    assert record["reply"] is None and record["error"] is None
    assert record["reason"] is None
    assert record["status_detail"].startswith("target_busy: turn slot held")
    assert record["created_at"] == record["updated_at"]
    assert record["created_at"] > 10 ** 18  # ns epoch

    on_disk = json.loads(_queued_path(tmp_path, 1).read_text())
    assert on_disk == record


def test_admit_is_idempotent_on_delivery_id(tmp_path):
    first = _admit(tmp_path, 1)
    second = _admit(tmp_path, 1)
    assert second == first
    files = list(
        (Path(tmp_path) / "runtime" / q.DELIVERY_DIR_NAME / q.QUEUE_DIR).glob("*.json")
    )
    assert len(files) == 1
    assert q.queue_depth(tmp_path, target_profile="bravo") == 1


def test_admit_assigns_fifo_sequence_and_position(tmp_path):
    a = _admit(tmp_path, 1)
    b = _admit(tmp_path, 2)
    c = _admit(tmp_path, 3)
    assert [a["sequence"], b["sequence"], c["sequence"]] == [1, 2, 3]
    assert [a["queue_position"], b["queue_position"], c["queue_position"]] == [1, 2, 3]


def test_capacity_per_profile_is_32(tmp_path):
    for n in range(1, 33):
        _admit(tmp_path, n, sender=f"sender-{n}")
    assert q.queue_depth(tmp_path, target_profile="bravo") == 32
    with pytest.raises(q.QueueFullError) as excinfo:
        _admit(tmp_path, 99, sender="sender-99")
    assert excinfo.value.reason == "queue_full"
    assert "cap per_profile (32)" in str(excinfo.value)
    assert excinfo.value.retry_after_seconds == 60.0
    # no reservation was taken: the 33rd delivery left nothing behind
    assert q.queue_depth(tmp_path, target_profile="bravo") == 32


def test_the_refusal_names_its_producer_and_its_measurement(tmp_path):
    """t-472882212f (1): ``queue_full`` has more than one producer, so the refusal names which.

    A reader who is told only "queue full" cannot tell a saturated sender queue from a gate that
    lives in another module and refuses a different thing, and the remedies differ (drain vs raise a
    cap vs retry). The evidence travels IN the refusal: producer, the count actually measured, and
    the store it was measured in.
    """
    for n in range(1, 33):
        _admit(tmp_path, n, sender=f"sender-{n}")
    with pytest.raises(q.QueueFullError) as excinfo:
        _admit(tmp_path, 99, sender="sender-99")
    err = excinfo.value
    assert err.producer == "tools.bot_delivery_queue:admit"
    assert err.measured == 32
    assert err.store == str(q.delivery_root(tmp_path))
    text = str(err)
    assert "measured 32/32" in text
    assert "at tools.bot_delivery_queue:admit" in text
    assert str(q.delivery_root(tmp_path)) in text
    # the cap is still named, and the retry advice is unchanged for a sender-side refusal
    assert "cap per_profile (32)" in text and "safe to retry" in text


def test_check_capacity_names_itself_not_admit(tmp_path):
    """The pre-write check is a DISTINCT producer and must not be read as ``admit``'s refusal.

    ``check_capacity`` refuses before any reservation exists; folding both into one name would
    restore exactly the ambiguity this card is about -- two gates, one string.
    """
    for n in range(1, 33):
        _admit(tmp_path, n, sender=f"sender-{n}")
    with pytest.raises(q.QueueFullError) as excinfo:
        q.check_capacity(tmp_path, target_profile="bravo", sender_profile="late")
    err = excinfo.value
    assert err.producer == "tools.bot_delivery_queue:check_capacity"
    assert err.measured == 32
    assert "tools.bot_delivery_queue:check_capacity" in str(err)


def test_a_bare_detail_prints_no_dangling_evidence():
    """Back-compat: a caller that knows no producer still gets a clean sentence (no ``; `` stub)."""
    text = q.queue_full_detail()
    assert text.startswith("queue full (")
    assert "measured" not in text and " at tools." not in text
    assert "; ; " not in text and "();" not in text


def test_capacity_per_sender_is_8(tmp_path):
    for n in range(1, 9):
        _admit(tmp_path, n, sender="alpha")
    with pytest.raises(q.QueueFullError) as excinfo:
        _admit(tmp_path, 9, sender="alpha")
    assert excinfo.value.reason == "queue_full"
    # a different sender still fits under the per-profile cap
    _admit(tmp_path, 10, sender="charlie")
    assert q.queue_depth(tmp_path, target_profile="bravo") == 9


def test_admit_rejects_bad_keys_and_ids(tmp_path):
    with pytest.raises(ValueError):
        q.validate_idempotency_key("")
    with pytest.raises(ValueError):
        q.validate_idempotency_key("bad\nkey")
    with pytest.raises(ValueError):
        q.validate_idempotency_key("x" * 256)
    assert q.validate_idempotency_key("  peer-abc  ") == "peer-abc"
    with pytest.raises(ValueError):
        q.validate_delivery_id("NOTHEX")


# ---------------------------------------------------------------- claim
def test_claim_next_is_fifo(tmp_path):
    _admit(tmp_path, 1)
    _admit(tmp_path, 2)
    _admit(tmp_path, 3)
    claimed = [q.claim_next(tmp_path, target_profile="bravo", lease_ok=True) for _ in range(3)]
    assert [r["delivery_id"] for r in claimed] == [_did(1), _did(2), _did(3)]
    assert all(r["status"] == "running" for r in claimed)
    assert [r["attempts"] for r in claimed] == [1, 1, 1]
    assert claimed[0]["claimed_at"] is not None
    assert claimed[0]["attempts_log"][0]["status"] == "running"
    assert claimed[0]["attempts_log"][0]["ended_at"] is None
    assert _queued_path(tmp_path, 1).exists() is False
    assert _claimed_path(tmp_path, 1).exists() is True
    assert q.claim_next(tmp_path, target_profile="bravo", lease_ok=True) is None


def test_claim_contended_lease_keeps_attempts_and_reoffers(tmp_path):
    _admit(tmp_path, 1)
    assert q.claim_next(tmp_path, target_profile="bravo", lease_ok=False) is None
    record = q.read_record(tmp_path, _did(1))
    assert record["status"] == "queued"
    assert record["attempts"] == 0  # contention never consumes an attempt
    assert record["reoffer_count"] == 1
    assert record["status_detail"] == q.STATUS_DETAIL_LEASE_CONTENDED
    assert record["claimed_at"] is None
    assert _claimed_path(tmp_path, 1).exists() is False
    q.claim_next(tmp_path, target_profile="bravo", lease_ok=False)
    assert q.read_record(tmp_path, _did(1))["reoffer_count"] == 2


def test_claim_ignores_other_profiles(tmp_path):
    _admit(tmp_path, 1, target="bravo")
    _admit(tmp_path, 2, target="delta")
    claimed = q.claim_next(tmp_path, target_profile="delta", lease_ok=True)
    assert claimed["delivery_id"] == _did(2)


# ---------------------------------------------------------------- requeue
def test_requeue_leaves_attempts_unchanged(tmp_path):
    _admit(tmp_path, 1)
    claimed = q.claim_next(tmp_path, target_profile="bravo", lease_ok=True)
    assert claimed["attempts"] == 1
    requeued = q.requeue(tmp_path, _did(1))
    assert requeued["status"] == "queued"
    assert requeued["attempts"] == 1  # unchanged by requeue
    assert requeued["reoffer_count"] == 1
    assert requeued["claimed_at"] is None
    assert requeued["attempts_log"][0]["ended_at"] is not None
    assert requeued["attempts_log"][0]["reason"] == "requeued"
    assert _queued_path(tmp_path, 1).exists()
    assert not _claimed_path(tmp_path, 1).exists()
    # idempotent
    assert q.requeue(tmp_path, _did(1))["reoffer_count"] == 1


def test_requeue_missing_record(tmp_path):
    with pytest.raises(FileNotFoundError):
        q.requeue(tmp_path, _did(7))


# ---------------------------------------------------------------- settle
def test_settle_terminal_delivered(tmp_path):
    _admit(tmp_path, 1)
    q.claim_next(tmp_path, target_profile="bravo", lease_ok=True)
    settled = q.settle(tmp_path, _did(1), status="delivered", reply="pong")
    assert settled["status"] == "delivered"
    assert settled["reply"] == "pong"
    assert settled["attempts"] == 1
    assert settled["attempts_log"][0]["ended_at"] is not None
    assert _settled_path(tmp_path, 1).exists()
    assert not _claimed_path(tmp_path, 1).exists()
    assert q.queue_depth(tmp_path, target_profile="bravo") == 0
    # idempotent replay of the same terminal outcome
    assert q.settle(tmp_path, _did(1), status="delivered")["status"] == "delivered"


def test_settle_rejects_non_terminal_and_conflicting_replay(tmp_path):
    _admit(tmp_path, 1)
    q.claim_next(tmp_path, target_profile="bravo", lease_ok=True)
    with pytest.raises(ValueError):
        q.settle(tmp_path, _did(1), status="queued")
    q.settle(tmp_path, _did(1), status="delivered")
    with pytest.raises(ValueError):
        q.settle(tmp_path, _did(1), status="failed", error="boom")


def test_settle_failed_carries_error_and_reason(tmp_path):
    _admit(tmp_path, 1)
    q.claim_next(tmp_path, target_profile="bravo", lease_ok=True)
    settled = q.settle(
        tmp_path, _did(1), status="failed", error="turn failed", reason="runtime_offline"
    )
    env = q.build_envelope(settled)
    assert env["result"] == "failed"
    assert env["error"] == "turn failed"
    assert env["reason"] == "runtime_offline"
    assert env["retryable"] is True


# ---------------------------------------------------------------- expiry + sweep
def test_sweep_expires_an_unoffered_record_as_never_offered(tmp_path):
    """t_43f11055 (b): accepted, NEVER OFFERED to a turn, then dead-lettered."""
    old = time.time_ns() - int(2 * 3600 * 1e9)
    _admit(tmp_path, 1, now_ns=old)
    assert q.sweep_delivery_queue(tmp_path) == 1
    record = q.read_record(tmp_path, _did(1))
    assert record["status"] == "expired"
    assert record["reason"] == q.REASON_NEVER_OFFERED
    assert record["status_detail"] == q.never_offered_detail()
    assert "never offered" in record["status_detail"]
    assert _settled_path(tmp_path, 1).exists()
    assert q.sweep_delivery_queue(tmp_path) == 0


def test_sweep_expires_an_offered_record_as_queued_expired(tmp_path):
    """The other classification: a turn WAS offered it and it still went unread.

    Since the A1/A6 evidence protocol, "offered" means the claim recorded the START of a
    turn -- not merely that an attempt was taken (a claim that never started one was never
    offered the payload, and classifies ``never_offered``).
    """
    old = time.time_ns() - int(2 * 3600 * 1e9)
    _admit(tmp_path, 1, now_ns=old)
    claimed = q.claim_next(tmp_path, target_profile="bravo", lease_ok=True)
    assert claimed["attempts"] == 1
    # Offered to a turn that started, then handed back to the queue: attempts stays 1
    assert q.note_turn_start(tmp_path, _did(1)) is not None
    q.requeue(tmp_path, _did(1))
    assert q.sweep_delivery_queue(tmp_path) == 1
    record = q.read_record(tmp_path, _did(1))
    assert record["status"] == "expired"
    assert record["reason"] == q.REASON_QUEUED_EXPIRED
    assert record["status_detail"] == q.expired_detail()


def test_sweep_expires_nothing_while_the_agent_cap_is_full(tmp_path, monkeypatch):
    """t_43f11055 (a): the cap is a fleet-wide deferral, not an expiry verdict."""
    old = time.time_ns() - int(2 * 3600 * 1e9)
    _admit(tmp_path, 1, now_ns=old)
    calls = _LogCapture()
    monkeypatch.setattr(q, "logger", calls)

    assert q.sweep_delivery_queue(tmp_path, agent_cap_has_room_fn=lambda: False) == 0

    assert q.read_record(tmp_path, _did(1))["status"] == "queued"
    assert "age_kept_agent_cap" in calls
    assert "age_kept_slot_held" not in calls


def test_the_registered_cap_probe_answers_expiry_with_no_caller_argument(tmp_path):
    """The HOURLY chore passes no argument: the probe this process registered answers."""
    old = time.time_ns() - int(2 * 3600 * 1e9)
    _admit(tmp_path, 1, now_ns=old)
    try:
        q.register_agent_cap_probe(lambda: False)
        assert q.agent_cap_has_room() is False
        assert q.sweep_delivery_queue(tmp_path) == 0
        assert q.read_record(tmp_path, _did(1))["status"] == "queued"
        q.register_agent_cap_probe(lambda: True)
        assert q.sweep_delivery_queue(tmp_path) == 1
        assert q.read_record(tmp_path, _did(1))["status"] == "expired"
    finally:
        q.register_agent_cap_probe(None)
    # with no probe, unknown is not full -- a CLI has no view of the cap
    assert q.agent_cap_has_room() is True


def test_sweep_leaves_fresh_records_alone(tmp_path):
    _admit(tmp_path, 1)
    assert q.sweep_delivery_queue(tmp_path) == 0
    assert q.read_record(tmp_path, _did(1))["status"] == "queued"


def test_sweep_recovers_orphaned_claim(tmp_path):
    record = _admit(tmp_path, 1)
    claimed_dir = Path(tmp_path) / "runtime" / q.DELIVERY_DIR_NAME / q.CLAIMED_DIR
    claimed_dir.mkdir(parents=True, exist_ok=True)
    (claimed_dir / f"{_did(1)}.json").write_text(json.dumps(record))
    assert q.sweep_delivery_queue(tmp_path) == 1
    assert _queued_path(tmp_path, 1).exists()
    assert not _claimed_path(tmp_path, 1).exists()


# ---------------------------------------------------------------- derivation
def test_queued_seconds_counts_waiting_only(tmp_path):
    day_ago = time.time_ns() - int(86400 * 1e9)
    record = _admit(tmp_path, 1, now_ns=day_ago)
    waiting = q.queued_seconds(record)
    assert 86390 < waiting < 86410
    q.claim_next(tmp_path, target_profile="bravo", lease_ok=True)
    running = q.read_record(tmp_path, _did(1))
    # the 24h wait before the turn started is still counted; no new queued time
    assert q.queued_seconds(running) == pytest.approx(86400.0, abs=1.0)

    fresh = _admit(tmp_path, 2, now_ns=time.time_ns())
    assert q.queued_seconds(fresh) < 1.0
    q.claim_next(tmp_path, target_profile="bravo", lease_ok=True)
    assert q.queued_seconds(q.read_record(tmp_path, _did(2))) < 1.0


def test_backoff_curves(tmp_path):
    class _Mid:
        def uniform(self, a, b):
            return (a + b) / 2

    mid = _Mid()
    assert [round(q.probe_delay(n, rng=mid), 3) for n in range(4)] == [0.5, 1.0, 2.0, 2.0]
    assert [round(q.drainer_delay(n, rng=mid), 3) for n in range(7)] == [
        1.5,
        3.0,
        6.0,
        12.0,
        22.5,
        22.5,
        22.5,
    ]


def test_no_send_id_or_reoffer_in_record(tmp_path):
    record = _admit(tmp_path, 1)
    assert "send_id" not in record
    assert "reoffer_count" in record
    envelope = q.build_envelope(record)
    assert "reoffer_count" not in envelope
    assert len(envelope["send_id"]) == 32
    assert q.ENVELOPE_FIELDS.count("send_id") == 1
    assert "send_id" not in q.RECORD_FIELDS


# ---------------------------------------------------------------- envelope
def test_build_envelope_field_order(tmp_path):
    record = _admit(tmp_path, 1)
    env = q.build_envelope(record, send_id=_did(5), busy=True, waited_seconds=0.2)
    assert list(env) == list(q.ENVELOPE_FIELDS)
    assert env["object"] == "hermes.peer.send_result"
    assert env["result"] == "receipt"
    assert env["status"] == "queued"
    assert env["status_detail"].startswith("target_busy")
    assert env["send_id"] == _did(5)
    assert env["delivery_id"] == _did(1)
    assert env["idempotency_key"] == f"peer-{_did(1)}"
    assert env["replayed"] is False
    assert env["profile"] == "bravo"
    assert env["session_id"] == "sess-1"
    assert env["queue_position"] == 1
    assert env["attempts"] == 0
    assert env["waited_seconds"] == 0.2
    assert env["busy"] is True
    assert env["retryable"] is False
    assert env["retry_after_seconds"] is None
    assert env["reply"] is None
    assert env["error"] is None
    assert env["reason"] is None
    assert env["detail"] == q.DETAIL_RECEIPT
    assert env["at"] > 10 ** 9


def test_build_receipt_is_busy_zero_attempts(tmp_path):
    record = _admit(tmp_path, 1)
    env = q.build_receipt(record)
    assert env["result"] == "receipt"
    assert env["busy"] is True
    assert env["attempts"] == 0
    assert env["status"] == "queued"
    assert env["detail"] == q.DETAIL_RECEIPT
    assert env["waited_seconds"] == 15


def test_build_envelope_delivered(tmp_path):
    _admit(tmp_path, 1)
    q.claim_next(tmp_path, target_profile="bravo", lease_ok=True)
    record = q.settle(tmp_path, _did(1), status="delivered", reply="pong")
    env = q.build_envelope(record)
    assert env["result"] == "delivered"
    assert env["status"] == "delivered"
    assert env["attempts"] == 1
    assert env["reply"] == "pong"
    assert env["queue_position"] is None
    assert env["detail"] is None
    assert env["busy"] is False


def test_never_offered_is_in_the_documented_failure_vocabulary():
    """The reason we settle with must be a code consumers were told about (t_43f11055 b)."""
    from tools import bot_failure_reasons as reasons

    assert q.REASON_NEVER_OFFERED == reasons.NEVER_OFFERED
    assert reasons.NEVER_OFFERED in reasons.ALL_REASONS
    assert reasons.retry_action(reasons.NEVER_OFFERED) == reasons.RETRY_NONE


def test_build_envelope_expired_and_unknown(tmp_path):
    old = time.time_ns() - int(2 * 3600 * 1e9)
    _admit(tmp_path, 1, now_ns=old)
    q.sweep_delivery_queue(tmp_path)
    env = q.build_envelope(q.read_record(tmp_path, _did(1)))
    assert env["result"] == "failed"
    assert env["status"] == "expired"
    assert env["reason"] == q.REASON_NEVER_OFFERED
    assert env["detail"] == q.never_offered_detail()
    assert env["retryable"] is False


def test_retryable_is_reason_only():
    assert q.retryable({"result": "failed", "reason": "queue_full"}) is True
    assert q.retryable({"result": "failed", "reason": "runtime_offline"}) is True
    assert q.retryable({"result": "failed", "reason": "delivery_failed"}) is False
    assert q.retryable({"result": "receipt", "reason": "queue_full"}) is False
    assert q.retryable({"result": "delivered", "reason": None}) is False


def test_notification_text_strings(tmp_path):
    record = _admit(tmp_path, 1)
    assert q.build_notification_text(record) == q.DETAIL_RECEIPT
    live = dict(record, status_detail=q.STATUS_DETAIL_LIVE_OWNER)
    assert q.build_notification_text(live) == (
        "Delivery remains pending or its outcome is unknown. "
        "Do not resend; receipt is retained."
    )
    assert "do NOT resend" in q.DETAIL_RECEIPT


# --------------------------------------------------- admission-path helpers
def test_check_capacity_matches_admit_caps(tmp_path):
    """The pre-reserve capacity probe must agree with admit()'s own gate (§4.6 step 3)."""
    q.check_capacity(tmp_path, target_profile="bravo", sender_profile="alpha")  # empty: fine
    for n in range(1, q.max_per_sender() + 1):
        _admit(tmp_path, n)
    with pytest.raises(q.QueueFullError) as exc:
        q.check_capacity(tmp_path, target_profile="bravo", sender_profile="alpha")
    assert exc.value.reason == "queue_full"
    assert exc.value.retry_after_seconds == 60.0
    # A different sender is blocked by the same per-sender cap only for itself.
    q.check_capacity(tmp_path, target_profile="bravo", sender_profile="charlie")


def test_check_capacity_per_profile_cap(tmp_path):
    for n in range(1, q.max_per_profile() + 1):
        _admit(tmp_path, n, sender=f"s{n}")
    with pytest.raises(q.QueueFullError):
        q.check_capacity(tmp_path, target_profile="bravo", sender_profile="zeta")


def test_check_capacity_takes_no_reservation(tmp_path):
    for n in range(1, q.max_per_profile() + 1):
        _admit(tmp_path, n, sender=f"s{n}")
    with pytest.raises(q.QueueFullError):
        q.check_capacity(tmp_path, target_profile="bravo", sender_profile="alpha")
    assert not _queued_path(tmp_path, q.max_per_profile() + 1).exists()
    assert len(list((Path(tmp_path) / "runtime" / q.DELIVERY_DIR_NAME / q.QUEUE_DIR).glob("*.json"))) == q.max_per_profile()


def test_mark_contended_stamps_detail_without_consuming_attempts(tmp_path):
    _admit(tmp_path, 1)
    record = q.mark_contended(tmp_path, _did(1), now_ns=123)
    assert record["status"] == "queued"
    assert record["status_detail"] == "target_busy: turn slot held by another turn; delivery queued"
    assert record["attempts"] == 0
    assert record["reoffer_count"] == 0
    assert record["updated_at"] == 123
    assert q.read_record(tmp_path, _did(1))["status_detail"] == record["status_detail"]


def test_mark_contended_returns_none_for_unknown_delivery(tmp_path):
    assert q.mark_contended(tmp_path, _did(9)) is None


def test_mark_contended_leaves_a_claimed_record_alone(tmp_path):
    _admit(tmp_path, 1)
    claimed = q.claim_next(tmp_path, target_profile="bravo", lease_ok=True)
    assert q.mark_contended(tmp_path, _did(1)) is None
    stored = q.read_record(tmp_path, _did(1))
    assert stored["status"] == "running"
    assert stored["attempts"] == 1
    assert stored["status_detail"] == claimed["status_detail"]


# ------------------------------------------------- crash recovery (one replay)
def test_reoffer_ambiguous_requeues_exactly_once(tmp_path):
    _admit(tmp_path, 1)
    q.claim_next(tmp_path, target_profile="bravo", lease_ok=True)
    q.settle(tmp_path, _did(1), status="ambiguous", error="outcome unknown")
    assert _settled_path(tmp_path, 1).exists()

    record = q.reoffer_ambiguous(tmp_path, _did(1))
    assert record["status"] == "queued"
    assert record["reoffer_count"] == 1
    assert record["attempts"] == 1  # the re-run's attempt is counted at claim time
    assert record["status_detail"] == q.STATUS_DETAIL_TARGET_BUSY
    assert _queued_path(tmp_path, 1).exists()
    assert not _settled_path(tmp_path, 1).exists()

    # At most one recovery replay: the second same-key attempt gets nothing back.
    q.claim_next(tmp_path, target_profile="bravo", lease_ok=True)
    q.settle(tmp_path, _did(1), status="ambiguous")
    assert q.reoffer_ambiguous(tmp_path, _did(1)) is None


def test_reoffer_ambiguous_refuses_non_ambiguous_and_unknown(tmp_path):
    _admit(tmp_path, 1)
    q.claim_next(tmp_path, target_profile="bravo", lease_ok=True)
    q.settle(tmp_path, _did(1), status="delivered", reply="pong")
    assert q.reoffer_ambiguous(tmp_path, _did(1)) is None  # a delivered record never re-runs
    assert q.reoffer_ambiguous(tmp_path, _did(1)) is None  # unknown id
    assert q.read_record(tmp_path, _did(1))["status"] == "delivered"


def test_requeue_unstarted_rolls_back_an_uncharged_attempt(tmp_path):
    """Contention must never consume an attempt (§2.7 step 2, §4.9)."""
    _admit(tmp_path, 1)
    claimed = q.claim_next(tmp_path, target_profile="bravo", lease_ok=True)
    assert claimed["attempts"] == 1 and len(claimed["attempts_log"]) == 1

    back = q.requeue_unstarted(tmp_path, _did(1))
    assert back["status"] == "queued"
    assert back["attempts"] == 0
    assert back["attempts_log"] == []
    assert back["reoffer_count"] == 1
    assert back["claimed_at"] is None
    assert back["status_detail"] == q.STATUS_DETAIL_LEASE_CONTENDED
    assert _queued_path(tmp_path, 1).exists()
    assert not _claimed_path(tmp_path, 1).exists()

    # The rollback is not a free pass: the next claim charges its own attempt.
    again = q.claim_next(tmp_path, target_profile="bravo", lease_ok=True)
    assert again["delivery_id"] == _did(1) and again["attempts"] == 1

    # A second contention rolls that claim back too; once queued the call is a no-op.
    rolled_back = q.requeue_unstarted(tmp_path, _did(1))
    assert rolled_back["attempts"] == 0
    untouched = q.requeue_unstarted(tmp_path, _did(1))
    assert untouched["status"] == "queued" and untouched["attempts"] == 0


# ── D6: the refusal detail names the cap that fired ────────────────────────────

def test_queue_full_envelope_names_the_cap_that_fired():
    """D6: a per-sender refusal must not be reported as the per-profile cap."""
    base = {
        "delivery_id": _did(1),
        "idempotency_key": "peer-1",
        "target_profile": "bravo",
        "sender_profile": "alpha",
        "status": q.STATUS_FAILED,
        "reason": "queue_full",
        "created_at": time.time_ns(),
        "updated_at": time.time_ns(),
    }

    per_sender = q.build_envelope(
        {**base, "limit_kind": q.LIMIT_PER_SENDER, "limit": 8})
    assert per_sender["result"] == q.RESULT_FAILED
    assert per_sender["retryable"] is True
    assert "cap per_sender (8)" in per_sender["detail"]
    assert "per_profile" not in per_sender["detail"]

    per_profile = q.build_envelope(
        {**base, "limit_kind": q.LIMIT_PER_PROFILE, "limit": q.max_per_profile()})
    assert f"cap per_profile ({q.max_per_profile()})" in per_profile["detail"]

    # A row that lost the fired cap (an older record) must NOT be given the historical
    # per-profile reading: a specific value derived from absence is what sent the operator to
    # raise the wrong limit twice (t-37b8e0c562 b/c).
    legacy = q.build_envelope(base)
    assert q.CAP_UNKNOWN_LITERAL in legacy["detail"]
    assert "per_profile" not in legacy["detail"]

# --------------------------------------------------------------------------------------
# THE OBSERVATION AND THE STORE MUST BE THE SAME OBJECT (evidence from the live host,
# 2026-11-11): a refusal was read as "2 of 32 in flight" by pairing one store's settled count
# with another store's in-flight count. A count, a store and an instant travel together or the
# number is not falsifiable.
# --------------------------------------------------------------------------------------
def test_the_observation_carries_THE_INSTANT_it_was_taken(tmp_path):
    """Inflight moves; a count without a time cannot be reconciled later.

    Measured on the host: one store read `0 queued / 0 claimed` at 16:45Z and `queue 3 /
    claimed 1` hours later, with no refusal in between. Both readings are true, and only the
    instant tells a FALSE number from a STALE one.
    """
    for n in range(1, 33):
        _admit(tmp_path, n, sender=f"sender-{n}")
    before = q.time.time_ns()
    with pytest.raises(q.QueueFullError) as excinfo:
        _admit(tmp_path, 99, sender="sender-99")
    err = excinfo.value
    assert err.as_of_ns is not None and before <= err.as_of_ns <= q.time.time_ns()
    text = str(err)
    assert "as of " in text and text.rstrip().endswith("Z") is False  # instant sits mid-sentence
    stamp = text.split("as of ", 1)[1].split()[0].rstrip(";, )")
    assert stamp.endswith("Z") and len(stamp) == len("2026-11-11T16:45:40.940Z")
    assert stamp == q.iso_ns(err.as_of_ns), "the printed instant must be the stamped one"


def test_a_refusal_never_reports_ANOTHER_STORES_COUNT(tmp_path):
    """The pairing defect, pinned: the store named is the store counted, per target.

    Two homes, each saturated for a DIFFERENT target. A refusal measured in one may not carry
    the other's count or path, and a target that is empty in a home must not refuse because a
    different target is full in it -- that is how "2 of 32" was assembled from two objects.
    """
    home_a, home_b = tmp_path / "a", tmp_path / "b"
    home_a.mkdir(); home_b.mkdir()
    for n in range(1, 33):
        _admit(home_a, n, sender=f"a-{n}", target="alpha")
        _admit(home_b, n, sender=f"b-{n}", target="bravo")

    with pytest.raises(q.QueueFullError) as exc_a:
        q.check_capacity(home_a, target_profile="alpha", sender_profile="late")
    with pytest.raises(q.QueueFullError) as exc_b:
        q.check_capacity(home_b, target_profile="bravo", sender_profile="late")
    err_a, err_b = exc_a.value, exc_b.value

    assert err_a.store == str(q.delivery_root(home_a))
    assert err_b.store == str(q.delivery_root(home_b))
    assert err_a.measured == err_b.measured == 32
    assert str(q.delivery_root(home_b)) not in str(err_a)
    assert str(q.delivery_root(home_a)) not in str(err_b)

    # the pairing that produced the false reading: a full target elsewhere is NOT this target
    q.check_capacity(home_a, target_profile="bravo", sender_profile="late")   # 0 here: no raise
    assert q.queue_depth(home_a, target_profile="bravo") == 0
    assert q.queue_depth(home_a, target_profile="alpha") == 32


def test_the_gateway_persists_the_whole_observation_not_just_the_cap():
    """The durable row is what a later reader has; the exception text dies with the process."""
    err = q.QueueFullError(
        "bravo", limit_kind=q.LIMIT_PER_PROFILE, limit=32,
        producer="tools.bot_delivery_queue:check_capacity",
        measured=31, store="/tmp/home/runtime/bot_delivery", as_of_ns=1794415539568475000,
    )
    evidence = q.queue_full_evidence(err)
    assert evidence == {
        "limit_kind": q.LIMIT_PER_PROFILE,
        "limit": 32,
        "producer": "tools.bot_delivery_queue:check_capacity",
        "measured": 31,
        "store": "/tmp/home/runtime/bot_delivery",
        "as_of_ns": 1794415539568475000,
    }


def test_a_bare_error_carries_no_invented_evidence():
    """A gate that measured nothing says so; no field is filled in with a plausible default."""
    err = q.QueueFullError("bravo")
    assert err.measured is None and err.store is None and err.as_of_ns is None
    assert "measured" not in str(err) and "as of" not in str(err)
