"""Which store serves a hosted Group Chat, and the one merged room view every surface reads (WA-19).

A room lives in exactly one place. Either the session store (``state.db``) of the home whose gateway
owns it, or the root ``shared-state.db`` for a room only a standalone backend holds. The gateway
IMPORTS standalone rooms into ``state.db`` at start (``gateway/hosted_rooms_gateway_import.py``) and
leaves the source row fenced, so a surface that reads ``hosted_rooms.default_db_path()`` alone
reports a room the gateway is actively driving as absent or ``worker: down``. Measured live before
this module: three gateway-owned rooms read ``worker: down`` / ``lease_age_s`` in the millions, and
``hermes groups send`` refused every one of them with ``AuthorityConflictError``.

So the resolution lives here, once, and the three surfaces that need it — ``hermes groups``
(``hermes_cli/subcommands/groups.py``), the API shelf (``gateway/platforms/api_server_rooms.py``)
and scheduled delivery (``cron/scheduler_delivery_room.py``) — call it instead of each guessing.
The rule is the one the gateway's own forwarding uses (``tui_gateway/methods_groups_forward.py``):
a room is served by the session store whose gateway holds its owner entry; a standalone room the
gateway has not imported is served by the standalone store; and a standalone room that WAS imported
is served by the root home's session store, never by its frozen source copy.
"""

from __future__ import annotations

import logging
import sqlite3
from contextlib import closing
from pathlib import Path
from typing import Any, Optional

logger = logging.getLogger(__name__)

#: Owner claim a gateway writes for each room it drives (``gateway/session_hosted_service.py``).
OWNER_KEY_PREFIX = "gateway.hosted.owner.v1:"


def room_stores(profile: Optional[str] = None) -> tuple[Path, Path]:
    """``(session store, standalone store)`` for ``profile`` (``None``: the calling home)."""
    from gateway.hosted_rooms import default_db_path
    from hermes_constants import get_hermes_home
    if profile:
        from hermes_cli.profiles import get_profile_dir
        home = Path(get_profile_dir(profile))
    else:
        home = Path(get_hermes_home())
    return home / "state.db", Path(default_db_path())


def session_stores(profile: Optional[str] = None) -> list[Path]:
    """Every store a room can be OWNED in, most authoritative first.

    The root home's ``state.db`` comes first: it is the only store the gateway imports standalone
    rooms into and the one the multiplexer serves, so a room lives there whatever profile's shell
    is asking. The calling profile's own store is second — a room a profile's private gateway
    created is owned there and nowhere else. On a multiplex install ``HERMES_HOME`` is the
    secondary profile, which is exactly why reading it alone found 0 of 5 rooms.
    """
    session_store, standalone_store = room_stores(profile)
    stores = [session_store]
    root_store = standalone_store.with_name("state.db")
    if root_store != session_store:
        stores.append(root_store)
    return stores


def served_room_ids(store: Path) -> set[str]:
    """Every room ``store``'s gateway owns and drives (its owner-claim entries)."""
    from gateway.hosted_rooms import _read_connection
    store = Path(store)
    if not store.is_file():
        return set()
    try:
        with closing(_read_connection(store)) as conn:
            rows = conn.execute("SELECT key FROM state_meta WHERE key LIKE ?", (OWNER_KEY_PREFIX + "%",))
            return {str(row[0])[len(OWNER_KEY_PREFIX):] for row in rows}
    except sqlite3.Error as exc:  # a store predating the owner table reads as "owns nothing"
        logger.debug("hosted rooms: %s has no readable owner table (%s)", store, exc)
        return set()


def serves_room(store: Path, room_id: str) -> bool:
    """Whether ``store`` holds ``room_id`` AND its gateway owns it: only then does a write land in
    the room a view sees."""
    from gateway.hosted_rooms import probe_hosted_room
    store = Path(store)
    if not store.is_file() or str(room_id) not in served_room_ids(store):
        return False
    try:
        return bool(probe_hosted_room(store, room_id=room_id))
    except (OSError, sqlite3.Error):
        return False


