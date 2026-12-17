"""Durable receiver-side delivery queue for peer sends (spec §2).

A busy target's peer DM is *accepted* and queued here (``result: "receipt"``);
the **receiver** -- never the sender -- waits for a free turn slot and retries
with backoff. Nothing in this module blocks a sender for more than
``receipt_after_seconds``.

Storage mirrors the atomic-write / rename-claim idiom of
``tools.bot_live_delivery``: a per-home ``_FileLock`` plus
``tempfile`` + ``fsync`` + ``os.replace`` writes, so a crash can never strand a
half-written record.

Layout (``<home>/runtime/bot_delivery``)::

    queue/<delivery_id>.json      status queued | running
    claimed/<delivery_id>.json    atomically renamed here before the turn
    settled/<delivery_id>.json    immutable audit trail

Record lifecycle is ENUM B (7 values); the sender-visible result is ENUM A
(5 values). ``attempts`` counts turn executions only -- a contended lease
increments ``reoffer_count`` instead, so contention never consumes an attempt.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import random
import re
import tempfile
import time
import uuid
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Iterator

from hermes_cli.active_sessions import _FileLock
from tools.bot_delivery_lease import (
    recover_unstarted_claim as _recover_unstarted_claim,
    settle_ambiguous_lease as _settle_ambiguous_lease,
    settle_lost_lease as _settle_lost_lease,
)

logger = logging.getLogger(__name__)

DELIVERY_DIR_NAME = "bot_delivery"
QUEUE_DIR = "queue"
CLAIMED_DIR = "claimed"
SETTLED_DIR = "settled"

# --- ENUM B: durable record lifecycle (7 values, no "target_busy").
STATUS_QUEUED = "queued"
#: A record whose refusal was RETRYABLE waits here, in the queue DIRECTORY but not in the
#: queued STATE: every consumer selects on status, so a deferred record cannot be offered
#: early by any consumer -- ours, the Desktop's, or one written next year by someone who never
#: read the card (platform-stl's ruling on t-76be5e4334). ``not_before_ns`` carries the instant
#: it becomes eligible again; :func:`promote_deferred` is the only writer of the transition.
STATUS_DEFERRED = "deferred"
STATUS_RUNNING = "running"
STATUS_DELIVERED = "delivered"
STATUS_FAILED = "failed"
STATUS_EXPIRED = "expired"
STATUS_CANCELLED = "cancelled"
STATUS_AMBIGUOUS = "ambiguous"

STATUSES = (
    STATUS_QUEUED,
    STATUS_DEFERRED,
    STATUS_RUNNING,
    STATUS_DELIVERED,
    STATUS_FAILED,
    STATUS_EXPIRED,
    STATUS_CANCELLED,
    STATUS_AMBIGUOUS,
)

TERMINAL_STATUSES = frozenset(
    {
        STATUS_DELIVERED,
        STATUS_FAILED,
        STATUS_EXPIRED,
        STATUS_CANCELLED,
        STATUS_AMBIGUOUS,
    }
)

# --- ENUM A: sender-visible result (5 values).
RESULT_DELIVERED = "delivered"
RESULT_RECEIPT = "receipt"
RESULT_FAILED = "failed"
RESULT_REFUSED = "refused"
RESULT_UNKNOWN = "unknown"

RESULTS = (
    RESULT_DELIVERED,
    RESULT_RECEIPT,
    RESULT_FAILED,
    RESULT_REFUSED,
    RESULT_UNKNOWN,
)

OBJECT_NAME = "hermes.peer.send_result"

#: Envelope field order (§1.2/§1.3) -- exactly 24 fields, ``object`` first.
#: ``holder`` (the call-time holder observation, §2) is appended LAST so every field
#: before it keeps its index and "no field order, no extras" stays true by construction.
ENVELOPE_FIELDS = (
    "object",
    "result",
    "status",
    "status_detail",
    "send_id",
    "delivery_id",
    "idempotency_key",
    "replayed",
    "peer",
    "profile",
    "session_id",
    "queue_position",
    "attempts",
    "queued_seconds",
    "waited_seconds",
    "busy",
    "retryable",
    "retry_after_seconds",
    "reply",
    "error",
    "reason",
    "detail",
    "at",
    "holder",
)

#: Durable queue-record field order (§2.3) -- exactly 20 fields.
RECORD_FIELDS = (
    "delivery_id",
    "idempotency_key",
    "fingerprint",
    "sender_profile",
    "target_profile",
    "target_session_id",
    "message",
    "status",
    "status_detail",
    "attempts",
    "reoffer_count",
    "queue_position",
    "created_at",
    "updated_at",
    "claimed_at",
    "attempts_log",
    "reply",
    "error",
    "reason",
    "sequence",
)

# --- exact user-facing strings (§3.4); asserted verbatim by the tests.
DETAIL_RECEIPT = "accepted and queued — do NOT resend; receipt is retained"
#: The acceptance notice for a delivery queued behind a full AGENT-WORK cap (t_376b3fbd):
#: names the cause, so the sender does not read a saturated gateway as a busy target.
DETAIL_ADMISSION_CAP = (
    "accepted and queued — the gateway's agent-work concurrency cap is full; "
    "the turn runs when a slot frees. Do NOT resend; receipt is retained"
)
DETAIL_HELD_LIVE = (
    "Delivery remains pending or its outcome is unknown. "
    "Do not resend; receipt is retained."
)
STATUS_DETAIL_TARGET_BUSY = "target_busy: turn slot held by another turn; delivery queued"
STATUS_DETAIL_LIVE_OWNER = "live_owner_present"
STATUS_DETAIL_LEASE_CONTENDED = "lease_contended"
#: A claim recovered as a LOST LEASE and dead-lettered: the turn that took the claim
#: never ended it, ``2 x`` the queue TTL has passed with no live process holding the
#: seat, and by then the record's own delivery deadline is gone too -- so it is
#: settled ``failed`` and its sender told. This is the LACK-OF-EVIDENCE arm now: a
#: claim that provably never started a turn is re-offered instead (ruling A3).
STATUS_DETAIL_LEASE_DEAD_LETTER = (
    "lease_lost: the claim outlived 2x the queue TTL with no live holder; not delivered"
)
STATUS_DETAIL_QUEUE_FULL = "queue_full"
#: A queued delivery whose target slot is FREE -- a different cause from
#: TARGET_BUSY, and the one a receipt must not misreport (VERIFICATION D2).
STATUS_DETAIL_BACKLOG = (
    "target_free: turn slot free, delivery queued behind earlier deliveries"
)
#: A delivery ACCEPTED while the gateway's AGENT-WORK cap is full (t_376b3fbd): the turn
#: waits for a concurrency slot, not for another turn to release the (free) target slot.
#: A third cause, distinct from both TARGET_BUSY and BACKLOG: the receipt must not claim
#: either, and the record is finished by the drainer, not by a resend.
STATUS_DETAIL_ADMISSION_CAP = (
    "admission_cap: gateway agent-work concurrency cap reached; "
    "delivery queued for the drainer"
)
#: An orphaned claim that PROVABLY never started a turn was re-offered (A3). It is a
#: live queued record, not a failure: the sender's receipt is still true, so it files
#: no notice and the reader is told exactly once, on the attempt that closed.
STATUS_DETAIL_RECOVERED = (
    "recovered: the earlier claim was orphaned before any turn started; re-offered once"
)
#: A lost lease whose turn DID start: the payload may have been read, so the honest
#: terminal state is the ``ambiguous`` one the sender replay path already consumes (A5).
STATUS_DETAIL_AMBIGUOUS_LEASE = (
    "lease_lost: the turn started and never settled; the payload MAY have been "
    "read — outcome unknown"
)

#: Which cap :func:`check_capacity`/:func:`admit` refused on (VERIFICATION D6).
LIMIT_PER_PROFILE = "per_profile"
LIMIT_PER_SENDER = "per_sender"

#: The version a queue_full refusal row declares in its own ``schema`` key (t-37b8e0c562 a).
#: v1 is EVERY row written before this change: it carries no ``limit_kind``, so the cap that
#: refused it is unrecoverable and no reader may re-derive one -- the census counts those rows
#: as the pre-fix window and the envelope names them ``cap unknown``.
REFUSAL_SCHEMA_V2 = "bot_delivery/refusal/2"

#: The kinds an ENVELOPE may name. Exactly these two: a refusal that names any other budget
#: (the admission FIFO classes ``automation_fifo``/``interactive_fifo``, which a session budget
#: caps, not a delivery cap) is recorded under ``limit_class`` and renders ``cap unknown`` --
#: naming it a delivery cap would send the operator to raise the wrong limit, twice.
RENDERABLE_LIMIT_KINDS = (LIMIT_PER_PROFILE, LIMIT_PER_SENDER)

#: The three literals the queue_full envelope may print, and nothing else (t-37b8e0c562 b).
#: The third says what is TRUE of the row: no ``limit_kind`` was persisted when it was written.
CAP_UNKNOWN_LITERAL = "cap unknown (field not persisted at write)"

#: The census's name for a queue_full row that persisted NO kind at all -- i.e. every v1 row,
#: and any v2 row whose writer named neither a delivery cap nor a class.
REFUSAL_SCHEMA_V1_UNKINDED = "unrecorded"

REASON_QUEUED_EXPIRED = "queued_expired"
#: A claim whose lease ran out: the turn it was taken for never
#: settled it and no live process holds the seat. Terminal only where the claim's own
#: evidence cannot clear it -- a claim that provably never started a turn is re-offered
#: once under a different detail (ruling A3); one whose turn started, or one that carries
#: no evidence at all, is dead-lettered under this reason.
REASON_LEASE_LOST = "lease_lost"

#: An over-age record whose expiry found it NEVER OFFERED to a turn (no attempt ever
#: recorded the start of a turn -- see :func:`never_started_a_turn`).
#: t_43f11055 (b): such a record was dead-lettered by the expiry gate while the DRAIN
#: gate was deferring it -- 112 of the fleet's 116 expired records carry attempts=0.
#: Calling that ``queued_expired`` blames the lane's queue for the drain's own
#: deferral; this reason is the fact the strand census counts, and the one an expiry
#: files no notice for (c), so an unoffered expiry can never feed a notice back into
#: the same busy spool.
REASON_NEVER_OFFERED = "never_offered"
#: A retryable refusal (``queue_full`` / ``runtime_offline``) whose retry budget is spent. The
#: record settles ``failed`` with this reason and the sender is told once, by a bounce written
#: straight into its settled store (never re-queued: t-76be5e4334 ruling c).
REASON_REFUSED_EXHAUSTED = "refused_exhausted"

#: `retryable(envelope)` is derived from the *envelope reason* only. It is
#: unrelated to ``retry_action()`` (agent auto-retry) -- never derive one from
#: the other.
RETRYABLE_REASONS = frozenset({"queue_full", "runtime_offline"})

QUEUE_FULL_RETRY_AFTER_SECONDS = 60.0
#: The retry budget of a retryable refusal, and the shape of its backoff (ruling on
#: t-76be5e4334). ``not_before = now + min(60 * 2**reoffer_count, 900)``: a FLAT 60 s against a
#: saturated drainer is a spin at one revolution per minute against a queue that is still full --
#: the delay's job is to REDUCE LOAD so the drainer catches up, and only growth does that. After
#: ``MAX_REOFFER`` attempts the refusal is terminal and the sender is told, once, by a bounce.
DEFERRAL_CAP_SECONDS = 900.0
MAX_REOFFER = 5


def deferral_delay_seconds(reoffer_count: int) -> float:
    """The delay before the next offer: 60 s, doubling per re-offer, capped at 900 s."""
    count = max(0, int(reoffer_count))
    return min(QUEUE_FULL_RETRY_AFTER_SECONDS * float(2 ** min(count, 16)), DEFERRAL_CAP_SECONDS)

_DELIVERY_ID_RE = re.compile(r"[0-9a-f]{32,64}")

#: Spec §2.4 defaults. Read live from ``bot_mode`` config via :func:`_cfg`.
_DEFAULTS: dict[str, float] = {
    "receipt_after_seconds": 15,
    "delivery_queue_ttl_seconds": 1800,
    "delivery_queue_max_per_profile": 32,
    "delivery_queue_max_per_sender": 8,
    "delivery_retry_base_seconds": 2,
    "delivery_sweep_seconds": 30,
    "delivery_max_turn_attempts": 3,
    "delivery_probe_base_seconds": 0.5,
    "delivery_probe_max_seconds": 2.0,
    "delivery_probe_jitter": 0.2,
    "lease_probe_seconds": 2,
    "dedup_window_seconds": 900,
}


# --------------------------------------------------------------------------
# config
# --------------------------------------------------------------------------
def _cfg(key: str, *, loader: str = "load_config_readonly") -> Any:
    """Read one ``bot_mode`` setting, falling back to the spec default."""
    value = None
    try:  # pragma: no cover - exercised through the accessors
        import hermes_cli.config as _config

        getter = getattr(_config, loader, None) or _config.load_config
        cfg = getter() or {}
        value = (cfg.get("bot_mode") or {}).get(key)
    except Exception:
        value = None
    if value is None:
        return _DEFAULTS[key]
    return value


def receipt_after_seconds() -> float:
    return float(_cfg("receipt_after_seconds"))


def queue_ttl_seconds() -> float:
    return float(_cfg("delivery_queue_ttl_seconds"))


#: The ACTIONABLE window for settled ``expired`` records (card t_330bee02, platform-stl
#: ruling 2026-11-14). ``expired`` is a settled TERMINAL status: the record is closed,
#: nothing can drain it and no retention sweep removes it, so counting the total made
#: ``stranded`` monotonic by construction -- the count could never return to zero, which
#: made recovery unreachable and the recurrence guard one-shot. Only an expiry whose
#: TERMINAL WRITE falls inside this window is an actionable strand; everything older is
#: HISTORY: still counted in ``expired``, printed beside the window, and never added to
#: ``stranded``.
EXPIRE_WINDOW_SECONDS = 86400


def expire_window_seconds() -> float:
    """The expire window in seconds: ``HERMES_STRAND_EXPIRE_WINDOW_SECONDS`` or 24 h.

    Read at call time so the meter can be re-measured with a different window without
    re-importing the module, and so the window every printed number names is the one
    that produced it. A malformed or negative override falls back to the default: a
    broken knob must never be able to silence the meter.
    """
    raw = os.environ.get("HERMES_STRAND_EXPIRE_WINDOW_SECONDS")
    if raw is None or not str(raw).strip():
        return float(EXPIRE_WINDOW_SECONDS)
    try:
        value = float(str(raw).strip())
    except (TypeError, ValueError):
        return float(EXPIRE_WINDOW_SECONDS)
    return value if value >= 0 else float(EXPIRE_WINDOW_SECONDS)


def max_per_profile() -> int:
    return int(_cfg("delivery_queue_max_per_profile"))


def max_per_sender() -> int:
    return int(_cfg("delivery_queue_max_per_sender"))


def max_turn_attempts() -> int:
    return int(_cfg("delivery_max_turn_attempts"))


def sweep_seconds() -> float:
    return float(_cfg("delivery_sweep_seconds"))


def retry_base_seconds() -> float:
    return float(_cfg("delivery_retry_base_seconds"))


def lease_probe_seconds() -> float:
    return float(_cfg("lease_probe_seconds"))


# --------------------------------------------------------------------------
# backoff curves (§2.6)
# --------------------------------------------------------------------------
def probe_delay(n: int, *, rng: Any = random) -> float:
    """Lease-probe loop delay: ``uniform(0.8, 1.2) * min(2.0, 0.5 * 2**n)``."""
    base = float(_cfg("delivery_probe_base_seconds"))
    cap = float(_cfg("delivery_probe_max_seconds"))
    jitter = float(_cfg("delivery_probe_jitter"))
    return rng.uniform(1.0 - jitter, 1.0 + jitter) * min(cap, base * (2 ** n))


def drainer_delay(n: int, *, rng: Any = random) -> float:
    """Queue-drain loop delay: ``uniform(0.5, 1.0) * min(30, 2 * 2**n)``."""
    base = float(_cfg("delivery_retry_base_seconds"))
    cap = float(_cfg("delivery_sweep_seconds"))
    return rng.uniform(0.5, 1.0) * min(cap, base * (2 ** n))


# --------------------------------------------------------------------------
# observed turn-slot state (spec 3.1; VERIFICATION D2/D7)
# --------------------------------------------------------------------------
def _log(event: str, record: dict[str, Any] | None = None, **fields: Any) -> None:
    """One log line per delivery decision.

    The drain is a background path: without these, production has no way to
    tell an accepted-but-waiting delivery from a dropped one (VERIFICATION D5).
    """
    parts = []
    if record is not None:
        parts.append(f"delivery_id={record.get('delivery_id')}")
        for key_ in ("status", "target_profile", "sender_profile"):
            if record.get(key_):
                parts.append(f"{key_}={record.get(key_)}")
    parts.extend(f"{key_}={value}" for key_, value in sorted(fields.items()))
    logger.info("bot_delivery %s %s", event, " ".join(parts))


def busy_from_detail(record: dict[str, Any]) -> bool:
    """Whether the record's own ``status_detail`` says the slot is held.

    Deriving ``busy`` from the same field the envelope prints is what stops a
    replayed envelope from contradicting its own cause (VERIFICATION D7).

    A live-owner hold is a HELD slot too (P12): the target's Bot Chat is owned by
    another surface, so the receipt for it must report ``busy: true`` — exactly as
    the target_busy receipt does (VERIFICATION D2).
    """
    return record.get("status_detail") in (STATUS_DETAIL_TARGET_BUSY, STATUS_DETAIL_LIVE_OWNER)


def slot_held(home: str | os.PathLike[str], profile: str,
              session: str | None = None) -> bool:
    """Whether the ``(profile, session)`` turn slot is currently held by another turn.

    The lock is the durable relay lock, so this sees a holder that is not a
    queue consumer at all -- a desktop or card session mid-turn holds the same
    slot. Imported lazily because :mod:`tools.bot_relay` imports this module.
    Never raises: an unreadable lock reads as free (a probe failure must not
    expire a delivery, and it cannot authorise a claim either).

    ``session`` is the transcript the delivery is bound for — a queued DM always
    targets the profile's Bot Chat — so the probe asks about THAT transcript, not
    the whole seat (``t_47082c1d``).
    """
    try:
        from tools.bot_mode_probe import _hermes_root
        from tools.bot_relay import BOT_CHAT_SESSION_KEY, TurnBusyError, acquire_delivery_turn_lock

        key = BOT_CHAT_SESSION_KEY if session is None else session
        try:
            with acquire_delivery_turn_lock(_hermes_root(Path(home)), profile, key):
                return False
        except TurnBusyError:
            return True
    except Exception:  # pragma: no cover - defensive
        return False


def observed_detail(home: str | os.PathLike[str], profile: str) -> str:
    """The honest ``status_detail`` for a queued delivery, observed now."""
    if slot_held(home, profile):
        return STATUS_DETAIL_TARGET_BUSY
    return STATUS_DETAIL_BACKLOG


# --------------------------------------------------------------------------
# the AGENT-WORK cap, as expiry must see it (t_43f11055 a)
# --------------------------------------------------------------------------
#: The drain defers on the agent-work cap (the same gate the 429 asks) and on a held
#: slot; expiry used to ask ONLY the slot. So while the cap was full the drain offered
#: nothing, queue age kept accruing, and the same tick's expiry dead-lettered records
#: with ``attempts=0`` -- 112 live records, the fleet's whole expired set.
#:
#: The cap is process state (in-flight turns), so the process that owns it registers a
#: probe here ONCE; every expiry caller -- the 30s gateway sweep AND the hourly chore --
#: then asks the same gate the drain asks instead of a per-caller guess.
_AGENT_CAP_PROBE: Any = None


def register_agent_cap_probe(probe: Any) -> None:
    """Register (or clear, with ``None``) this process's view of the agent-work cap."""
    global _AGENT_CAP_PROBE
    _AGENT_CAP_PROBE = probe


