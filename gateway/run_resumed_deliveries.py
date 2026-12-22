"""Peer-delivery claims held by a turn the restart interrupted, settled by the process that resumes it.

A peer delivery is claimed by the gateway process whose turn reads it. If that process exits
mid-turn (restart, crash), the claim names a dead pid, and the delivery sweep correctly refuses
to treat it as live. But the restarted gateway RESUMES the interrupted session turn from the
transcript and answers the message — so the old sweep outcome ("ambiguous: the payload MAY have
been read; ask the sender to replay") is wrong in both directions: it reports uncertainty the
process itself can resolve, and it leaves the delivery with no record of the answer that was
actually produced.

The fix is to hand the claim to the resuming process at the moment it schedules the resume
(``adopt_for_resumed_session``) and settle it with the resumed turn's own result
(``settle_for_resumed_session``). A claim adopted this way is never seen as orphaned: its pid is
the live gateway, and the resumed turn's reply is recorded as the delivery's reply.
"""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Any

logger = logging.getLogger("gateway.run")

_ADOPTED_ATTR = "_adopted_delivery_claims"


def _spooled_lanes(root_home: Path) -> list[tuple[str, Path]]:
    """(lane, lane_home) for every lane that already carries a delivery spool."""
    from bots.roster_probe import _delivery_homes, _hermes_root
    from tools import bot_delivery_queue as delivery_queue

    return [
        (name, lane_home)
        for name, lane_home in _delivery_homes(_hermes_root(root_home))
        if delivery_queue.has_spool(lane_home)
    ]


def adopt_for_resumed_session(runner: Any, session_id: str) -> list[tuple[str, str]]:
    """Adopt every open peer-delivery claim for ``session_id`` into this process.

    Called from the resume scheduler BEFORE the resumed turn is spawned, so the sweep can never
    observe the old dead pid and settle the record ambiguous while the resume is in flight.
    Remembers the adopted (home, delivery_id) pairs on the runner, keyed by session id, for
    :func:`settle_for_resumed_session`. Never raises.
    """
    if not session_id:
        return []
    adopted: list[tuple[str, str]] = []
    try:
        from hermes_constants import get_process_hermes_home
        from tools import bot_delivery_queue as delivery_queue

        for _lane, lane_home in _spooled_lanes(Path(get_process_hermes_home())):
            try:
                ids = delivery_queue.adopt_resumed_claims(lane_home, session_id=session_id)
            except Exception:
                logger.debug("delivery claim adoption failed for lane %s", lane_home, exc_info=True)
                continue
            adopted.extend((str(lane_home), delivery_id) for delivery_id in ids)
        if adopted:
            claims = getattr(runner, _ADOPTED_ATTR, None)
            if claims is None:
                claims = {}
                setattr(runner, _ADOPTED_ATTR, claims)
            claims.setdefault(str(session_id), []).extend(adopted)
            logger.info(
                "Adopted %d peer-delivery claim(s) for resumed session %s",
                len(adopted), session_id,
            )
    except Exception:
        logger.debug("resumed-delivery adoption failed for session %s", session_id, exc_info=True)
        return []
    return adopted


def settle_for_resumed_session(
    runner: Any, session_id: str, *, delivered: bool, reply: str = "", error: str = "",
) -> int:
    """Settle the claims :func:`adopt_for_resumed_session` took for ``session_id``.

    ``delivered`` is the resumed turn's own outcome: True writes the turn's reply onto the
    record, False terminalises it ``failed`` with the turn's error. Returns how many records
    settled. Never raises.
    """
    claims = getattr(runner, _ADOPTED_ATTR, None) or {}
    adopted = claims.pop(str(session_id), None) if session_id else None
    if not adopted:
        return 0
    from tools import bot_delivery_queue as delivery_queue

    by_home: dict[str, list[str]] = {}
    for home, delivery_id in adopted:
        by_home.setdefault(home, []).append(delivery_id)
    settled = 0
    for home, ids in by_home.items():
        settled += len(delivery_queue.settle_resumed_deliveries(
            home, ids, delivered=delivered, reply=reply, error=error,
        ))
    logger.info(
        "Settled %d adopted peer-delivery claim(s) for resumed session %s (%s)",
        settled, session_id, "delivered" if delivered else "failed",
    )
    return settled