def find_room_store(room_id: str, profile: Optional[str] = None) -> Optional[Path]:
    """The store whose worker serves ``room_id``, or ``None`` when this install has no such room.

    Every candidate session store is asked, the ROOT home's first, so a room answers the same
    from a bot seat's shell as from the root. A handed room resolves to its fenced source copy
    only when no session store serves it: that copy refuses every write loudly ("managed by
    another gateway"), which is the honest answer and never acknowledges a message the owner
    would not see.
    """
    from gateway.hosted_rooms import probe_hosted_room
    from gateway.hosted_rooms_gateway_import import handed_room_ids

    standalone_store = room_stores(profile)[1]
    for store in session_stores(profile):
        if serves_room(store, room_id):
            return store
    if not standalone_store.is_file():
        return None
    try:
        if not probe_hosted_room(standalone_store, room_id=room_id):
            return None
    except (OSError, sqlite3.Error):
        return None
    return standalone_store


def standalone_holder(room_id: str, profile: Optional[str] = None) -> Optional[str]:
    """Where the STANDALONE store says ``room_id`` lives: ``"gateway"`` (handed to a gateway's
    store), ``"local"`` (only a standalone backend drives it) or ``None`` (not a standalone room).

    A "local" room must never be forwarded to a gateway: the owner does not hold it and refuses
    ``groups.*`` on it, which is how a live gateway turned a CLI ``state`` into
    ``permission_denied`` on ``room-platform-strategy``.
    """
    from gateway.hosted_rooms import _read_connection
    from gateway.hosted_rooms_gateway_import import handoff_gateway_id

    standalone_store = room_stores(profile)[1]
    if not standalone_store.is_file():
        return None
    try:
        with closing(_read_connection(standalone_store)) as conn:
            row = conn.execute("SELECT authority_gateway_id FROM hosted_rooms WHERE room_id=?",
                               (room_id,)).fetchone()
    except (OSError, sqlite3.Error):
        return None
    if row is None:
        return None
    return "gateway" if str(row[0]) == handoff_gateway_id() else "local"


def merged_rooms(
    profile: Optional[str] = None, *, include_disbanded: bool = False
) -> list[tuple[Path, dict[str, Any]]]:
    """Every live hosted room on this install, as ``(store that serves it, room row)``.

    The session store's owned rooms come first, then the standalone rooms no gateway imported.
    Ordered newest-change-first, the order ``list_rooms`` uses, so a page taken from the front is
    a stable page of the merged list. Bounded by the store's own ``MAX_ACTIVE_ROOMS``.
    """
    from gateway.hosted_rooms import MAX_ROOM_LIST_LIMIT, list_rooms

    standalone_store = room_stores(profile)[1]
    merged: list[tuple[Path, dict[str, Any]]] = []
    seen: set[str] = set()
    for session_store in session_stores(profile):
        owned = served_room_ids(session_store)
        if not owned:
            continue
        try:
            for room in list_rooms(session_store, include_disbanded=include_disbanded,
                                   limit=MAX_ROOM_LIST_LIMIT):
                room_id = str(room.get("room_id"))
                if room_id not in owned:
                    continue  # an imported leftover the gateway never claimed has no driver
                if room_id in seen:
                    continue
                seen.add(room_id)
                merged.append((session_store, room))
        except (OSError, sqlite3.Error) as exc:
            logger.warning("hosted rooms: could not read %s (%s)", session_store, exc)
    if standalone_store.is_file():
        from gateway.hosted_rooms_gateway_import import handed_room_ids
        handed = handed_room_ids(standalone_store)
        try:
            for room in list_rooms(standalone_store, include_disbanded=include_disbanded,
                                   limit=MAX_ROOM_LIST_LIMIT):
                room_id = str(room.get("room_id"))
                if room_id in handed or room_id in seen:
                    continue
                seen.add(room_id)
                merged.append((standalone_store, room))
        except (OSError, sqlite3.Error) as exc:
            logger.warning("hosted rooms: could not read %s (%s)", standalone_store, exc)
    merged.sort(key=lambda item: float(item[1].get("updated_at") or 0.0), reverse=True)
    return merged


def page(rooms: list[Any], *, offset: int, limit: int) -> tuple[list[Any], Optional[int]]:
    """One page of ``rooms`` and the offset that continues it (``None`` on the last page)."""
    offset = max(0, int(offset))
    limit = max(1, int(limit))
    window = rooms[offset:offset + limit]
    next_offset = offset + limit if len(rooms) > offset + limit else None
    return window, next_offset