def agent_cap_has_room(probe: Any = None) -> bool:
    """Whether the AGENT-WORK cap allows one more turn to START.

    ``None`` (no probe registered and none handed in) is UNKNOWN, and unknown is not
    full: a CLI or a test has no view of the cap and must not be handed a fleet-wide
    "full" it cannot measure. Only the process that owns the cap can answer, and it
    registers :func:`register_agent_cap_probe`. Never raises -- an unreadable cap
    must not dead-letter a record, exactly as an unreadable lock reads as free.
    """
    fn = _AGENT_CAP_PROBE if probe is None else probe
    if not callable(fn):
        return True
    try:
        return bool(fn())
    except Exception:  # a probe failure is not an expiry verdict
        return True


# --------------------------------------------------------------------------
# the claim LEASE
# --------------------------------------------------------------------------
#: A claim is a lease with an EXPIRY: ``2 x`` the queue TTL. Past it, with no live
#: holder naming the seat, the claim is unauthorised -- the freeze it bought is void
#: (``queued_seconds``), the census counts it as ``claimed_stuck``, and the sweep
#: recovers it. WHAT IT DID then decides (ruling A2): a claim that provably never started
#: a turn is re-offered once; one whose turn started settles ``ambiguous``; one with no
#: evidence at all is dead-lettered and its sender told. A provably DEAD claimer (A8)
#: makes the lease lost at once instead of after the full hour. Not a config key: the
#: ruling derives it from the TTL so the two can never drift apart.
LEASE_TTL_MULTIPLIER = 2.0

#: The attempt-entry EVIDENCE VERSION (ruling A1). An entry written by this code carries
#: ``marker: 2``; an entry without it is a LEGACY claim -- no evidence of anything, and it
#: keeps the shipped lost-lease treatment unchanged (:data:`LEGACY_CLAIM`).
CLAIM_MARKER_VERSION = 2

#: The three cases of a lost lease (ruling A2). The lease PREDICATE (``lease_lost``) is
#: unchanged and answers "is this claim unauthorised?"; ``lost_lease_kind`` answers the
#: separate question "what did that claim actually do?", which decides the outcome.
CLAIM_NEVER_STARTED = "claim_never_started"
TURN_STARTED_UNKNOWN = "turn_started_unknown"
LEGACY_CLAIM = "legacy_claim"

#: How old a never-started claim may be and still be worth re-offering (ruling A7).
#: Derived from the TTL like the lease itself -- never a config key -- so the two cannot
#: drift and no knob can be set to resurrect arbitrarily old peer work.
RECOVERY_MAX_AGE_MULTIPLIER = 4.0


def lease_expiry_seconds() -> float:
    """A claim's own expiry: ``LEASE_TTL_MULTIPLIER x`` the queue TTL (3600s at 1800s)."""
    return LEASE_TTL_MULTIPLIER * queue_ttl_seconds()


def recovery_max_age_seconds() -> float:
    """The oldest never-started claim still worth re-offering: ``4 x`` the TTL (7200s)."""
    return RECOVERY_MAX_AGE_MULTIPLIER * queue_ttl_seconds()


def claim_age_seconds(record: dict[str, Any], *, now_ns: int | None = None) -> float | None:
    """Seconds since the claim was taken; ``None`` when the record carries no claim.

    ``claimed_at`` is the written fact; an older/spooled record without it falls back
    to the open attempt's ``started_at``, which is the same moment by construction.
    """
    moments = time.time_ns() if now_ns is None else int(now_ns)
    claimed = record.get("claimed_at")
    if not claimed:
        entry = _open_attempt(record) or {}
        claimed = entry.get("started_at")
    try:
        started = int(claimed or 0)
    except (TypeError, ValueError):
        return None
    if started <= 0:
        return None
    return max(0.0, (moments - started) / 1e9)


def lease_holder(home: str | os.PathLike[str], profile: str,
                 session: str | None = None) -> dict[str, Any] | None:
    """The holder record naming the process that took ``profile``'s turn, or ``None``.

    The SAME observation the re-offer path already makes (``bot_relay``
    ``read_turn_lock_holder``): the lockfile's own record, with its pid liveness
    PROBED, never trusted. Imported lazily because :mod:`tools.bot_relay` imports this
    module, and never raising: an unreadable lockfile is "nobody named", not an error.
    ``session`` defaults to the Bot Chat transcript this queue delivers into (``t_47082c1d``).
    """
    try:
        from tools.bot_mode_probe import _hermes_root
        from tools.bot_relay import BOT_CHAT_SESSION_KEY, read_turn_lock_holder

        return read_turn_lock_holder(_hermes_root(Path(home)), profile,
                                     BOT_CHAT_SESSION_KEY if session is None else session)
    except Exception:  # pragma: no cover - defensive
        return None


def lease_holder_alive(home: str | os.PathLike[str], profile: str) -> bool:
    """Whether a LIVE process is named as the seat's turn holder.

    Only an explicit ``alive: true`` counts. An absent, torn or pid-less record names
    nobody, and an unprobeable pid is not evidence of a turn: none of them defends a
    claim, so the lease rule treats all of them as "no live holder". That direction is
    deliberate -- a stuck record is the defect this exists to end, while a genuinely
    running turn publishes its own holder record.
    """
    holder = lease_holder(home, profile)
    return bool(holder) and holder.get("alive") is True


def _claimer_alive(entry: dict[str, Any]) -> bool | None:
    """Whether the pid that took ``entry``'s claim is still running: True/False/None.

    ``None`` (unknown -- no pid, a torn value, an OS that refuses the probe) is NOT
    evidence of a dead claimer: it falls back to the lease rule exactly as before, so a
    recycled pid costs latency and can never buy a wrong recovery (ruling A8). Imported
    lazily because :mod:`tools.bot_relay` imports this module at module level.
    """
    try:
        from tools.bot_relay import _pid_alive

        return _pid_alive(entry.get("pid"))
    except (ImportError, OSError, TypeError, ValueError):  # pragma: no cover - unknown, not dead
        return None


def lease_lost(record: dict[str, Any], *, home: str | os.PathLike[str],
               now_ns: int | None = None) -> bool:
    """Whether an open attempt is an UNAUTHORISED claim (a lost lease).

    All of these must hold: the record is not terminal, it carries an attempt with no
    ``ended_at`` (a claim nobody closed), that claim is past
    :func:`lease_probe_seconds` (never race a fresh claim) and no live process holds the
    target's turn, and EITHER the claim is older than :func:`lease_expiry_seconds` (the
    fallback rule) OR the pid that took it is provably dead (the guardrail, ruling A8 --
    an unclean gateway exit is repaired on the next 30s tick, not after 60 minutes).

    A live holder keeps the record exactly as it is, however old (ruling (c)); an attempt
    under the probe window is never touched either. A claimer pid that cannot be probed
    (``None``) falls back to the lease rule.
    """
    if record.get("status") in TERMINAL_STATUSES:
        return False
    entry = _open_attempt(record)
    if entry is None:
        return False
    age = claim_age_seconds(record, now_ns=now_ns)
    if age is None or age < lease_probe_seconds():
        return False
    if not (age > lease_expiry_seconds() or _claimer_alive(entry) is False):
        return False
    return not lease_holder_alive(home, record.get("target_profile") or "")


def recovery_replays(record: dict[str, Any]) -> int:
    """Attempts closed as :data:`CLAIM_NEVER_STARTED`: recoveries this delivery has spent.

    The replay budget is DERIVED from recovery events, never from ``reoffer_count`` --
    that counter also carries lease contention (measured: 9 of 20 live lost-lease records
    sat at 12..216), so reading the budget off it would refuse the one replay to exactly
    the records that need it (ruling A4/F2).
    """
    return sum(
        1
        for entry in (record.get("attempts_log") or [])
        if entry.get("reason") == CLAIM_NEVER_STARTED
    )


def never_started_a_turn(record: dict[str, Any]) -> bool:
    """Whether NO attempt on this record ever recorded the start of a turn.

    Replaces the ``attempts <= 0`` proxy in :func:`expiry_classification` (ruling A6): a
    claim that was recovered before it started a turn and then expired was still never
    read, and ``attempts`` alone cannot say that. ``attempts == 0`` is the no-attempt case
    of this predicate, so every existing reading is preserved.
    """
    return not any(
        entry.get("turn_started_at") for entry in (record.get("attempts_log") or [])
    )


def lost_lease_kind(record: dict[str, Any], *, home: str | os.PathLike[str],
                    now_ns: int | None = None) -> str | None:
    """Which CASE a lost lease is, or ``None`` when it is not a lost lease at all.

    * :data:`LEGACY_CLAIM` -- an entry with no ``marker`` (written before this change),
      a never-started claim whose replay budget is spent (a second orphan is not a
      recovery, it is evidence the lane's drain keeps dying with this record in hand),
      or a never-started claim older than :func:`recovery_max_age_seconds`. Today's
      terminal treatment, unchanged.
    * :data:`CLAIM_NEVER_STARTED` -- marker present, ``turn_started_at`` absent, budget
      available, within the age bound: the payload provably never reached a turn, so it
      is re-offered once (:func:`_recover_unstarted_claim`).
    * :data:`TURN_STARTED_UNKNOWN` -- marker present AND ``turn_started_at`` set: the turn
      began, so the payload may have been read; terminal ``ambiguous``
      (:func:`_settle_ambiguous_lease`).
    """
    if not lease_lost(record, home=home, now_ns=now_ns):
        return None
    entry = _open_attempt(record) or {}
    if entry.get("marker") != CLAIM_MARKER_VERSION:
        return LEGACY_CLAIM
    if entry.get("turn_started_at"):
        return TURN_STARTED_UNKNOWN
    if recovery_replays(record) >= 1:
        return LEGACY_CLAIM
    age = claim_age_seconds(record, now_ns=now_ns)
    if age is None or age > recovery_max_age_seconds():
        return LEGACY_CLAIM
    return CLAIM_NEVER_STARTED


# --------------------------------------------------------------------------
# user-facing strings
# --------------------------------------------------------------------------
def expired_detail(ttl_seconds: float | None = None) -> str:
    ttl = queue_ttl_seconds() if ttl_seconds is None else ttl_seconds
    return f"queued {int(ttl)}s without a free turn slot; not delivered"


def never_offered_detail(ttl_seconds: float | None = None) -> str:
    """The honest detail for an expiry that found the record never offered to a turn."""
    ttl = queue_ttl_seconds() if ttl_seconds is None else ttl_seconds
    return (
        f"queued {int(ttl)}s and expired without ever being offered to a turn; "
        f"the drain never offered it"
    )


def expiry_classification(
    record: dict[str, Any], ttl_seconds: float | None = None
) -> tuple[str, str]:
    """The ONE classifier for an over-age record: ``(reason, status_detail)``.

    Both expiry paths ask this -- :func:`mark_expired` and the sweep -- so a record
    that was accepted and never OFFERED to a turn is ``never_offered`` on either path,
    never ``queued_expired`` (t_43f11055 b). "Offered" is the record's own evidence
    (:func:`never_started_a_turn`), not the ``attempts`` counter: a claim that was
    recovered before it started a turn charged an attempt and was still never read.
    """
    if never_started_a_turn(record):
        return REASON_NEVER_OFFERED, never_offered_detail(ttl_seconds)
    return REASON_QUEUED_EXPIRED, expired_detail(ttl_seconds)


def queue_full_evidence(exc: "QueueFullError") -> dict[str, Any]:
    """The OBSERVATION a ``queue_full`` refusal was measured with, ready to PERSIST.

    A bare ``queue_full`` is not reversible: two gates emit it (the sender-side queue and the
    receiver's admission path), a count means nothing without the store it was taken from, and
    the store means nothing without the instant. Measured 2026-11-11 on this host: one store read
    ``0 queued / 0 claimed`` at 16:45Z and ``queue 3 / claimed 1`` hours later with no refusal in
    between -- so a count and a store can be paired from different objects, and can be right and
    still unreconcilable when the instant is missing.

    Lives HERE, beside the exception, because the shape is the queue's own vocabulary: the
    gateway persists it and a notification/census reader reconstructs it, and three copies of
    these five field names would be the vocabulary defect this module already fought.
    """
    return {
        "limit_kind": getattr(exc, "limit_kind", None),
        "limit": getattr(exc, "limit", None),
        "producer": getattr(exc, "producer", None),
        "measured": getattr(exc, "measured", None),
        "store": getattr(exc, "store", None),
        "as_of_ns": getattr(exc, "as_of_ns", None),
    }


def iso_ns(ns: int | float) -> str:
    """UTC ISO-8601 to the millisecond from a nanosecond stamp (no tz database needed)."""
    seconds, frac = divmod(int(ns), 1_000_000_000)
    return time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(seconds)) + ".%03dZ" % (frac // 1_000_000)


def queue_full_cap_literal(record: dict[str, Any] | None = None, *,
                           limit_kind: str | None = None,
                           limit: int | None = None) -> str:
    """The ONE cap phrase a queue_full surface may print (t-37b8e0c562 b).

    Exactly three literals, and none is derived from ABSENCE:

      * ``cap per_profile (<n>)``  — the record persisted ``limit_kind = per_profile``
      * ``cap per_sender (<n>)``   — the record persisted ``limit_kind = per_sender``
      * ``cap unknown (field not persisted at write)`` — it persisted no ``limit_kind``

    An old row carries no kind, and defaulting it to ``per_profile`` is the defect this
    replaces: a specific value is worse than "unknown" because it is actionable, and it sent
    the operator to raise the wrong limit. A row whose refusal names a NON-delivery budget
    (the admission FIFO classes) is ``cap unknown`` too, by design: that budget is not the
    per-profile or per-sender delivery cap, and naming it as one would misdirect the same way.
    ``limit`` is the cap VALUE: taken from the record when it persisted one, else the live
    configured cap for that kind -- the kind itself is never inferred.
    """
    source = record or {}
    kind = limit_kind if limit_kind is not None else source.get("limit_kind")
    kind = "" if kind is None else str(kind).strip()
    value = limit if limit is not None else source.get("limit")
    if kind == LIMIT_PER_PROFILE:
        cap = max_per_profile() if value is None else int(value)
        return f"cap per_profile ({cap})"
    if kind == LIMIT_PER_SENDER:
        cap = max_per_sender() if value is None else int(value)
        return f"cap per_sender ({cap})"
    return CAP_UNKNOWN_LITERAL


def queue_full_detail(
    per_profile: int | None = None,
    retry_after: float | None = None,
    *,
    limit_kind: str | None = None,
    limit: int | None = None,
    producer: str | None = None,
    measured: int | None = None,
    store: str | None = None,
    as_of_ns: int | None = None,
) -> str:
    """Name the cap that actually refused the send (VERIFICATION D6), and WHO measured it.

    A send refused by the per-sender cap was previously reported as
    ``queue full (32 per profile)`` -- an operator would raise the wrong limit. The KIND now
    has no default either: a caller that does not know it renders the ``cap unknown`` literal
    rather than the historical per-profile one (t-37b8e0c562 b).

    The producer half answers a second, worse confusion (t-472882212f): ``queue_full`` is emitted by
    more than one gate, and a bare "queue full" is read as "this sender queue is full" even when the
    gate that refused is the receiver's admission path and this queue is empty. So when the refusal
    knows them, it carries the producer (``module:function``), the MEASURED count against the cap,
    and the store path it was measured in -- a reader can then tell "measured 31/32 here" from
    "something else said a word containing full".
    """
    if limit is None and per_profile is not None and limit_kind == LIMIT_PER_PROFILE:
        limit = int(per_profile)
    cap = queue_full_cap_literal(limit_kind=limit_kind, limit=limit)
    after = QUEUE_FULL_RETRY_AFTER_SECONDS if retry_after is None else retry_after
    if limit is None and per_profile is not None and limit_kind == LIMIT_PER_PROFILE:
        limit = int(per_profile)
    cap = queue_full_cap_literal(limit_kind=limit_kind, limit=limit)
    after = QUEUE_FULL_RETRY_AFTER_SECONDS if retry_after is None else retry_after
    evidence = ""
    if (producer is not None or measured is not None or store is not None
            or as_of_ns is not None):
        parts = []
        if measured is not None:
            if limit is not None:
                parts.append(f"measured {int(measured)}/{int(limit)}")
            else:
                parts.append(f"measured {int(measured)}")
        else:
            parts.append(cap)
        if producer is not None:
            parts.append(f"at {producer}")
        if store is not None:
            parts.append(f"in {store}")
        # A COUNT WITHOUT AN INSTANT CANNOT BE RECONCILED WITH A STORE. In-flight records move
        # minute to minute (measured 2026-11-11: one host store read `0 queued / 0 claimed` at
        # 16:45Z and `queue 3 / claimed 1` hours later, with no refusal in between), so "measured
        # 0/32 in <store>" and the same store reading 32 later are not a contradiction -- they are
        # two instants. The observation therefore carries WHEN it was taken, in UTC, to the
        # millisecond: a reader can then tell a false number from a stale one.
        if as_of_ns is not None:
            parts.append(f"as of {iso_ns(as_of_ns)}")
        evidence = "; " + " ".join(parts)
    return (
        f"queue full ({cap}{evidence}); no reservation was taken — "
        f"safe to retry with the same idempotency_key after {int(after)}s"
    )


def unknown_detail(idempotency_key: str | None = None) -> str:
    key = idempotency_key or "<idempotency_key>"
    return f"outcome unknown; a resend must reuse idempotency_key {key}"


def build_notification_text(record: dict[str, Any]) -> str:
    """Held-delivery notice for the target's live session (§3.5)."""
    if record.get("status_detail") == STATUS_DETAIL_LIVE_OWNER:
        return DETAIL_HELD_LIVE
    if record.get("status_detail") == STATUS_DETAIL_ADMISSION_CAP:
        return DETAIL_ADMISSION_CAP
    status = record.get("status")
    if status == STATUS_EXPIRED:
        # An expiry prints the CLASSIFICATION it settled with -- ``never_offered`` for a
        # record no turn was ever offered (t_43f11055 b) -- never a blanket "no free slot".
        return record.get("status_detail") or expired_detail()
    if status == STATUS_AMBIGUOUS:
        return unknown_detail(record.get("idempotency_key"))
    if record.get("reason") == "queue_full":
        return queue_full_detail()
    return DETAIL_RECEIPT


# --------------------------------------------------------------------------
# errors
# --------------------------------------------------------------------------
class QueueFullError(RuntimeError):
    """Raised when a delivery is refused for capacity -- and it says WHICH capacity.

    ``QUEUE_FULL`` is the reason code, but it is not a diagnosis: the sender's queue and the
    receiver's admission path both refuse in its name, and a reader who assumes the sender's queue
    raises the wrong limit or waits on a gate that is not the one that fired. So the error carries
    ``producer`` (``module:function``), ``measured`` (the count the producer compared against the
    cap) and ``store`` (where it was measured). Target-side pressure is a DIFFERENT concept --
    see :data:`STATUS_DETAIL_TARGET_BUSY` -- and a target backlog must not travel as this reason.
    """

    reason = "queue_full"

    def __init__(
        self,
        profile: str,
        *,
        limit_kind: str = LIMIT_PER_PROFILE,
        limit: int | None = None,
        message: str | None = None,
        retry_after_seconds: float | None = None,
        producer: str | None = None,
        measured: int | None = None,
        store: str | None = None,
        as_of_ns: int | None = None,
    ) -> None:
        self.profile = profile
        self.limit_kind = limit_kind
        self.limit = limit
        self.producer = producer
        self.measured = measured
        self.store = store
        self.as_of_ns = as_of_ns
        self.retry_after_seconds = (
            QUEUE_FULL_RETRY_AFTER_SECONDS
            if retry_after_seconds is None
            else float(retry_after_seconds)
        )
        super().__init__(
            message or queue_full_detail(limit_kind=limit_kind, limit=limit,
                                         producer=producer, measured=measured, store=store,
                                         as_of_ns=as_of_ns)
        )


# --------------------------------------------------------------------------
# validation + paths
# --------------------------------------------------------------------------
def validate_idempotency_key(key: Any) -> str:
    """Normalize and validate an idempotency key (mirrors the CLI validator)."""
    text = ("" if key is None else str(key)).strip()
    if not text or len(text) > 255 or re.search(r"[\r\n\x00]", text):
        raise ValueError("idempotency key must be 1-255 characters without control newlines")
    return text


def validate_delivery_id(delivery_id: Any) -> str:
    text = "" if delivery_id is None else str(delivery_id)
    if not _DELIVERY_ID_RE.fullmatch(text):
        raise ValueError("delivery_id must be 32-64 lowercase hex characters")
    return text


def delivery_root(home: str | os.PathLike[str]) -> Path:
    return Path(home).resolve() / "runtime" / DELIVERY_DIR_NAME


def has_spool(home: str | os.PathLike[str]) -> bool:
    """Whether this home ALREADY has a delivery spool (never creates one).

    The drainer walks every profile home on the install, most of which never
    carried a delivery; asking first keeps a sweep from planting an empty spool --
    and chmod'ing it -- in a profile that does not use Bot Mode.
    """
    return delivery_root(home).is_dir()


def _fsync_dir(path: Path) -> None:
    try:
        fd = os.open(str(path), os.O_RDONLY)
    except OSError:  # pragma: no cover - platform specific
        return
    try:
        os.fsync(fd)
    except OSError:  # pragma: no cover - platform specific
        pass
    finally:
        os.close(fd)


@contextmanager
def _locked(home: str | os.PathLike[str]) -> Iterator[Path]:
    root = delivery_root(home)
    for sub in (QUEUE_DIR, CLAIMED_DIR, SETTLED_DIR):
        (root / sub).mkdir(parents=True, exist_ok=True, mode=0o700)
    try:
        os.chmod(root, 0o700)
    except OSError:  # pragma: no cover
        pass
    lock_path = root / ".lock"
    fd = os.open(str(lock_path), os.O_CREAT | os.O_WRONLY, 0o600)
    os.close(fd)
    with _FileLock(lock_path):
        yield root


def _write(path: Path, record: dict[str, Any]) -> None:
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=".tmp-", suffix=".json")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(record, handle, sort_keys=True)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
    _fsync_dir(path.parent)


def _read(path: Path) -> dict[str, Any] | None:
    try:
        with open(path, "r", encoding="utf-8") as handle:
            return json.load(handle)
    except FileNotFoundError:
        return None


def _list(root: Path, sub: str) -> list[dict[str, Any]]:
    records: list[dict[str, Any]] = []
    for path in sorted((root / sub).glob("*.json")):
        record = _read(path)
        if isinstance(record, dict):
            records.append(record)
    return records


def _find(root: Path, delivery_id: str) -> dict[str, Any] | None:
    for sub in (QUEUE_DIR, CLAIMED_DIR, SETTLED_DIR):
        record = _read(root / sub / f"{delivery_id}.json")
        if record is not None:
            return record
    return None


def _high_water(root: Path) -> int:
    best = 0
    for sub in (QUEUE_DIR, CLAIMED_DIR, SETTLED_DIR):
        for record in _list(root, sub):
            marker = record.get("sequence", record.get("created_at", 0))
            try:
                marker = int(marker)
            except (TypeError, ValueError):
                marker = 0
            best = max(best, marker)
    return best


def _pending(root: Path, *, target_profile: str | None = None,
             sender_profile: str | None = None) -> int:
    count = 0
    for sub in (QUEUE_DIR, CLAIMED_DIR):
        for record in _list(root, sub):
            if record.get("status") in TERMINAL_STATUSES:
                continue
            if target_profile is not None and record.get("target_profile") != target_profile:
                continue
            if sender_profile is not None and record.get("sender_profile") != sender_profile:
                continue
            count += 1
    return count


# --------------------------------------------------------------------------
# timestamps / derived fields
# --------------------------------------------------------------------------
def queued_seconds(record: dict[str, Any], *, now_ns: int | None = None) -> float:
    """Seconds the record spent *waiting* (sum of its queued intervals).

    An open attempt freezes the reading (a turn is running right now: no further
    queued time accrues). That freeze is a CLAIM on the record's time, and a claim
    cannot outlive its LEASE: past :func:`lease_expiry_seconds`
    the frozen reading is void and the waiting accrues again. The holder is not
    consulted here -- a claim that old is no evidence of a turn whichever process
    names it -- while the destructive recovery (and the ``claimed_stuck`` counter)
    still require that no live holder stands behind it (:func:`lease_lost`).
    """
    now_ns = time.time_ns() if now_ns is None else int(now_ns)
    cursor = int(record.get("created_at") or 0)
    total = 0
    for entry in sorted(
        record.get("attempts_log") or [], key=lambda e: (e.get("attempt") or 0)
    ):
        started = entry.get("started_at")
        if started and started > cursor:
            total += started - cursor
        ended = entry.get("ended_at")
        if ended is None:
            if (claim_age_seconds(record, now_ns=now_ns) or 0.0) > lease_expiry_seconds():
                total += max(0, now_ns - int(started or cursor))
            # else: a turn is running within its lease -- no further queued time accrues
            return total / 1e9
        cursor = max(cursor, ended)
    if record.get("status") not in TERMINAL_STATUSES:
        total += max(0, now_ns - cursor)
    return total / 1e9


def _queue_position(root: Path, record: dict[str, Any]) -> int | None:
    if record.get("status") != STATUS_QUEUED:
        return None
    sequence = record.get("sequence", 0)
    ahead = 0
    for other in _list(root, QUEUE_DIR):
        if other.get("target_profile") != record.get("target_profile"):
            continue
        if other.get("status") != STATUS_QUEUED:
            continue
        if other.get("delivery_id") == record.get("delivery_id"):
            continue
        if other.get("sequence", 0) < sequence:
            ahead += 1
    return ahead + 1


def _result_for_status(status: str) -> str:
    if status == STATUS_DELIVERED:
        return RESULT_DELIVERED
    if status in (STATUS_FAILED, STATUS_EXPIRED, STATUS_CANCELLED):
        return RESULT_FAILED
    if status == STATUS_AMBIGUOUS:
        return RESULT_UNKNOWN
    return RESULT_RECEIPT  # queued | running


def _open_attempt(record: dict[str, Any]) -> dict[str, Any] | None:
    for entry in reversed(record.get("attempts_log") or []):
        if entry.get("ended_at") is None:
            return entry
    return None


# --------------------------------------------------------------------------
# public API
# --------------------------------------------------------------------------
def admit(
    home: str | os.PathLike[str],
    *,
    sender_profile: str,
    target_profile: str,
    target_session_id: str | None,
    idempotency_key: str,
    fingerprint: str,
    delivery_id: str,
    message: str,
    sequence_hint: int | None = None,
    status_detail: str | None = None,
    now_ns: int | None = None,
) -> dict[str, Any]:
    """Admit one delivery into the queue, or return the existing record.

    Idempotent on ``delivery_id``: a repeat admit returns the stored record and
    writes nothing (one record, one sequence). Raises :class:`QueueFullError`
    when either capacity cap would be exceeded.
    """
    key = validate_idempotency_key(idempotency_key)
    key_id = validate_delivery_id(delivery_id)
    if not isinstance(message, str):
        raise ValueError("message must be a string")
    now_ns = time.time_ns() if now_ns is None else int(now_ns)

    with _locked(home) as root:
        existing = _find(root, key_id)
        if existing is not None:
            return dict(existing)

        pending_target = _pending(root, target_profile=target_profile)
        if pending_target >= max_per_profile():
            raise QueueFullError(
                target_profile,
                limit_kind=LIMIT_PER_PROFILE,
                limit=max_per_profile(),
                producer="tools.bot_delivery_queue:admit",
                measured=pending_target,
                store=str(root),
                as_of_ns=now_ns,
            )
        pending_sender = _pending(root, target_profile=target_profile,
                                  sender_profile=sender_profile)
        if pending_sender >= max_per_sender():
            raise QueueFullError(
                target_profile,
                limit_kind=LIMIT_PER_SENDER,
                limit=max_per_sender(),
                producer="tools.bot_delivery_queue:admit",
                measured=pending_sender,
                store=str(root),
                as_of_ns=now_ns,
            )

        sequence = max(int(sequence_hint or 0), _high_water(root) + 1)
        record: dict[str, Any] = {
            "delivery_id": key_id,
            "idempotency_key": key,
            "fingerprint": fingerprint,
            "sender_profile": sender_profile,
            "target_profile": target_profile,
            "target_session_id": target_session_id,
            "message": message,
            "status": STATUS_QUEUED,
            "status_detail": status_detail or STATUS_DETAIL_TARGET_BUSY,
            "attempts": 0,
            "reoffer_count": 0,
            "queue_position": 0,
            "created_at": now_ns,
            "updated_at": now_ns,
            "claimed_at": None,
            "attempts_log": [],
            "reply": None,
            "error": None,
            "reason": None,
            "sequence": sequence,
        }
        record["queue_position"] = _queue_position(root, record) or 1
        _write(root / QUEUE_DIR / f"{key_id}.json", record)
        _log("admitted", record, queue_position=record["queue_position"])
        return dict(record)


def claim_next(
    home: str | os.PathLike[str],
    *,
    target_profile: str,
    lease_ok: bool = False,
    now_ns: int | None = None,
) -> dict[str, Any] | None:
    """Claim the oldest queued record for ``target_profile`` (FIFO).

    With ``lease_ok=False`` (the lease probe did not grant a turn) the oldest
    record is left ``queued`` and only ``reoffer_count`` is bumped -- attempts
    are never consumed by contention. Returns ``None`` in that case and when
    the queue is empty for the profile.
    """
    now_ns = time.time_ns() if now_ns is None else int(now_ns)
    with _locked(home) as root:
        queued = [
            record
            for record in _list(root, QUEUE_DIR)
            if record.get("target_profile") == target_profile
            and _offered_now(record, now_ns)
        ]
        if not queued:
            return None
        record = min(
            queued,
            key=lambda r: (r.get("sequence", r.get("created_at", 0)), r["delivery_id"]),
        )

        if not lease_ok:
            updated = dict(record)
            updated["reoffer_count"] = int(updated.get("reoffer_count", 0)) + 1
            updated["updated_at"] = now_ns
            updated["status_detail"] = STATUS_DETAIL_LEASE_CONTENDED
            _write(root / QUEUE_DIR / f"{record['delivery_id']}.json", updated)
            _log("reoffer", updated, reoffer_count=updated["reoffer_count"])
            return None

        updated = dict(record)
        updated["status"] = STATUS_RUNNING
        updated["attempts"] = int(updated.get("attempts", 0)) + 1
        updated["claimed_at"] = now_ns
        updated["updated_at"] = now_ns
        updated["queue_position"] = None
        log = list(updated.get("attempts_log") or [])
        log.append(
            {
                "attempt": updated["attempts"],
                "started_at": now_ns,
                "ended_at": None,
                "status": STATUS_RUNNING,
                "reason": None,
                # The queue's OWN evidence of what this claim is (ruling A1/A8): the
                # marker says "this entry can prove whether a turn started", the pid says
                # which process took it -- so a dead claimer is a lost lease at once.
                "marker": CLAIM_MARKER_VERSION,
                "pid": os.getpid(),
            }
        )
        updated["attempts_log"] = log
        os.replace(
            root / QUEUE_DIR / f"{record['delivery_id']}.json",
            root / CLAIMED_DIR / f"{record['delivery_id']}.json",
        )
        _write(root / CLAIMED_DIR / f"{record['delivery_id']}.json", updated)
        _fsync_dir(root / QUEUE_DIR)
        _log("claimed", updated, attempt=updated["attempts"])
        return dict(updated)


def requeue(
    home: str | os.PathLike[str], delivery_id: str, *, now_ns: int | None = None
) -> dict[str, Any]:
    """Return a claimed record to ``queued``.

    ``attempts`` is unchanged; ``reoffer_count`` increments. Already-queued
    records are returned untouched so the call is idempotent.
    """
    key_id = validate_delivery_id(delivery_id)
    now_ns = time.time_ns() if now_ns is None else int(now_ns)
    with _locked(home) as root:
        queued_path = root / QUEUE_DIR / f"{key_id}.json"
        existing = _read(queued_path)
        if existing is not None:
            return dict(existing)

        claimed_path = root / CLAIMED_DIR / f"{key_id}.json"
        record = _read(claimed_path)
        if record is None:
            raise FileNotFoundError(f"no claimed record for {key_id}")

        updated = dict(record)
        updated["status"] = STATUS_QUEUED
        updated["reoffer_count"] = int(updated.get("reoffer_count", 0)) + 1
        updated["claimed_at"] = None
        updated["updated_at"] = now_ns
        updated["status_detail"] = STATUS_DETAIL_LEASE_CONTENDED
        entry = _open_attempt(updated)
        if entry is not None:
            entry["ended_at"] = now_ns
            entry["status"] = STATUS_QUEUED
            entry["reason"] = "requeued"
        updated["sequence"] = int(updated.get("sequence", 0))
        os.replace(claimed_path, queued_path)
        updated["queue_position"] = _queue_position(root, updated) or 1
        _write(queued_path, updated)
        _fsync_dir(root / CLAIMED_DIR)
        _log("requeued", updated, reoffer_count=updated["reoffer_count"])
        return dict(updated)


def _offered_now(record: dict[str, Any], now_ns: int) -> bool:
    """Whether a record may be offered to a turn AT ``now_ns``.

    Belt and braces beside the store's gate (ruling on t-76be5e4334): a deferred record is not
    in :data:`STATUS_QUEUED`, so no consumer can see it early -- this predicate ALSO refuses a
    queued record whose ``not_before_ns`` is still in the future, which is the state a promoter
    killed mid-write leaves behind. An unparseable stamp is treated as eligible: a malformed
    field must never freeze a delivery, it must merely fail to gate one.
    """
    if record.get("status") != STATUS_QUEUED:
        return False
    not_before = record.get("not_before_ns")
    if not_before is None:
        return True
    try:
        return int(not_before) <= int(now_ns)
    except (TypeError, ValueError):
        return True


def defer_or_fail(
    home: str | os.PathLike[str],
    delivery_id: str,
    *,
    reason: str,
    now_ns: int | None = None,
    error: str = "",
    limit_kind: str | None = None,
    limit: int | None = None,
    limit_class: str | None = None,
) -> dict[str, Any]:
    """The ONE door a retryable refusal takes: DEFER with backoff, or settle FAILED and bounce.

    A ``queue_full`` (or any :data:`RETRYABLE_REASONS`) refusal used to settle ``failed`` at
    ``attempts=1`` with nothing said to the sender -- a silent loss. Now the record goes back
    into the queue DIRECTORY with ``status = deferred`` and ``not_before_ns = now + backoff``:
    it is not in the queued STATE, so no consumer -- ours, the Desktop's, or one written next
    year -- can offer it early. ``attempts`` is NOT charged (the turn never ran: it was refused
    admission), ``reoffer_count`` is the retry budget, and after :data:`MAX_REOFFER` the refusal
    is terminal: it settles ``failed`` and :func:`tools.bot_delivery_notices.bounce_to_sender`
    tells the sender once, by its own door, never by re-entering the queue.

    The terminal arm settles OUTSIDE the store lock, because ``settle`` takes the same lock.
    Returns the record as written plus ``deferral`` = ``deferred`` / ``exhausted`` / ``terminal``.
    """
    key_id = validate_delivery_id(delivery_id)
    now_ns = time.time_ns() if now_ns is None else int(now_ns)
    named = str(reason or "")
    retryable_reason = named in RETRYABLE_REASONS
    with _locked(home) as root:
        claimed_path = root / CLAIMED_DIR / f"{key_id}.json"
        queued_path = root / QUEUE_DIR / f"{key_id}.json"
        record = _read(claimed_path) or _read(queued_path)
        if record is None:
            raise FileNotFoundError(f"no claimed or queued record for {key_id}")
        count = int(record.get("reoffer_count") or 0)
        if retryable_reason and count < MAX_REOFFER:
            delay = deferral_delay_seconds(count)
            updated = dict(record)
            updated["status"] = STATUS_DEFERRED
            updated["status_detail"] = named
            updated["reason"] = named
            updated["deferred_at_ns"] = now_ns
            updated["reoffer_count"] = count + 1
            updated["not_before_ns"] = now_ns + int(delay * 1_000_000_000)
            updated["retry_after_seconds"] = delay
            updated["updated_at"] = now_ns
            # The turn never ran: it was refused admission, so the attempt the claim charged is
            # REFUNDED and the entry is closed as deferred. `reoffer_count` is the retry budget;
            # `attempts` counts turns that actually ran (acceptance ix: two requeues -> 0).
            entry = _open_attempt(updated)
            if entry is not None:
                entry["ended_at"] = now_ns
                entry["status"] = STATUS_DEFERRED
                entry["reason"] = named
                entry["charged"] = False
                if int(updated.get("attempts") or 0) > 0:
                    updated["attempts"] = int(updated["attempts"]) - 1
            if limit_kind is not None:
                updated["limit_kind"] = str(limit_kind) if str(limit_kind) in RENDERABLE_LIMIT_KINDS else None
                if str(limit_kind) not in RENDERABLE_LIMIT_KINDS:
                    updated["limit_class"] = str(limit_kind)
            if limit_class:
                updated["limit_class"] = str(limit_class)
            if limit is not None:
                updated["limit"] = int(limit)
            if claimed_path.exists():
                os.replace(claimed_path, queued_path)
                _fsync_dir(root / CLAIMED_DIR)
            updated["queue_position"] = None
            _write(queued_path, updated)
            _log("deferred", updated, reason=named, retry_after_seconds=delay,
                 reoffer_count=updated.get("reoffer_count"))
            return dict(updated, deferral="deferred")
        outcome = "exhausted" if retryable_reason else "terminal"
        from_claimed = claimed_path.exists()
    if not from_claimed:
        raise FileNotFoundError(f"no claimed record for {key_id}")
    settled = settle(
        home,
        key_id,
        status=STATUS_FAILED,
        reply=None,
        error=error,
        reason=named or None,
        status_detail=STATUS_DETAIL_QUEUE_FULL if retryable_reason else None,
        limit_kind=limit_kind,
        limit=limit,
        limit_class=limit_class,
        now_ns=now_ns,
    )
    bounced = None
    try:
        from tools import bot_delivery_notices

        bounced = bot_delivery_notices.bounce_to_sender(
            settled, fallback_home=home, now_ns=now_ns, outcome=outcome
        )
    except Exception:  # a bounce must never turn a refusal into a crash
        logger.exception("bot_delivery bounce failed: %s", key_id)
    _log("refusal_terminal", settled, outcome=outcome, reason=named,
         reoffer_count=int(settled.get("reoffer_count") or 0),
         bounced=bool(bounced))
    return dict(settled, deferral=outcome, bounced=bool(bounced))


def promote_deferred(
    home: str | os.PathLike[str], *, now_ns: int | None = None
) -> dict[str, Any]:
    """Move every DEFERRED record whose ``not_before_ns`` has arrived back to ``queued``.

    The ONLY writer of ``deferred -> queued``. It is a store operation on purpose: a deferral
    that lived in a reader would let the real consumer (which is not our code -- ``claim_next``
    has no production caller) keep re-offering the record immediately. Returns counts ONLY, so a
    caller can print ``promoted`` and, crucially, the records still deferred.
    """
    now_ns = time.time_ns() if now_ns is None else int(now_ns)
    promoted = 0
    still = 0
    oldest: float | None = None
    next_eligible: int | None = None
    with _locked(home) as root:
        for record in _list(root, QUEUE_DIR):
            if record.get("status") != STATUS_DEFERRED:
                continue
            try:
                not_before = int(record.get("not_before_ns") or 0)
            except (TypeError, ValueError):
                not_before = 0
            if not_before > now_ns:
                still += 1
                age = max(0.0, (now_ns - int(record.get("deferred_at_ns") or now_ns)) / 1e9)
                oldest = age if oldest is None else max(oldest, age)
                next_eligible = not_before if next_eligible is None else min(next_eligible, not_before)
                continue
            updated = dict(record)
            updated["status"] = STATUS_QUEUED
            updated["promoted_at_ns"] = now_ns
            updated["updated_at"] = now_ns
            updated["status_detail"] = STATUS_DETAIL_TARGET_BUSY
            updated["queue_position"] = _queue_position(root, updated) or 1
            _write(root / QUEUE_DIR / f"{updated['delivery_id']}.json", updated)
            _log("promoted", updated, deferred_seconds=round(
                max(0.0, (now_ns - int(record.get("deferred_at_ns") or now_ns)) / 1e9), 1))
            promoted += 1
    return {"promoted": promoted, "deferred": still,
            "oldest_deferred_age_seconds": oldest, "next_eligible_ns": next_eligible}


def deferred_census(
    home: str | os.PathLike[str], *, now_ns: int | None = None
) -> dict[str, Any]:
    """``deferred`` as a FIRST-CLASS countable state: count, oldest age, next eligible instant.

    Printed BESIDE ``queued`` (never folded into it): "0 queued" reads as healthy while N records
    sit frozen, which is exactly the failure a promoter that died would produce.
    """
    now_ns = time.time_ns() if now_ns is None else int(now_ns)
    root = delivery_root(home)
    count = 0
    oldest: float | None = None
    oldest_id: str | None = None
    next_eligible: int | None = None
    for record in _list(root, QUEUE_DIR):
        if record.get("status") != STATUS_DEFERRED:
            continue
        count += 1
        age = max(0.0, (now_ns - int(record.get("deferred_at_ns") or now_ns)) / 1e9)
        if oldest is None or age > oldest:
            oldest = age
            oldest_id = str(record.get("delivery_id") or "")
        try:
            not_before = int(record.get("not_before_ns") or 0)
        except (TypeError, ValueError):
            not_before = 0
        if not_before and (next_eligible is None or not_before < next_eligible):
            next_eligible = not_before
    return {"deferred": count, "oldest_deferred_age_seconds": oldest,
            "oldest_deferred_delivery_id": oldest_id, "next_eligible_ns": next_eligible}


def promote_deferred_all(
    root_home: str | os.PathLike[str], *, now_ns: int | None = None
) -> dict[str, Any]:
    """Run the promoter across every live seat's spool; the fleet's own deferred census."""
    now_ns = time.time_ns() if now_ns is None else int(now_ns)
    seats: dict[str, dict[str, Any]] = {}
    for seat, seat_home in spool_homes(root_home):
        try:
            seats[seat] = promote_deferred(seat_home, now_ns=now_ns)
        except Exception:  # one unreadable seat must not stop the promoter
            logger.exception("bot_delivery promoter failed for seat %s", seat)
            seats[seat] = {"promoted": 0, "deferred": None, "error": True}
    totals = {"promoted": 0, "deferred": 0}
    for row in seats.values():
        totals["promoted"] += int(row.get("promoted") or 0)
        totals["deferred"] += int(row.get("deferred") or 0)
    return {"now_ns": now_ns, "seats": seats, "totals": totals}


def requeue_unstarted(
    home: str | os.PathLike[str], delivery_id: str, *, now_ns: int | None = None
) -> dict[str, Any]:
    """Return a claimed record to ``queued`` without charging the attempt.

    The in-call lease-contention path (spec §2.7 step 2, §4.9): the turn was
    never paid for, so the claim's ``attempts += 1`` and its still-open
    ``attempts_log`` entry are rolled back -- contention must never consume an
    attempt. ``reoffer_count`` increments; already-queued records are untouched.
    """
    key_id = validate_delivery_id(delivery_id)
    now_ns = time.time_ns() if now_ns is None else int(now_ns)
    with _locked(home) as root:
        queued_path = root / QUEUE_DIR / f"{key_id}.json"
        existing = _read(queued_path)
        if existing is not None:
            return dict(existing)

        claimed_path = root / CLAIMED_DIR / f"{key_id}.json"
        record = _read(claimed_path)
        if record is None:
            raise FileNotFoundError(f"no claimed record for {key_id}")

        updated = dict(record)
        updated["attempts"] = max(0, int(updated.get("attempts", 0)) - 1)
        log = list(updated.get("attempts_log") or [])
        if log and log[-1].get("ended_at") is None:
            log.pop()
        updated["attempts_log"] = log
        updated["status"] = STATUS_QUEUED
        updated["reoffer_count"] = int(updated.get("reoffer_count", 0)) + 1
        updated["claimed_at"] = None
        updated["status_detail"] = STATUS_DETAIL_LEASE_CONTENDED
        updated["updated_at"] = now_ns
        updated["sequence"] = int(updated.get("sequence", 0))
        os.replace(claimed_path, queued_path)
        updated["queue_position"] = _queue_position(root, updated) or 1
        _write(queued_path, updated)
        _fsync_dir(root / CLAIMED_DIR)
        _log("requeued", updated, reoffer_count=updated["reoffer_count"])
        return dict(updated)


def note_turn_start(
    home: str | os.PathLike[str], delivery_id: str, *, now_ns: int | None = None
) -> dict[str, Any] | None:
    """Record, ON THE OPEN ATTEMPT, that this claim actually started a turn (ruling A1).

    This is the only evidence that separates "the claim was orphaned before anything ran"
    (re-offer it: nothing consumed the payload) from "the turn began and died" (the
    payload may have been read: ``ambiguous``). It is not derivable from ``attempts_log``
    as it stood -- a claim's ``started_at`` is stamped at CLAIM time, so both cases left
    an identical record -- and it must not live in a log file, whose retention the record
    cannot depend on.

    Called by the gateway's ``run_record`` immediately before the turn runs. Returns the
    stored record; ``None`` when there is nothing to stamp (a missing or already-terminal
    record), and never raises.
    """
    key_id = validate_delivery_id(delivery_id)
    now_ns = time.time_ns() if now_ns is None else int(now_ns)
    try:
        with _locked(home) as root:
            path = root / CLAIMED_DIR / f"{key_id}.json"
            record = _read(path)
            if record is None or record.get("status") in TERMINAL_STATUSES:
                return None
            entry = _open_attempt(record)
            if entry is None:
                return None
            entry["turn_started_at"] = now_ns
            entry["pid"] = os.getpid()
            record["updated_at"] = now_ns
            _write(path, record)
            _log("turn_start_noted", record, attempt=entry.get("attempt"))
            return dict(record)
    except Exception:  # a note must never break the turn it annotates
        logger.debug("bot_delivery turn-start note failed: %s", key_id, exc_info=True)
        return None


def settle(
    home: str | os.PathLike[str],
    delivery_id: str,
    *,
    status: str,
    reply: str | None = "",
    error: str | None = "",
    reason: str | None = "",
    status_detail: str | None = None,
    limit_kind: str | None = None,
    limit: int | None = None,
    limit_class: str | None = None,
    now_ns: int | None = None,
) -> dict[str, Any]:
    """Move a claimed record to ``settled/`` with a terminal status.

    A ``queue_full`` settlement is a REFUSAL ROW and must say which budget refused it
    (t-37b8e0c562 a): one of ``limit_kind`` (a delivery cap: ``per_profile`` / ``per_sender``)
    or ``limit_class`` (a session budget's own class field, e.g. ``automation_fifo``) has to be
    given -- neither the record's absence nor this signature supplies a default, because a
    refusal row that names the wrong cap is worse than one that names none. The row is stamped
    ``schema = bot_delivery/refusal/2`` so a reader can count v1 (no kind, unrecoverable) apart
    from v2 rows.
    """
    if status not in TERMINAL_STATUSES:
        raise ValueError(f"status must be terminal, got {status!r}")
    if reason == STATUS_DETAIL_QUEUE_FULL and not (limit_kind or limit_class):
        raise ValueError(
            "a queue_full settlement must persist the cap that fired: pass limit_kind "
            "(per_profile/per_sender) or limit_class (the refusal's own class field)"
        )
    key_id = validate_delivery_id(delivery_id)
    now_ns = time.time_ns() if now_ns is None else int(now_ns)
    with _locked(home) as root:
        settled_path = root / SETTLED_DIR / f"{key_id}.json"
        existing = _read(settled_path)
        if existing is not None:
            if existing.get("status") != status:
                raise ValueError(
                    f"{key_id} already settled as {existing.get('status')!r}"
                )
            return dict(existing)

        claimed_path = root / CLAIMED_DIR / f"{key_id}.json"
        record = _read(claimed_path)
        if record is None:
            raise FileNotFoundError(f"no claimed record for {key_id}")

        updated = dict(record)
        updated["status"] = status
        updated["updated_at"] = now_ns
        updated["status_detail"] = status_detail
        updated["queue_position"] = None
        if reply not in (None, ""):
            updated["reply"] = reply
        if error not in (None, ""):
            updated["error"] = error
        if reason not in (None, ""):
            updated["reason"] = reason
        if reason == STATUS_DETAIL_QUEUE_FULL:
            # The refusal's own facts, taken from the caller or from the record the refusal
            # site stamped -- never inferred from which one is missing.
            kind = limit_kind if limit_kind is not None else record.get("limit_kind")
            klass = limit_class if limit_class is not None else record.get("limit_class")
            cap = limit if limit is not None else record.get("limit")
            updated["limit_kind"] = kind if kind in RENDERABLE_LIMIT_KINDS else None
            if kind and kind not in RENDERABLE_LIMIT_KINDS:
                updated["limit_class"] = str(kind)
            if klass:
                updated["limit_class"] = str(klass)
            if cap is not None:
                updated["limit"] = int(cap)
            updated["schema"] = REFUSAL_SCHEMA_V2
        entry = _open_attempt(updated)
        if entry is not None:
            entry["ended_at"] = now_ns
            entry["status"] = status
            entry["reason"] = reason or None
        os.replace(claimed_path, settled_path)
        _write(settled_path, updated)
        _fsync_dir(root / CLAIMED_DIR)
        _log("settled", updated, attempt=updated.get("attempts"))
        return dict(updated)


def mark_expired(
    home: str | os.PathLike[str], delivery_id: str, *, now_ns: int | None = None
) -> dict[str, Any]:
    """Settle an over-age ``queued`` record as ``expired``.

    The classification comes from :func:`expiry_classification`, the same one the
    sweep asks: a record this never offered to a turn expires as ``never_offered``
    (t_43f11055 b).
    """
    key_id = validate_delivery_id(delivery_id)
    now_ns = time.time_ns() if now_ns is None else int(now_ns)
    with _locked(home) as root:
        queued_path = root / QUEUE_DIR / f"{key_id}.json"
        record = _read(queued_path)
        if record is None:
            settled = _read(root / SETTLED_DIR / f"{key_id}.json")
            if settled is not None:
                return dict(settled)
            raise FileNotFoundError(f"no queued record for {key_id}")
        updated = dict(record)
        updated["status"] = STATUS_EXPIRED
        updated["reason"], updated["status_detail"] = expiry_classification(record)
        updated["updated_at"] = now_ns
        updated["queue_position"] = None
        os.replace(queued_path, root / SETTLED_DIR / f"{key_id}.json")
        _write(root / SETTLED_DIR / f"{key_id}.json", updated)
        _fsync_dir(root / QUEUE_DIR)
        return dict(updated)


def mark_contended(
    home: str | os.PathLike[str],
    delivery_id: str,
    *,
    status_detail: str | None = None,
    now_ns: int | None = None,
) -> dict[str, Any] | None:
    """Stamp an observed contended turn slot onto a still-queued delivery.

    Admission enqueues before it probes the turn lock, so the receipt's
    ``status_detail`` is only known once the synchronous window closes.
    Contention is never an attempt: ``attempts`` and ``reoffer_count`` are left
    alone. Returns the updated record, or ``None`` when it is no longer queued.
    """
    key_id = validate_delivery_id(delivery_id)
    now_ns = time.time_ns() if now_ns is None else int(now_ns)
    with _locked(home) as root:
        path = root / QUEUE_DIR / f"{key_id}.json"
        record = _read(path)
        if record is None:
            return None
        if record.get("status") != STATUS_QUEUED:
            return dict(record)
        record["status_detail"] = status_detail or STATUS_DETAIL_TARGET_BUSY
        record["updated_at"] = now_ns
        _write(path, record)
        return dict(record)


def reoffer_ambiguous(
    home: str | os.PathLike[str], delivery_id: str, *, now_ns: int | None = None
) -> dict[str, Any] | None:
    """Re-offer a settled ``ambiguous`` record, once, under the same delivery_id.

    The crash-mid-turn rule permits exactly ONE recovery replay, only under the
    same idempotency key, and never a second one. Returns the re-queued record, or
    ``None`` when the delivery is not re-offerable (already recovered once, not
    ``ambiguous``, or unknown). ``attempts`` is incremented by the claim that
    follows, never by the re-offer itself.

    The budget is :func:`recovery_replays` -- the recoveries this delivery actually
    spent -- NOT ``reoffer_count``, which also counts lease contention (ruling A4): the
    same budget, and the same ``claim_never_started`` close, is shared with the sweep's
    orphaned-claim recovery so one record can never be recovered twice, once per door.
    """
    key_id = validate_delivery_id(delivery_id)
    now_ns = time.time_ns() if now_ns is None else int(now_ns)
    with _locked(home) as root:
        settled_path = root / SETTLED_DIR / f"{key_id}.json"
        record = _read(settled_path)
        if record is None or record.get("status") != STATUS_AMBIGUOUS:
            return None
        if recovery_replays(record) >= 1:
            return None
        updated = dict(record)
        updated["status"] = STATUS_QUEUED
        updated["reoffer_count"] = int(record.get("reoffer_count", 0)) + 1
        updated["status_detail"] = STATUS_DETAIL_TARGET_BUSY
        updated["updated_at"] = now_ns
        # The recovery is recorded ON the attempt it recovers: a settled ``ambiguous``
        # record's last entry is already closed, so that entry IS the recovery -- closing
        # it again with ``claim_never_started`` is what makes ``recovery_replays`` (the
        # budget both doors read) count this replay. An entry still open is closed here.
        log = updated.get("attempts_log") or []
        entry = _open_attempt(updated) or (log[-1] if log else None)
        if entry is not None:
            entry["ended_at"] = entry.get("ended_at") or now_ns
            entry["status"] = STATUS_QUEUED
            entry["reason"] = CLAIM_NEVER_STARTED
        updated["queue_position"] = 0
        queued_path = root / QUEUE_DIR / f"{key_id}.json"
        _write(queued_path, updated)
        settled_path.unlink(missing_ok=True)
        _fsync_dir(root / SETTLED_DIR)
        updated["queue_position"] = _queue_position(root, updated) or 1
        _write(queued_path, updated)
        return dict(updated)


def read_record(
    home: str | os.PathLike[str], delivery_id: str
) -> dict[str, Any] | None:
    """Read a record from whichever lifecycle directory holds it."""
    key_id = validate_delivery_id(delivery_id)
    with _locked(home) as root:
        return _find(root, key_id)


def cleanup_bot_delivery_queue(max_age_hours: float | None = None) -> int:
    """Hourly housekeeping hook (spec 3.1 trigger 4): sweep EVERY lane's queue.

    ``max_age_hours`` exists only for signature parity with the other
    ``cleanup_*`` chores; the queue's own TTL governs expiry.

    A peer delivery is admitted into its TARGET lane's own home
    (``profiles/<lane>/runtime/bot_delivery``), so sweeping only the default home
    left a named lane's backlog with no expiry and no orphan-claim recovery at all
    (card t_8a7a47d7).
    """
    del max_age_hours
    try:
        from tools.bot_mode_probe import _default_home, _delivery_homes, _hermes_root

        root = _hermes_root(Path(_default_home()))
        return sum(
            sweep_delivery_queue(profile_home)
            for _name, profile_home in _delivery_homes(root)
        )
    except Exception:  # pragma: no cover - housekeeping must not raise
        logger.debug("bot_delivery sweep failed", exc_info=True)
        return 0


#: Sentinel for ``on_lease_lost``: by default the sweep FILES the sender's notice. A
#: delivery dead-lettered without a word to its sender is the silent failure this
#: repair exists to kill, so silence is opt-in (tests), never the default.
_NOTICE_BY_DEFAULT = object()


def sweep_delivery_queue(
    home: str | os.PathLike[str],
    *,
    now_ns: int | None = None,
    slot_held_fn: Any = None,
    agent_cap_has_room_fn: Any = None,
    expire: bool = True,
    on_expired: Any = None,
    on_lease_lost: Any = _NOTICE_BY_DEFAULT,
) -> int:
    """Recover orphaned claims and leaked leases, then (``expire=True``) expire over-age records.

    Runs hourly and on every 30s drainer tick (VERIFICATION D1 trigger 4).
    Returns the number of records it acted on.

    An over-age record is expired only while its target's turn slot is FREE **and**
    the AGENT-WORK cap has room -- the SAME two deferrals the drain applies before it
    will offer a record to a turn (t_43f11055 a). A target mid-turn (a desktop session
    can hold the slot for a whole lease wait) must not have its inbound delivery expire
    underneath it: the slot holder is exactly the turn that will drain it next. And a
    full cap is a FLEET-WIDE condition, not this record's outcome: while the drain is
    deferring on it, queue age must keep counting without dead-lettering what the drain
    will offer the moment the cap frees a place -- ``age_kept_slot_held`` /
    ``age_kept_agent_cap``.

    ``agent_cap_has_room_fn`` is how a caller hands in its view of the cap; omitted, the
    probe this process registered (:func:`register_agent_cap_probe`) answers, and a
    process with neither answers "room" -- unknown is not full, exactly as the drain
    treats an unreadable gate.

    Expiry is classified by :func:`expiry_classification`: a record NEVER offered to a
    turn (``attempts == 0``) expires as ``never_offered``, which is the fact the strand
    census counts and which files NO notice (t_43f11055 b/c).

    ``expire=False`` runs the recovery passes ONLY (orphaned claims + lost leases).
    The drainer takes that form before its drain and the full form after it (card
    t_8a7a47d7): a record that was never offered to a turn (``attempts == 0``) must
    get its first -- and on that tick, only -- chance to run before TTL can
    dead-letter it, or the backlog is reaped the same tick the drainer finally
    reaches the lane.

    A CLAIM IS A LEASE WITH AN EXPIRY: a record in ``claimed/``
    whose attempt never ended, whose claim is older than
    :func:`lease_expiry_seconds` (= ``2 x`` the queue TTL) -- or whose claiming pid is
    provably dead (ruling A8) -- and whose seat has no LIVE holder is a lost lease. WHAT
    IT DID then decides (ruling A2/A3/A5):

    * :data:`CLAIM_NEVER_STARTED` -- the claim carries evidence (``marker``) that no turn
      ever started, the replay budget is unspent and it is younger than
      :func:`recovery_max_age_seconds`: the payload was never read, so the record is
      RE-OFFERED once, closed ``claim_never_started``, with no notice (the sender's
      receipt is still true). This is the ONE arm where the old "never re-offered" rule
      is superseded, and only for a claim that provably never started a turn.
    * :data:`TURN_STARTED_UNKNOWN` -- the turn started and never settled: the payload MAY
      have been read, so it settles ``ambiguous`` (the status the sender's replay path
      already consumes) and its sender is told so, truthfully.
    * :data:`LEGACY_CLAIM` -- no marker, a spent budget, or an over-age never-started
      claim: the shipped terminal arm, unchanged -- dead-lettered ``failed`` /
      ``lease_lost``, attempt closed, sender told.

    A record with a live holder, or a young claim, is untouched: a turn that is
    genuinely running keeps its record exactly as it is.

    ``on_expired`` / ``on_lease_lost`` are called once per record AFTER this home's
    lock is released, so a callback may write into another home (the sender's
    failure notice) without deadlocking this one. A callback that raises is logged
    and never aborts the sweep. ``on_lease_lost`` defaults to
    :func:`notice_lease_lost_to_sender`; pass ``None`` to suppress it.
    """
    now_ns = time.time_ns() if now_ns is None else int(now_ns)
    ttl = queue_ttl_seconds()
    held = slot_held if slot_held_fn is None else slot_held_fn
    cap_has_room = agent_cap_has_room(agent_cap_has_room_fn)
    actions = 0
    expired: list[dict[str, Any]] = []
    lost: list[dict[str, Any]] = []
    recovered: list[dict[str, Any]] = []
    with _locked(home) as root:
        # 1. a claim renamed the file but crashed before rewriting it
        for record in _list(root, CLAIMED_DIR):
            if record.get("status") != STATUS_QUEUED:
                continue
            delivery_id = record["delivery_id"]
            os.replace(
                root / CLAIMED_DIR / f"{delivery_id}.json",
                root / QUEUE_DIR / f"{delivery_id}.json",
            )
            _write(root / QUEUE_DIR / f"{delivery_id}.json", record)
            actions += 1

        # 1b. a claim whose LEASE ran out: no lived attempt, no live holder.
        # Read AFTER pass 1, so a torn claim recovered above is never judged twice.
        # WHICH case it is decides the outcome (ruling A2): a claim that provably never
        # started a turn is RE-OFFERED once (nothing read the payload); a claim whose turn
        # started is settled ``ambiguous`` (the payload may have been read); a legacy or
        # over-age or already-recovered claim keeps the terminal lost-lease treatment.
        for record in _list(root, CLAIMED_DIR):
            kind = lost_lease_kind(record, home=home, now_ns=now_ns)
            if kind is None:
                continue
            if kind == CLAIM_NEVER_STARTED:
                # The claim never reached a turn, so the payload was never read: put it
                # back in line (same delivery_id, same sequence) and tell nobody -- the
                # sender's receipt is still true. No notice is owed, and none is filed.
                updated = _recover_unstarted_claim(root, record, now_ns=now_ns)
                _log("claim_recovered", updated, action="reoffered",
                     reason=CLAIM_NEVER_STARTED,
                     claim_age_seconds=round(claim_age_seconds(record, now_ns=now_ns) or 0, 1),
                     recovery_replays=recovery_replays(updated))
                recovered.append(updated)
                actions += 1
                continue
            if kind == TURN_STARTED_UNKNOWN:
                # The turn began and never settled: the payload MAY have been read, so the
                # truthful terminal state is ``ambiguous`` -- which the sender's replay path
                # already consumes, giving that case exactly one deterministic recovery.
                updated = _settle_ambiguous_lease(root, record, now_ns=now_ns)
                _log("lease_lost", updated, action="ambiguous",
                     reason=REASON_LEASE_LOST, kind=kind,
                     claim_age_seconds=round(claim_age_seconds(record, now_ns=now_ns) or 0, 1))
                lost.append(updated)
                actions += 1
                continue
            # LEGACY_CLAIM: no evidence either way, so today's terminal arm stands
            # unchanged -- dead-letter, close the attempt, and tell the sender.
            updated = _settle_lost_lease(root, record, now_ns=now_ns)
            _log("lease_lost", updated, action="failed", reason=REASON_LEASE_LOST, kind=kind,
                 reoffer_count=int(record.get("reoffer_count", 0)),
                 claim_age_seconds=round(claim_age_seconds(record, now_ns=now_ns) or 0, 1))
            lost.append(updated)
            actions += 1

        # 2. expire records that waited past the TTL
        if expire and ttl > 0:
            for record in _list(root, QUEUE_DIR):
                if record.get("status") == STATUS_DEFERRED:
                    # DEFERRED IS EXEMPT FROM THE OVER-TTL SWEEP (ruling on t-76be5e4334 b).
                    # Its age is measured from ``not_before_ns``, not from ``created_at``: the
                    # backoff IS the wait this record was told to have, so expiring it for being
                    # old would destroy the delivery the deferral just saved. A deferred record's
                    # staleness is reported by ``deferred_census`` and by the promoter, never by
                    # this sweep -- if the promoter dies the record freezes as ``deferred``, which
                    # is visible, and the promoter's own failure node CARDS.
                    _log("deferred_kept_from_ttl", record,
                         not_before_ns=record.get("not_before_ns"))
                    continue
                if record.get("status") != STATUS_QUEUED:
                    continue
                if queued_seconds(record, now_ns=now_ns) <= ttl:
                    continue
                if not cap_has_room:
                    # The cap is fleet-wide: the drain is deferring this record for a
                    # condition that is not the record's fault and will clear. Age
                    # keeps counting; the expiry does not (t_43f11055 a).
                    _log("age_kept_agent_cap", record)
                    continue
                if held(home, record.get("target_profile") or ""):
                    _log("age_kept_slot_held", record)
                    continue
                updated = dict(record)
                updated["status"] = STATUS_EXPIRED
                updated["reason"], updated["status_detail"] = expiry_classification(
                    record, ttl
                )
                updated["updated_at"] = now_ns
                updated["queue_position"] = None
                path = root / QUEUE_DIR / f"{updated['delivery_id']}.json"
                os.replace(path, root / SETTLED_DIR / f"{updated['delivery_id']}.json")
                _write(root / SETTLED_DIR / f"{updated['delivery_id']}.json", updated)
                _log("expired", updated, reason=updated["reason"])
                expired.append(updated)
                actions += 1
    if on_expired is not None:
        for record in expired:
            try:
                on_expired(record)
            except Exception:  # a notice must never abort the sweep
                logger.exception("bot_delivery expired-notice failed: %s", record.get("delivery_id"))
    notifier = notice_lease_lost_to_sender if on_lease_lost is _NOTICE_BY_DEFAULT else on_lease_lost
    if notifier is not None:
        for record in lost:
            try:
                notifier(record)
            except Exception:  # a notice must never abort the sweep
                logger.exception("bot_delivery lease-lost notice failed: %s",
                                 record.get("delivery_id"))
    _log("swept", None, actions=actions, ttl_seconds=ttl, expired=len(expired),
         lease_lost=len(lost))
    return actions


def queued_target_profiles(home: str | os.PathLike[str]) -> list[str]:
    """Distinct target profiles that have a queued delivery in this home's queue.

    Trigger 3 has to ask "what can be drained?" without a profile in hand
    (VERIFICATION D1).
    """
    with _locked(home) as root:
        profiles: list[str] = []
        for record in _list(root, QUEUE_DIR):
            profile = str(record.get("target_profile") or "")
            if profile and profile not in profiles:
                profiles.append(profile)
    return profiles


# --------------------------------------------------------------------------
# stranded census (DoD 4 of the peer-delivery project; card t_703af8d1)
# --------------------------------------------------------------------------
#: The census' own field set. ``stranded`` is the alarm's number; the rest is
#: evidence a reader needs to act without any other tooling.
#: ``claimed_stuck`` is a first-class counter since the lost-lease repair: a claim whose
#: lease ran out is a strand that ``pending_over_ttl`` structurally could not see
#: (an open attempt froze its reading), so it is counted on its own -- never merely
#: inferred from the over-TTL term.
_CENSUS_COUNT_KEYS = ("queued", "deferred", "pending_over_ttl", "claimed_stuck", "expired",
                      "expired_within_window", "expired_undated", "ambiguous",
                      "failed", "delivered", "stranded")
_CENSUS_AGE_KEYS = ("oldest_age_seconds", "oldest_delivery_id", "oldest_path",
                    "oldest_deferred_age_seconds")


def _empty_census_seat() -> dict[str, Any]:
    seat: dict[str, Any] = {key: 0 for key in _CENSUS_COUNT_KEYS}
    seat.update({key: None for key in _CENSUS_AGE_KEYS})
    return seat


def _waited_seconds(record: dict[str, Any], *, now_ns: int) -> float:
    """How long a record waited: the queued intervals it accumulated (§2.6).

    For a terminal record this is the whole wait up to its settlement; for a
    pending one, the wait so far. Never negative, never raising -- a malformed
    record must not be able to break the census.
    """
    try:
        return max(0.0, float(queued_seconds(record, now_ns=now_ns)))
    except Exception:  # pragma: no cover - defensive
        return 0.0


def _note_oldest(seat: dict[str, Any], record: dict[str, Any], path: Path, *,
                 now_ns: int) -> None:
    age = _waited_seconds(record, now_ns=now_ns)
    if seat["oldest_age_seconds"] is None or age > float(seat["oldest_age_seconds"]):
        seat["oldest_age_seconds"] = age
        seat["oldest_delivery_id"] = str(record.get("delivery_id") or "")
        seat["oldest_path"] = str(path)


def _terminal_write_ns(record: dict[str, Any]) -> int | None:
    """When a settled record was CLOSED, in ns: ``updated_at`` then ``created_at``.

    ``None`` means the record carries no clock at all. That is not treated as "just
    now" (which would hide a decades-old record inside the window) and not as "old"
    by assumption (which would hide it outside it): the census reports it as
    ``expired_undated`` so a missing clock is visible rather than swallowed.
    """
    for key in ("updated_at", "created_at"):
        raw = record.get(key)
        if raw is None:
            continue
        try:
            value = int(raw)
        except (TypeError, ValueError):
            continue
        if value > 0:
            return value
    return None


def seat_strand_census(home: str | os.PathLike[str], *, now_ns: int | None = None) -> dict[str, Any]:
    """One home's stranded-delivery census, read WITHOUT taking the spool lock.

    The count is the rule the peer-delivery project ruled (card t_703af8d1) as
    amended by the monotonicity fix (card t_330bee02, platform-stl 2026-11-14):

        stranded = queued records that waited past the queue TTL
                 + CLAIMS WHOSE LEASE WAS LOST (``claimed_stuck``)
                 + settled ``expired`` records whose TERMINAL WRITE is inside the
                   expire window (``expired_within_window``)

    The window is why recovery is reachable at all. ``expired`` is a SETTLED
    terminal status: the record is closed, nothing can drain it and no retention
    sweep removes it, so adding the total made ``stranded`` monotonic by
    construction -- 1192 dead records on 2026-11-14, 973 of them over a week old --
    and ``stranded == 0`` could never happen. Only an expiry that is still recent
    enough to describe a live failure is actionable; the rest is HISTORY, reported
    as ``expired`` (and, when it carries no clock, ``expired_undated``) and never
    added to ``stranded``. Window size: :func:`expire_window_seconds`.

    ``claimed_stuck`` is a claim recovered by :func:`lease_lost`: an attempt nobody
    ended, older than ``2 x`` the TTL, with no live holder. It is counted there and
    NOT in ``pending_over_ttl``, so the two terms never describe one record twice --
    the stuck term is the one that can see a record the freeze hid.

    ``ambiguous`` -- the crash-mid-turn "outcome unknown", an HONEST unknown own
    terminal state, not a strand -- and ``failed`` are counted and REPORTED but
    never added to ``stranded``: they are different defects and nothing here
    decides their fix. The census reads with the same atomic-write/rename idiom
    the spool uses (temp file + ``os.replace``), so a reader sees whole records
    only and a concurrent drain cannot tear one.
    """
    now_ns = time.time_ns() if now_ns is None else int(now_ns)
    root = delivery_root(home)
    ttl = queue_ttl_seconds()
    window_ns = int(expire_window_seconds() * 1e9)
    seat = _empty_census_seat()
    for sub in (QUEUE_DIR, CLAIMED_DIR):
        for record in _list(root, sub):
            if record.get("status") in TERMINAL_STATUSES:
                continue
            if record.get("status") == STATUS_DEFERRED:
                # A DEFERRED record is NOT a strand and NOT a queued record (ruling on
                # t-76be5e4334 b/vi): its age is measured from ``deferred_at_ns``, its next
                # offer from ``not_before_ns``, and the over-TTL term structurally must not see
                # it. It is counted on its own so "0 queued" can never read as healthy while N
                # records wait out a backoff.
                seat["deferred"] += 1
                age = max(0.0, (now_ns - int(record.get("deferred_at_ns") or now_ns)) / 1e9)
                current = seat.get("oldest_deferred_age_seconds")
                if current is None or age > float(current):
                    seat["oldest_deferred_age_seconds"] = age
                continue
            seat["queued"] += 1
            path = root / sub / f"{record.get('delivery_id')}.json"
            if lease_lost(record, home=home, now_ns=now_ns):
                seat["claimed_stuck"] += 1
                _note_oldest(seat, record, path, now_ns=now_ns)
                continue
            if queued_seconds(record, now_ns=now_ns) > ttl:
                seat["pending_over_ttl"] += 1
                _note_oldest(seat, record, path, now_ns=now_ns)
    for record in _list(root, SETTLED_DIR):
        status = str(record.get("status") or "")
        if status in seat:
            seat[status] += 1
        if status == STATUS_EXPIRED:
            write_ns = _terminal_write_ns(record)
            if write_ns is None:
                seat["expired_undated"] += 1
            elif now_ns - write_ns <= window_ns:
                seat["expired_within_window"] += 1
            _note_oldest(
                seat, record,
                root / SETTLED_DIR / f"{record.get('delivery_id')}.json", now_ns=now_ns,
            )
    seat["stranded"] = (
        int(seat["pending_over_ttl"]) + int(seat["claimed_stuck"])
        + int(seat["expired_within_window"])
    )
    return seat


def spool_homes(root_home: str | os.PathLike[str]) -> list[tuple[str, Path]]:
    """``(seat, home)`` for the routable seat and EVERY live named profile.

    The same identity predicate ``profile list`` uses (``bot_mode_probe._roster``):
    infra dirs and tombstones are not lanes, and a marker-carrying directory whose
    name is not a profile id is not one either.
    """
    from tools.bot_mode_probe import _roster

    return [(str(name), Path(home)) for name, home in _roster(Path(root_home))]


def _sum_census_seats(seats: dict[str, dict[str, Any]]) -> dict[str, Any]:
    totals = _empty_census_seat()
    for seat in seats.values():
        for key in _CENSUS_COUNT_KEYS:
            totals[key] += int(seat.get(key) or 0)
        age = seat.get("oldest_age_seconds")
        if age is not None and (totals["oldest_age_seconds"] is None
                                or float(age) > float(totals["oldest_age_seconds"])):
            totals["oldest_age_seconds"] = float(age)
            totals["oldest_delivery_id"] = seat.get("oldest_delivery_id")
            totals["oldest_path"] = seat.get("oldest_path")
        deferred_age = seat.get("oldest_deferred_age_seconds")
        current = totals.get("oldest_deferred_age_seconds")
        if deferred_age is not None and (current is None or float(deferred_age) > float(current)):
            totals["oldest_deferred_age_seconds"] = float(deferred_age)
    return totals


def strand_census(root_home: str | os.PathLike[str], *,
                  now_ns: int | None = None) -> dict[str, Any]:
    """The FLEET census: every spool under ``root_home``, plus the totals.

    Reproducible by one command (the alarm module's ``__main__`` prints exactly
    this), so the number in a log line can always be re-measured by hand.
    """
    now_ns = time.time_ns() if now_ns is None else int(now_ns)
    seats = {seat: seat_strand_census(home, now_ns=now_ns)
             for seat, home in spool_homes(root_home)}
    return {
        "root": str(Path(root_home)),
        "ttl_seconds": queue_ttl_seconds(),
        "window_seconds": expire_window_seconds(),
        "now_ns": now_ns,
        "seats": seats,
        "totals": _sum_census_seats(seats),
    }


def refusal_kind_census(home: str | os.PathLike[str]) -> dict[str, Any]:
    """The queue_full REFUSAL population of one spool, counted by what its rows persisted.

    ``schema = bot_delivery/refusal/2`` rows carry the cap that fired; every row written before
    that version carries none and can never be recovered, so it is counted as the PRE-FIX
    WINDOW with its own first/last instants. Persisting the field reaches none of them -- which
    is exactly why this is a permanent line and not a migration (t-37b8e0c562 d).
    """
    root = delivery_root(home)
    rows = [r for r in _list(root, SETTLED_DIR) if r.get("reason") == STATUS_DETAIL_QUEUE_FULL]
    by_kind: dict[str, int] = {}
    persisted = 0
    window: list[int] = []
    for record in rows:
        kind = record.get("limit_kind")
        if kind in RENDERABLE_LIMIT_KINDS:
            persisted += 1
            by_kind[str(kind)] = by_kind.get(str(kind), 0) + 1
        else:
            klass = record.get("limit_class")
            key = f"class:{klass}" if klass else REFUSAL_SCHEMA_V1_UNKINDED
            by_kind[key] = by_kind.get(key, 0) + 1
            window.append(int(record.get("updated_at") or record.get("created_at") or 0))
    return {
        "queue_full": len(rows),
        "limit_kind_persisted": persisted,
        "cap_unknown": len(rows) - persisted,
        "pre_fix_first_ns": min(window) if window else None,
        "pre_fix_last_ns": max(window) if window else None,
        "by_kind": dict(sorted(by_kind.items())),
    }


def refusal_kind_census_line(census: dict[str, Any]) -> str:
    """The PERMANENT one-line census (t-37b8e0c562 d), never a bare total.

    ``queue_full N · limit_kind persisted k · cap-unknown (pre-fix window) N-k, first .. last``
    -- so the reader can always tell how much of N is a fact and how much is a window.
    """
    total = int(census.get("queue_full") or 0)
    persisted = int(census.get("limit_kind_persisted") or 0)
    unknown = int(census.get("cap_unknown") or 0)
    if unknown:
        first = _iso_instant(census.get("pre_fix_first_ns"))
        last = _iso_instant(census.get("pre_fix_last_ns"))
        window = f"first {first} .. last {last}"
    else:
        window = "no window"
    return (f"queue_full {total} · limit_kind persisted {persisted} · "
            f"cap-unknown (pre-fix window) {unknown}, {window}")


def _iso_instant(ns: Any) -> str:
    if not ns:
        return "unknown"
    return datetime.fromtimestamp(int(ns) / 1e9, UTC).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"


def fleet_refusal_census(root_home: str | os.PathLike[str]) -> dict[str, Any]:
    """Every spool's refusal census, summed -- the numbers the permanent line prints."""
    total = 0
    persisted = 0
    firsts: list[int] = []
    lasts: list[int] = []
    by_kind: dict[str, int] = {}
    for _seat, home in spool_homes(root_home):
        seat = refusal_kind_census(home)
        total += int(seat["queue_full"])
        persisted += int(seat["limit_kind_persisted"])
        if seat.get("pre_fix_first_ns"):
            firsts.append(int(seat["pre_fix_first_ns"]))
        if seat.get("pre_fix_last_ns"):
            lasts.append(int(seat["pre_fix_last_ns"]))
        for key, count in (seat.get("by_kind") or {}).items():
            by_kind[key] = by_kind.get(key, 0) + int(count)
    return {
        "queue_full": total,
        "limit_kind_persisted": persisted,
        "cap_unknown": total - persisted,
        "pre_fix_first_ns": min(firsts) if firsts else None,
        "pre_fix_last_ns": max(lasts) if lasts else None,
        "by_kind": dict(sorted(by_kind.items())),
    }


def fleet_refusal_census_line(root_home: str | os.PathLike[str]) -> str:
    """The PERMANENT fleet-wide refusal census line (t-37b8e0c562 d)."""
    return refusal_kind_census_line(fleet_refusal_census(root_home))


def stranded_breakdown(census: dict[str, Any]) -> str:
    """``seat:stranded`` for every seat with a non-zero count, sorted, or ``none``."""
    parts = [
        f"{seat}:{int(data.get('stranded') or 0)}"
        for seat, data in sorted((census.get("seats") or {}).items())
        if int(data.get("stranded") or 0)
    ]
    return ",".join(parts) or "none"


def check_capacity(
    home: str | os.PathLike[str],
    *,
    target_profile: str,
    sender_profile: str,
) -> None:
    """Raise :class:`QueueFullError` if one more delivery would exceed a cap.

    Admission checks capacity *before* it reserves an idempotency row, and an
    overflow may take no reservation at all -- so the check has to be reachable
    without :func:`admit`'s write.
    """
    with _locked(home) as root:
        now_ns = time.time_ns()
        pending_target = _pending(root, target_profile=target_profile)
        if pending_target >= max_per_profile():
            raise QueueFullError(
                target_profile,
                limit_kind=LIMIT_PER_PROFILE,
                limit=max_per_profile(),
                producer="tools.bot_delivery_queue:check_capacity",
                measured=pending_target,
                store=str(root),
                as_of_ns=now_ns,
            )
        pending_sender = _pending(root, target_profile=target_profile,
                                  sender_profile=sender_profile)
        if pending_sender >= max_per_sender():
            raise QueueFullError(
                target_profile,
                limit_kind=LIMIT_PER_SENDER,
                limit=max_per_sender(),
                producer="tools.bot_delivery_queue:check_capacity",
                measured=pending_sender,
                store=str(root),
                as_of_ns=now_ns,
            )


def queue_depth(home: str | os.PathLike[str], target_profile: str | None = None) -> int:
    """Number of not-yet-terminal records (optionally for one profile)."""
    with _locked(home) as root:
        return _pending(root, target_profile=target_profile)


# --------------------------------------------------------------------------
# sender-visible FAILURE for a record that expired unread (card t_8a7a47d7 b)
# --------------------------------------------------------------------------
#: Producer origin of an undelivered notice. Not a profile: no reply is routed
#: to it, and the drainer never files a notice about a notice.
EXPIRED_NOTICE_SENDER = "bot-delivery-drainer"


def notice_expired_to_sender(record, **kwargs):
    """The ONE failure notice owed to a sender for an expired record.

    Filed by :mod:`tools.bot_delivery_notices`, which owns the message text, the
    idempotency key and the live-context fallback. The name stays HERE as a thin seam:
    the gateway's expiry hook and the tests resolve -- and monkeypatch -- it on this
    module, and the notices module keeps this one inside its line cap.
    """
    from tools import bot_delivery_notices

    return bot_delivery_notices.notice_expired_to_sender(record, **kwargs)


def notice_lease_lost_to_sender(record, **kwargs):
    """The ONE truth-telling notice owed to a sender for a lost lease (ruling A5)."""
    from tools import bot_delivery_notices

    return bot_delivery_notices.notice_lease_lost_to_sender(record, **kwargs)


# --------------------------------------------------------------------------
# envelope construction (§1.2/§1.3)
# --------------------------------------------------------------------------
def retryable(envelope: dict[str, Any]) -> bool:
    """Whether the *sender* may retry this failed send as-is.

    Derived from the envelope reason only; unrelated to ``retry_action()``
    (the receiver's own agent auto-retry), which must never be derived from it.
    """
    if envelope.get("result") != RESULT_FAILED:
        return False
    return envelope.get("reason") in RETRYABLE_REASONS


def build_envelope(
    record: dict[str, Any],
    *,
    send_id: str | None = None,
    busy: bool | None = None,
    waited_seconds: float = 0.0,
    replayed: bool = False,
    holder: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Build the 24-field sender-visible envelope for a durable record.

    ``busy`` defaults to what the record's own ``status_detail`` asserts, so a
    replayed envelope cannot contradict the cause it prints (VERIFICATION D7)
    and a receipt for a free-slot backlog never claims the slot was held (D2).
    ``holder`` is the OBSERVED holder of a held slot — a call-time observation like
    ``waited_seconds``, never persisted (§2) and never part of ``status_detail``, which
    ``busy_from_detail`` derives ``busy`` from by equality. Unknown ⇒ ``None``, never ``{}``.
    """
    status = record.get("status") or STATUS_QUEUED
    if busy is None:
        busy = busy_from_detail(record)
    result = _result_for_status(status)
    reason = record.get("reason")
    is_retryable = result == RESULT_FAILED and reason in RETRYABLE_REASONS
    retry_after: float | None = None
    if is_retryable and reason == "queue_full":
        retry_after = QUEUE_FULL_RETRY_AFTER_SECONDS
    elif is_retryable:
        retry_after = record.get("retry_after_seconds")

    if record.get("status_detail") == STATUS_DETAIL_LIVE_OWNER:
        detail: str | None = DETAIL_HELD_LIVE
    elif status == STATUS_EXPIRED:
        detail = record.get("status_detail") or expired_detail()
    elif status == STATUS_AMBIGUOUS:
        detail = unknown_detail(record.get("idempotency_key"))
    elif reason == "queue_full":
        # Report the cap that ACTUALLY refused the send (VERIFICATION D6), and ONLY from what
        # the record persisted: a row with no ``limit_kind`` renders ``cap unknown (field not
        # persisted at write)``. It used to fall back to the per-profile reading -- a specific
        # value derived from absence, and the reason an operator raised the wrong limit twice
        # (t-37b8e0c562).
        detail = queue_full_detail(
            limit_kind=record.get("limit_kind"), limit=record.get("limit"))
    elif result == RESULT_RECEIPT:
        detail = DETAIL_RECEIPT
    else:
        detail = None

    envelope = {
        "object": OBJECT_NAME,
        "result": result,
        "status": status,
        "status_detail": record.get("status_detail"),
        "send_id": send_id or uuid.uuid4().hex,
        "delivery_id": record.get("delivery_id"),
        "idempotency_key": record.get("idempotency_key"),
        "replayed": bool(replayed),
        "peer": record.get("peer"),
        "profile": record.get("target_profile"),
        "session_id": record.get("target_session_id"),
        "queue_position": (
            record.get("queue_position") if status == STATUS_QUEUED else None
        ),
        "attempts": int(record.get("attempts", 0)),
        "queued_seconds": round(queued_seconds(record), 3),
        "waited_seconds": float(waited_seconds),
        "busy": bool(busy),
        "retryable": is_retryable,
        "retry_after_seconds": retry_after,
        "reply": record.get("reply") if result == RESULT_DELIVERED else None,
        "error": (
            record.get("error")
            if result in (RESULT_FAILED, RESULT_REFUSED)
            else None
        ),
        "reason": (
            reason if result in (RESULT_FAILED, RESULT_REFUSED) else None
        ),
        "detail": detail,
        "at": int(time.time()),
        "holder": holder or None,
    }
    return {field: envelope[field] for field in ENVELOPE_FIELDS}


def build_receipt(
    record: dict[str, Any],
    *,
    busy: bool | None = None,
    replayed: bool = False,
    waited_seconds: float | None = None,
    holder: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """The acceptance receipt for a queued delivery (``result: receipt``).

    ``busy`` is the OBSERVED slot state (VERIFICATION D2): a receipt handed out
    while the target's turn slot is free must not report it as held. ``holder`` is the
    OBSERVED holder of a held slot (§2): it rides the envelope's ``holder`` field AND a
    fragment appended at the END of the human ``detail``, because the Desktop forwards only
    ``data.reason`` and the refusal TEXT — the text is the channel that reaches a sender.
    An unknown holder appends nothing, so every live substring survives verbatim.
    """
    waited = receipt_after_seconds() if waited_seconds is None else waited_seconds
    envelope = build_envelope(
        record,
        send_id=uuid.uuid4().hex,
        busy=busy,
        waited_seconds=waited,
        replayed=replayed,
        holder=holder,
    )
    envelope["result"] = RESULT_RECEIPT
    envelope["detail"] = build_notification_text(record)
    if holder:
        # Lazy: tools.bot_relay imports this module at module level (a top-level back-import
        # would be a cycle), and the wording lives there so receipt and refusal cannot drift.
        from tools.bot_relay import holder_fragment

        fragment = holder_fragment(holder)
        if fragment:
            envelope["detail"] = f"{envelope['detail']} — {fragment}" if envelope["detail"] else fragment
    if record.get("status") != STATUS_RUNNING:
        envelope["attempts"] = 0
    return envelope


def build_delivered_envelope(
    record: dict[str, Any], *, replayed: bool = False, waited_seconds: float = 0.0
) -> dict[str, Any]:
    return build_envelope(
        record, busy=False, waited_seconds=waited_seconds, replayed=replayed
    )
