"""Embedded kanban dispatcher: settings resolution and per-tick board work.

``GatewayKanbanWatchersMixin._kanban_dispatcher_watcher`` owns the loop,
the singleton lock and the health telemetry; everything that only needs the
``kanban_db`` module and the resolved settings lives here.
"""

from __future__ import annotations

import contextlib
import sqlite3
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Optional

from gateway.kanban_watchers_common import _board_slugs, _cap_int, _positive_int_setting, logger

# The reserved key of ``kanban.max_spawn_by_board`` that names the ceiling for
# every board the map does NOT name. One definition lives in the budget module
# (``hermes_cli.kanban_db_dispatch``) because the MEASUREMENT reads the same key
# the ENFORCEMENT resolves: two spellings of it would let a dry-run report a
# budget the gateway never applies.
from hermes_cli.kanban_db_dispatch import DEFAULT_CEILING_KEY


def _kbc():
    from hermes_cli import kanban_db_connect
    return kanban_db_connect


def _kbd():
    from hermes_cli import kanban_db_dispatch
    return kanban_db_dispatch


def host_budget_shares(free: Optional[int], boards_in_order: list) -> dict:
    """How many new workers each board may start this tick, from one budget.

    ``free`` is the host-wide free slot count at the start of the tick;
    ``None`` (no cap derived, or the count could not be read) hands out no
    shares at all, so a caller keeps its whole-budget behaviour instead of
    allocating slots nobody proved were free. Every board with startable work
    takes ONE guaranteed slot in visit order until the budget is gone; the
    remainder goes to the board visited first, which keeps the head of line
    ranked first inside a tick without letting it eat the whole budget.
    """
    if free is None or not boards_in_order:
        return {}
    shares: dict[str, int] = {}
    remaining = int(free)
    for slug in boards_in_order:
        if remaining <= 0:
            break
        shares[slug] = 1
        remaining -= 1
    if remaining > 0:
        head = boards_in_order[0]
        shares[head] = shares.get(head, 0) + remaining
    return shares


def host_budget_shares_by_ceiling(
    free: Optional[int], boards_in_order: list, ceilings: Optional[dict] = None
) -> dict:
    """``host_budget_shares`` with per-board ``kanban.max_spawn_by_board`` ceilings.

    The remainder is handed out by ascending CEILING: a board that named a
    ceiling may not be given more than it can use, so the surplus flows to the
    next board instead of being stranded on the head (which is what left a
    capped board below its own ceiling while the capped head held the rest). An
    unnamed board has no ceiling, so the surplus still reaches it; with no
    ceilings configured every board is unbounded, the ordering reduces to the
    visit order, and the allocation is the historical one exactly (the head
    takes the whole remainder).
    """
    if free is None or not boards_in_order:
        return {}
    caps = dict(ceilings or {})
    shares: dict[str, int] = {}
    remaining = int(free)
    for slug in boards_in_order:
        if remaining <= 0:
            break
        shares[slug] = 1
        remaining -= 1
    if remaining <= 0:
        return shares
    position = {slug: index for index, slug in enumerate(boards_in_order)}
    # Ascending ceiling, then visit order: the most constrained board is served
    # first, the head wins ties (and therefore takes an unbounded remainder).
    by_ceiling = sorted(
        boards_in_order,
        key=lambda slug: (caps.get(slug, float("inf")), position[slug]),
    )
    for slug in by_ceiling:
        if remaining <= 0:
            break
        allocated = shares.get(slug, 0)
        ceiling = caps.get(slug)
        room = remaining if ceiling is None else max(int(ceiling) - allocated, 0)
        give = min(remaining, room)
        if give > 0:
            shares[slug] = allocated + give
            remaining -= give
    return shares


def order_boards_by_head_priority(priorities: dict) -> list:
    """Boards in visit order: head-of-line priority first, ties by board name.

    ``priorities`` maps a board slug to the priority of the card that board
    would spawn next (``None`` when nothing on it could be started). Rankless
    boards sort LAST but are never dropped — reclaim, promotion, decomposition
    and health bookkeeping is board-local, so every board still gets its tick.
    """
    ranked = sorted(
        (slug for slug, priority in priorities.items() if priority is not None),
        key=lambda slug: (-int(priorities[slug]), slug),
    )
    unranked = sorted(slug for slug, priority in priorities.items() if priority is None)
    return ranked + unranked


def host_budget_shares_by_priority(
    free: Optional[int], cards: list, capacities: Optional[dict] = None
) -> dict:
    """Allocate the free host budget by GLOBAL CARD PRIORITY, with a per-board FLOOR.

    ``cards`` is one ``(priority, slug)`` pair per startable card on every board
    that has work, supplied board-by-board in VISIT order (``board_visit_order``:
    head-of-line rank, rotated inside a priority band) and, within a board, in
    that board's own dispatch order.

    **FLOOR pass — no board is starved.** Every board holding claimable work is
    guaranteed ONE slot before the fill, bounded by ``free`` and by that board's
    own remaining capacity, handed out in best-card priority order when ``free``
    is smaller than the number of waiting boards. Without it, a board whose whole
    queue sits a band lower than a neighbour's deep queue never runs at all: the
    fill would serve the neighbour until ``free`` was gone.

    **FILL pass — the rest goes by global priority.** Band by band, highest
    ``priority`` first, handing out the remaining slots ONE AT A TIME, round-robin
    across the boards that still have cards in the band — so a 999999 card on ANY
    board outranks every 999000 card on every board, and equal-priority work is
    interleaved between boards instead of one board's whole queue being served
    first (that interleave is what makes the rotation tie-break in
    ``board_visit_order`` real). A board never takes more than it can still use:
    ``capacities[slug]`` is its per-board ceiling (``kanban.max_spawn_by_board``
    or ``kanban.max_spawn``) minus what is already running on it, so a board at
    its ceiling neither consumes nor strands slots further down the list.
    ``None`` means unbounded.

    This is the fix for the rotation defect: the old allocation gave one
    guaranteed slot per board in ROTATION order and the whole remainder to the
    rotation head, so ``with_work[0]`` — not the priority column — chose who took
    the bulk. Boards that draw no slot are simply absent from the result; the
    per-board dispatch records that as ``deferred_host_capped``, never a silent
    idle.
    """
    if free is None or not cards:
        return {}
    caps = dict(capacities or {})
    # Preserve the caller's (rotated board) order for the round-robin and the
    # floor's tie-break, and count each board's cards inside each priority band.
    band_order: dict[int, list] = {}
    counts: dict[tuple, int] = {}
    best: dict[str, int] = {}
    for priority, slug in cards:
        band = int(priority)
        slots = band_order.setdefault(band, [])
        if slug not in slots:
            slots.append(slug)
        counts[(band, slug)] = counts.get((band, slug), 0) + 1
        if slug not in best or band > best[slug]:
            best[slug] = band

    shares: dict[str, int] = {}
    remaining = int(free)

    def _room(slug: str) -> bool:
        cap = caps.get(slug)
        if cap is None:
            return True
        return shares.get(slug, 0) < max(int(cap), 0)

    # FLOOR: one slot per board with claimable work, best card first. Sorting is
    # stable, so boards sharing a priority band keep the caller's visit order
    # (the rotation) as the tie-break.
    for slug in sorted((s for s, p in best.items()), key=lambda s: -best[s]):
        if remaining <= 0:
            break
        if not _room(slug):
            continue
        shares[slug] = shares.get(slug, 0) + 1
        remaining -= 1
        counts[(best[slug], slug)] -= 1

    # FILL: the remaining budget, band by band from the top.
    for band in sorted(band_order, reverse=True):
        slugs = band_order[band]
        while remaining > 0:
            progressed = False
            for slug in slugs:
                if remaining <= 0:
                    break
                left = counts.get((band, slug), 0)
                if left <= 0:
                    continue
                if not _room(slug):
                    continue
                shares[slug] = shares.get(slug, 0) + 1
                counts[(band, slug)] = left - 1
                remaining -= 1
                progressed = True
            if not progressed:
                break
    return shares


_CORRUPT_DB_MARKERS = ("file is not a database", "database disk image is malformed")


@dataclass
class _DispatcherSettings:
    """``kanban.*`` dispatch settings, resolved at boot.

    The concurrency caps (``max_spawn``, ``max_in_progress``,
    ``max_in_progress_per_profile``) are re-read every tick by
    :meth:`_KanbanDispatcher.refresh_caps`; everything else needs a restart.
    """

    interval: float
    max_spawn: Any
    max_in_progress: Optional[int]
    failure_limit: int
    stale_timeout_seconds: int
    reconcile_orphans: bool
    default_assignee: Optional[str]
    max_in_progress_per_profile: Optional[int]
    lane_fair_spawn: bool = True
    designated_pool_reserve: int = 1
    # Per-board spawn ceilings (board slug -> positive int) from
    # ``kanban.max_spawn_by_board``. A board named here uses its own ceiling
    # instead of the global ``max_spawn``; every other board keeps ``max_spawn``.
    max_spawn_by_board: dict = field(default_factory=dict)

    def max_spawn_for_board(self, slug: str) -> Any:
        """The spawn ceiling to apply to *slug* this tick.

        Resolution lives here, at the per-tick call site, so the budget function
        (``_tick_spawn_budget``) stays pure and every board agrees on the
        precedence:

        1. a board the map NAMES uses its own value;
        2. a board the map does not name uses the map's ``default`` arm when it
           declares one — and ``default: 0`` therefore means "a board this map
           does not name draws no slots", which is the only way to bound a board
           that is not yet in the map;
        3. only a map that declares no ``default`` arm keeps the global
           ``kanban.max_spawn``, which is the historical behaviour (kept so an
           existing map cannot change the look of a board it never named).

        The root board's slug is literally ``default``, so it resolves through
        arm 1 with the very number arm 2 would give it: the value means the same
        thing whether it is reached as a name or as the fallback.
        """
        if slug in self.max_spawn_by_board:
            return self.max_spawn_by_board[slug]
        if DEFAULT_CEILING_KEY in self.max_spawn_by_board:
            return self.max_spawn_by_board[DEFAULT_CEILING_KEY]
        return self.max_spawn


def _parse_max_spawn_by_board(kanban_cfg: dict, kb: Any) -> dict:
    """Parse ``kanban.max_spawn_by_board``: board slug -> ceiling, plus ``default``.

    A board the map NAMES takes its own ceiling. A board the map does not name
    takes the map's ``default`` arm when it declares one; only a map with no
    ``default`` arm leaves it on the global ``kanban.max_spawn``. So the
    ``default`` key is how a host bounds a board nobody has named yet — the hole
    that let a fourth board draw the whole global ceiling — and ``default: 0``
    means "a board this map does not name draws no slots".

    ``0`` is legal ONLY for the ``default`` key. A NAMED board's ceiling must
    still be a positive integer: a named board at 0 is a typo or a lever already
    covered by ``dispatch: off``, and a typo must never silently disarm a board.
    The rejection rule and the zero-means-none rule are therefore not the same
    rule, which is why they are written as two branches.

    A non-mapping value, a value that is not an integer — a non-integral float
    such as ``2.5`` included, never truncated, and a non-finite ``.inf``, which
    must never reach ``int()`` — a bool (an int subclass, not a ceiling), a
    negative value, an empty slug, and a slug that names no board in the
    inventory are each IGNORED with a warning: a typo must be visible, never
    fatal and never silently ineffective. ``default`` names no board, so it is
    exempt from the inventory check. An unreadable board inventory leaves the
    map as configured: an entry for a board nothing serves simply never matches,
    so a read failure can never drop a real ceiling.
    """
    raw = kanban_cfg.get("max_spawn_by_board")
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        logger.warning(
            "kanban dispatcher: kanban.max_spawn_by_board=%r is not a mapping; ignoring", raw
        )
        return {}
    known: Optional[set] = None
    try:
        known = {b.get("slug") or kb.DEFAULT_BOARD for b in kb.list_boards()}
    except Exception:  # an unreadable inventory is not fatal
        logger.debug(
            "kanban dispatcher: could not enumerate boards to validate max_spawn_by_board",
            exc_info=True,
        )
    parsed: dict[str, int] = {}
    for slug, value in raw.items():
        key = str(slug).strip()
        # A ceiling is an integer. A non-integral float (2.5) is a typo and
        # must never be truncated into a different, dispatch-governing cap; a
        # non-finite float (.inf/.nan) must never reach int() at all — that raises
        # OverflowError out of config resolution. A bool is an int subclass but not
        # a ceiling. All three are invalid, like any other unusable value.
        if isinstance(value, bool) or (isinstance(value, float) and not value.is_integer()):
            logger.warning(
                "kanban dispatcher: invalid kanban.max_spawn_by_board[%r]=%r; ignoring", slug, value
            )
            continue
        try:
            ceiling = int(value)
        except (TypeError, ValueError, OverflowError):
            logger.warning(
                "kanban dispatcher: invalid kanban.max_spawn_by_board[%r]=%r; ignoring", slug, value
            )
            continue
        if not key:
            logger.warning(
                "kanban dispatcher: kanban.max_spawn_by_board[%r]=%r must name a board (or the "
                "reserved 'default' key) with a ceiling; ignoring", slug, value
            )
            continue
        if key == DEFAULT_CEILING_KEY:
            # The fallback arm for every board the map does not name: a NEGATIVE
            # ceiling is not a thing, but 0 is the whole point of this key.
            if ceiling < 0:
                logger.warning(
                    "kanban dispatcher: kanban.max_spawn_by_board[%r]=%r must be a non-negative "
                    "integer (0 = a board this map does not name draws no slots); ignoring",
                    slug, value,
                )
                continue
        elif ceiling < 1:
            logger.warning(
                "kanban dispatcher: kanban.max_spawn_by_board[%r]=%r must name a board with a "
                "positive ceiling; ignoring and keeping the global max_spawn for it "
                "(0 is only meaningful for the reserved 'default' key)", slug, value
            )
            continue
        elif known is not None and key not in known:
            logger.warning(
                "kanban dispatcher: kanban.max_spawn_by_board names unknown board %r; ignoring", key
            )
            continue
        parsed[key] = ceiling
    if parsed:
        logger.info("kanban dispatcher: max_spawn_by_board=%s", parsed)
    return parsed


def _resolve_dispatcher_settings(
    kanban_cfg: dict, kb: Any, host_kanban_cfg: Optional[dict] = None
) -> _DispatcherSettings:
    """Parse and log the dispatcher settings in their established order.

    ``kanban_cfg`` is the ``kanban:`` block of the profile this gateway runs
    under. ``host_kanban_cfg`` overrides the ROOT (host) block read — for tests,
    and for a caller that already holds it; production leaves it ``None`` so the
    host block is read from the root config, whoever the gateway runs as.
    """
    try:
        interval = float(kanban_cfg.get("dispatch_interval_seconds", 60) or 60)
    except (ValueError, TypeError):
        logger.warning("kanban dispatcher: invalid dispatch_interval_seconds=%r, using default 60",
                       kanban_cfg.get("dispatch_interval_seconds"))
        interval = 60.0
    interval = max(interval, 1.0)  # sanity floor — tighter than this is a footgun

    # THE CEILING IS A HOST PROPERTY (card t_001338fa): the caps resolve from the
    # ROOT config as the baseline, narrowed per key by the profile this gateway
    # runs under, and never fall back to None (= unlimited) when that profile
    # carries no ``kanban:`` block. A dispatcher booted as a lane seat therefore
    # enforces the same ceiling as one booted as the root profile.
    #
    # The per-BOARD ceilings (``kanban.max_spawn_by_board``) are the same class
    # of property and were the remaining caller-owned arm: they were parsed from
    # the ACTIVE PROFILE's block and applied verbatim, so a lane seat could raise
    # one board above the host's ceiling. Both raw maps are parsed here for the
    # gateway's own warnings and board-inventory check; the narrow-only merge
    # (profile may lower a board, never raise it) belongs to the resolver, and
    # both enforcement and measurement read its one resolved map.
    kbd = _kbd()
    host_cfg = dict(host_kanban_cfg) if isinstance(host_kanban_cfg, dict) else kbd.host_kanban_config()
    host_cfg["max_spawn_by_board"] = _parse_max_spawn_by_board(host_cfg, kb)
    profile_cfg = dict(kanban_cfg) if isinstance(kanban_cfg, dict) else {}
    profile_cfg["max_spawn_by_board"] = _parse_max_spawn_by_board(profile_cfg, kb)
    caps = kbd.resolve_dispatch_caps(profile_cfg, host_cfg)
    max_spawn = caps["max_spawn"]
    logger.info(
        "kanban dispatcher: max_spawn=%s (host baseline max_spawn=%s, clamped_from_profile=%s)",
        max_spawn, caps["host_baseline"]["max_spawn"], caps["clamped_to_host"] or "none",
    )

    # Per-board overrides of the ceiling above (operator ask: skew bandwidth to
    # one board without a second host-wide dial), already resolved host-baseline +
    # profile-narrowed. Every other board keeps ``max_spawn``. The parser above
    # already named any board-cap line it dropped, so a live boot is not silent.
    max_spawn_by_board = caps["max_spawn_by_board"]

    # Cap simultaneously running tasks so slow workers don't pile up and time
    # out. Explicit config wins; otherwise a memory-derived default (unbounded
    # fan-out swap-thrashes small hosts), or the fail-closed host floor where
    # total memory can't be read — never None (card t_001338fa).
    configured_max_in_progress = _positive_int_setting(kanban_cfg, "max_in_progress")
    effective_max_in_progress = caps["max_in_progress"]
    if configured_max_in_progress is None:
        logger.info(
            "kanban dispatcher: kanban.max_in_progress unset for this caller; using "
            "host-resolved max_in_progress=%d "
            "(set kanban.max_in_progress in config.yaml to override)",
            effective_max_in_progress,
        )

    raw_failure_limit = kanban_cfg.get("failure_limit", kb.DEFAULT_FAILURE_LIMIT)
    try:
        failure_limit = int(raw_failure_limit)
    except (TypeError, ValueError):
        logger.warning("kanban dispatcher: invalid kanban.failure_limit=%r; using default %d",
                       raw_failure_limit, kb.DEFAULT_FAILURE_LIMIT)
        failure_limit = kb.DEFAULT_FAILURE_LIMIT
    if failure_limit < 1:
        logger.warning("kanban dispatcher: kanban.failure_limit=%r is below 1; using default %d",
                       raw_failure_limit, kb.DEFAULT_FAILURE_LIMIT)
        failure_limit = kb.DEFAULT_FAILURE_LIMIT

    # 0 disables stale detection.
    raw_stale = kanban_cfg.get("dispatch_stale_timeout_seconds", 0)
    try:
        stale_timeout_seconds = int(raw_stale or 0)
    except (TypeError, ValueError):
        logger.warning("kanban dispatcher: invalid kanban.dispatch_stale_timeout_seconds=%r; "
                       "disabling stale detection", raw_stale)
        stale_timeout_seconds = 0

    # Fallback profile for tasks created without an assignee (e.g. via the
    # dashboard). Empty (the schema default) keeps skipping them.
    # When set, the dispatcher applies it to unassigned ready tasks instead of skipping them indefinitely
    # (#27145). Empty string (the schema default) means "no fallback, keep skipping" — backward-compatible
    # with existing installs.
    default_assignee = (kanban_cfg.get("default_assignee") or "").strip() or None
    if default_assignee:
        logger.info("kanban dispatcher: default_assignee=%r (unassigned ready tasks "
                    "will route to this profile)", default_assignee)

    return _DispatcherSettings(
        interval=interval,
        max_spawn=max_spawn,
        max_in_progress=effective_max_in_progress,
        failure_limit=failure_limit,
        stale_timeout_seconds=stale_timeout_seconds,
        # Requeue 'running' cards with broken claim bookkeeping (zombie-card
        # reconciliation); false keeps orphans frozen for manual forensics.
        reconcile_orphans=bool(kanban_cfg.get("reconcile_orphans", True)),
        default_assignee=default_assignee,
        # Per-profile concurrency cap: no single profile's local model / API
        # quota / browser pool gets overwhelmed by a fan-out. Host baseline,
        # narrowed by this caller (card t_001338fa).
        max_in_progress_per_profile=caps["max_in_progress_per_profile"],
        # Per-board overrides of max_spawn (slug -> ceiling); unnamed boards keep
        # max_spawn. Resolved per tick by max_spawn_for_board().
        max_spawn_by_board=max_spawn_by_board,
    )


class _UntrustedCapRead(Exception):
    """This tick's config read cannot replace the live caps; the message names why."""


def _spawn_cap(raw: Any) -> Optional[int]:
    # bool is an int subclass, and ``max_spawn: yes`` is a typo, not a cap of 1.
    if raw is None or (isinstance(raw, int) and not isinstance(raw, bool)):
        return raw
    raise _UntrustedCapRead(f"kanban.max_spawn={raw!r} is not an integer")


def _positive_cap(key: str, raw: Any) -> Optional[int]:
    value = _cap_int(raw)
    if raw is not None and value is None:
        raise _UntrustedCapRead(f"kanban.{key}={raw!r} is not an integer >= 1")
    return value


_LIVE_CAP_PARSERS = {
    "max_spawn": _spawn_cap,
    "max_in_progress": lambda raw: _kbd().resolve_max_in_progress(_positive_cap("max_in_progress", raw)),
    "max_in_progress_per_profile": lambda raw: _positive_cap("max_in_progress_per_profile", raw),
}


def _live_caps(load_config) -> dict:
    """The three caps from a fresh config read; raises ``_UntrustedCapRead`` instead of guessing."""
    from hermes_cli.config import get_config_path, read_raw_config
    from hermes_cli.config_backend import config_cache_version_or_none
    from hermes_cli.config_read_errors import FailedConfigRead
    path = get_config_path()
    try:
        before = config_cache_version_or_none(path)
        raw, cfg = read_raw_config(), load_config()
        after = config_cache_version_or_none(path)
    except Exception as exc:  # health: allow BLE001 -- load_config can raise OSError/YAML/decode mid-write; the last good caps must keep serving
        raise _UntrustedCapRead(f"cannot load config: {exc}") from exc
    # Two reads: a save landing between them pairs one file's checks with another file's caps.
    # The signature catches a save that changed the bytes or the timestamps.
    if before != after:
        raise _UntrustedCapRead("config.yaml changed during the read")
    if isinstance(cfg, FailedConfigRead) or isinstance(raw, FailedConfigRead):
        raise _UntrustedCapRead("config.yaml could not be read")
    if not raw:
        raise _UntrustedCapRead("config.yaml is empty")
    kanban_cfg = cfg.get("kanban")
    # The loader ignores a bare ``kanban:`` (a file cut off mid-save), so check the file itself.
    if not isinstance(kanban_cfg, dict) or ("kanban" in raw and not isinstance(raw["kanban"], dict)):
        raise _UntrustedCapRead("the kanban section is not a mapping")
    # A truncate-then-restore of the same bytes inside one coarse-clock tick leaves the signature
    # unchanged, so the file the checks read must also vouch for the load: the loader never drops
    # a cap the file sets, and a load that did came from the truncated file. A key the managed
    # overlay sets (``null`` included) legitimately replaces the file's value, so it is exempt.
    from hermes_cli.managed_scope import load_managed_config
    managed_kanban = (load_managed_config() or {}).get("kanban")
    managed_keys = managed_kanban.keys() if isinstance(managed_kanban, dict) else ()
    raw_kanban = raw.get("kanban") or {}
    dropped = [key for key in _LIVE_CAP_PARSERS if key not in managed_keys
               and raw_kanban.get(key) is not None and kanban_cfg.get(key) is None]
    if dropped:
        raise _UntrustedCapRead(f"the load lost kanban.{dropped[0]} that config.yaml sets (a save interleaved it)")
    return {key: parse(kanban_cfg.get(key)) for key, parse in _LIVE_CAP_PARSERS.items()}


class _KanbanDispatcher:
    """Per-tick board work for the embedded dispatcher (runs in worker threads).

    Boards are enumerated every tick so a board created mid-run is picked up
    without a restart. Corrupt-looking board DBs are quarantined per
    fingerprint and retried after ``CORRUPT_BOARD_RETRY_AFTER_SECONDS``:
    transient WAL/open races can look like "malformed" for one tick.
    """

    CORRUPT_BOARD_RETRY_AFTER_SECONDS = 300

    def __init__(self, kb: Any, settings: _DispatcherSettings) -> None:
        self.kb = kb
        self.settings = settings
        self.disabled_corrupt_boards: dict[str, tuple[tuple[str, int | None, int | None], float]] = {}
        # The visit order starts one board further along after every tick: when
        # more boards have work than the host budget has free slots, the board
        # left out this tick is a different board next tick.
        self.rotation_cursor = 0
        # ``auto_decompose_tick`` hands every board the SAME host-wide allowance,
        # so its board order needs the same treatment under its OWN cursor: both
        # ticks run once per gateway tick, and sharing ``rotation_cursor`` would
        # advance the spawn tie-break twice per tick.
        self.decompose_rotation_cursor = 0
        self._cap_read_warned = False

    def refresh_caps(self, load_config) -> None:
        """Re-read the concurrency caps so a config edit applies on the next tick.

        A frozen boot snapshot meant editing ``kanban.max_in_progress`` needed a
        gateway restart, and a restart strands in-flight workers. A removed key
        returns to its boot meaning (``max_spawn`` unset, the memory-derived
        ``max_in_progress`` default, no per-profile cap). A read that cannot be
        trusted keeps every current cap: an unreadable or empty file (an editor
        mid-save truncates before it writes, and the loader's defaults would
        lift a ``max_spawn: 0`` pause), a ``kanban`` section that is not a
        mapping, or a cap that is not a valid number (a string ``max_spawn``
        made every tick raise). Warned once per bad stretch, not per tick.
        """
        try:
            live = _live_caps(load_config)
        except _UntrustedCapRead as exc:
            if not self._cap_read_warned:
                logger.warning("kanban dispatcher: cap re-read skipped (%s); keeping the current caps", exc)
                self._cap_read_warned = True
            return
        self._cap_read_warned = False
        for key, value in live.items():
            old = getattr(self.settings, key)
            if value != old:
                logger.info("kanban dispatcher: %s %s -> %s (config changed; applies without a restart)",
                            key, old, value)
                setattr(self.settings, key, value)

    def _board_slugs(self) -> list:
        """Boards the dispatcher may serve — estate/scratch boards are EXCLUDED.

        ``list_dispatch_boards`` is the dispatcher's OWN enumeration (card
        t_17c9c847): it drops a board whose ``board.json`` carries
        ``"dispatch": false`` at the source, so a rehearsal estate never reaches
        ``tick_once_for_board`` and its phantom cards are never spawned. When that
        reader is absent (a kb double) or faults, the plain list is filtered
        through the same chokepoint rather than visited whole — the estate half of
        the guard survives.
        """
        reader = getattr(self.kb, "list_dispatch_boards", None)
        if callable(reader):
            try:
                return [
                    b.get("slug") or self.kb.DEFAULT_BOARD
                    for b in reader()
                ]
            except Exception:
                pass
        slugs = _board_slugs(self.kb)
        enabled = getattr(self.kb, "board_dispatch_enabled", None)
        if not callable(enabled):
            # A kb object with neither method (a double, or an older surface):
            # there is no admission flag to read, so keep the plain list.
            return slugs
        out: list = []
        for slug in slugs:
            try:
                if enabled(slug):
                    out.append(slug)
            except Exception:
                continue  # unreadable admission = not admitted
        return out

    def decompose_board_order(self) -> list:
        """This tick's auto-decompose board order: each board a turn at the head.

        ``auto_decompose_tick`` spends ONE host-wide ``auto_decompose_per_tick``
        allowance across every board it visits. With a fixed order the first board
        holding triage work spends that whole allowance on every tick, so a board
        later in the list is decomposed only once the earlier board's triage queue
        drains — until then it looks idle rather than starved, with no refusal and
        no log line to show it. Rotating the starting offset gives every board a
        turn at the head of the shared budget.

        Nothing else moves: the cap stays host-wide (rotation decides who spends
        it, never how much), every board is still visited (a board with no triage
        work is a step in the loop, not a skip), and a single-board host returns
        its list untouched.
        """
        slugs = self._board_slugs()
        if len(slugs) < 2:
            return slugs
        offset = self.decompose_rotation_cursor % len(slugs)
        self.decompose_rotation_cursor = offset + 1
        return slugs[offset:] + slugs[:offset]

    def board_db_fingerprint(self, slug: str) -> tuple[str, int | None, int | None]:
        from hermes_cli import kanban_db as _kb
        with _kb.pin_first_board_resolution():
            path = self.kb.kanban_db_path(slug)
        try:
            resolved = str(path.expanduser().resolve())
        except Exception:
            resolved = str(path)
        try:
            stat = path.stat()
        except OSError:
            return (resolved, None, None)
        return (resolved, stat.st_mtime_ns, stat.st_size)

    def is_corrupt_board_db_error(self, exc: Exception) -> bool:
        if isinstance(exc, _kbc().KanbanDbCorruptError):
            return True
        return isinstance(exc, sqlite3.DatabaseError) and any(m in str(exc).lower() for m in _CORRUPT_DB_MARKERS)

    def _quarantine_lifted(self, slug: str, fingerprint: tuple) -> bool:
        """Return False while *slug* stays quarantined; lift (and log) otherwise."""
        disabled_entry = self.disabled_corrupt_boards.get(slug)
        if disabled_entry is None:
            return True
        disabled_fingerprint, disabled_at = disabled_entry
        age = time.monotonic() - disabled_at
        if disabled_fingerprint == fingerprint and age < self.CORRUPT_BOARD_RETRY_AFTER_SECONDS:
            return False
        if disabled_fingerprint == fingerprint:
            logger.info("kanban dispatcher: board %s database fingerprint unchanged "
                        "after %.0fs quarantine; retrying dispatch", slug, age)
        else:
            logger.info("kanban dispatcher: board %s database changed; retrying dispatch", slug)
        self.disabled_corrupt_boards.pop(slug, None)
        return True

    def _board_snapshot(self) -> dict:
        """One read-only connect per board: ``{slug: (has_work, running)}``.

        ``has_work`` says whether a free slot would really start something on
        that board (a spawnable ready card, or a review card when review
        dispatch is on); ``running`` is how many workers it already has. This is
        the read behind the host-budget split — the allocation is drawn over the
        boards that can USE a slot, so an idle board neither takes one nor
        changes the split. A board that cannot be read maps to ``None``: a
        MISS, never a failed tick — it keeps its own reclaim, promotion,
        decomposition and health pass, it just takes no new slots this tick.
        """
        kbd = _kbd()
        try:
            review_on = bool(kbd.review_dispatch_enabled())
        except Exception:
            review_on = False
        snapshot: dict = {}
        from hermes_cli import kanban_db as _kb
        with _kb.pin_first_board_resolution():
            for slug in self._board_slugs():
                conn = None
                try:
                    conn = _kbc().connect(board=slug)
                    work = bool(kbd.has_spawnable_ready(conn)) or (
                        review_on and bool(kbd.has_spawnable_review(conn))
                    )
                    snapshot[slug] = (work, int(kbd.count_running_tasks(conn)))
                except Exception:
                    snapshot[slug] = None
                finally:
                    if conn is not None:
                        with contextlib.suppress(Exception):
                            conn.close()
        return snapshot

    def head_of_line_priority(self, slug: str) -> Optional[int]:
        """Priority of the card this board would spawn next, or ``None``.

        One read-only connect per board — never a cross-board merge of every
        card. A board that cannot be read is a RANKING MISS, not a failed tick:
        ``None`` sorts it last, and it is still visited.
        """
        conn = None
        try:
            conn = _kbc().connect(board=slug)
            return _kbd().head_of_line_priority(conn)
        except Exception:
            return None
        finally:
            if conn is not None:
                with contextlib.suppress(Exception):
                    conn.close()

    def _board_work_snapshot(self) -> dict:
        """One read-only connect per board: its spawnable cards + running count.

        Returns ``{slug: (rows, running)}`` for every dispatchable board, where
        ``rows`` is the board's spawnable cards in its own dispatch order and
        ``running`` is how many workers it already has. A board that cannot be
        read maps to ``None``: a RANKING MISS, never a failed tick — the board
        keeps its own reclaim, promotion, decomposition and health pass, it just
        takes no new slots.

        This is the read behind the global work list: the tick ranks EVERY card
        on EVERY board by priority, so it needs the rows themselves, not just
        each board's head priority.
        """
        snapshot: dict = {}
        from hermes_cli import kanban_db as _kb
        with _kb.pin_first_board_resolution():
            for slug in self._board_slugs():
                conn = None
                try:
                    conn = _kbc().connect(board=slug)
                    rows = _kbd().spawnable_rows(conn)
                    running = int(_kbd().count_running_tasks(conn))
                    snapshot[slug] = (rows, running)
                except Exception:
                    snapshot[slug] = None
                finally:
                    if conn is not None:
                        with contextlib.suppress(Exception):
                            conn.close()
        return snapshot

    def _head_of_line_priorities(self) -> dict:
        """``{slug: head-of-line priority or None}`` — one probe per board."""
        return {slug: self.head_of_line_priority(slug) for slug in self._board_slugs()}

    def board_visit_order(self, priorities: Optional[dict] = None, *, rotate: bool = True) -> list:
        """This tick's board order: head-of-line rank, rotated WITHIN priority bands.

        The RANK is never disturbed: a board whose head card has a higher
        priority is visited first, so the top of the global work list is offered
        first (the rotation defect this replaces let the rotation head — not the
        priority column — take the bulk of the host budget). Rotation moves only
        where an EQUAL-priority band STARTS, so boards whose queues share a
        priority still round-robin instead of the alphabetically-first one taking
        every tick. Boards with no startable work keep their turn last, so
        reclaim, promotion, decomposition and health still run for every board.
        """
        if priorities is None:
            priorities = self._head_of_line_priorities()
        order = order_boards_by_head_priority(priorities)
        ranked = [slug for slug in order if priorities.get(slug) is not None]
        unranked = [slug for slug in order if priorities.get(slug) is None]
        if rotate and len(ranked) > 1:
            offset = self.rotation_cursor
            self.rotation_cursor += 1
            rotated: list = []
            start = 0
            while start < len(ranked):
                end = start
                while end < len(ranked) and priorities[ranked[end]] == priorities[ranked[start]]:
                    end += 1
                band = ranked[start:end]
                if len(band) > 1:
                    pivot = offset % len(band)
                    band = band[pivot:] + band[:pivot]
                rotated.extend(band)
                start = end
            return rotated + unranked
        return ranked + unranked

    def free_host_budget(self, snapshot: Optional[dict] = None) -> Optional[int]:
        """Host-wide free worker slots at the start of a tick, or ``None``.

        ``None`` when no cap is derived (uncapped dispatch) or when the
        host-wide running count cannot be established: shares are only handed
        out against a count that was actually read, so a probe failure keeps
        every board's whole-budget behaviour instead of inventing a split.
        """
        cap = self.settings.max_in_progress
        if cap is None:
            return None
        if snapshot is None:
            snapshot = self._board_snapshot()
        total = 0
        for work in snapshot.values():
            if work is None:
                return None
            total += int(work[1])
        return max(int(cap) - total, 0)

    def tick_once_for_board(self, slug: str, host_budget_share: Optional[int] = None) -> Optional[object]:
        """Run one dispatch_once for a specific board.

        The per-board DB is opened explicitly so boards never share a
        connection or claim across each other.

        ``host_budget_share`` caps how many workers THIS tick may start on the
        board (its slice of the free host slots). ``None`` means no share was
        allocated and only the host-wide cap applies — the behaviour every
        caller that does not share a budget keeps.

        ``interval`` is not a dispatch_once kwarg, and the ceiling is resolved
        here (once per tick) rather than passed as the raw map: the board gets
        its own value from ``kanban.max_spawn_by_board``, or the global
        ``kanban.max_spawn`` when it is not named. The lane-fairness knobs
        (``lane_fair_spawn`` / ``designated_pool_reserve``) ride the settings
        straight through to ``dispatch_once``, which is where the ready lane is
        ordered; ``default_max_runtime_seconds`` is resolved inside
        ``dispatch_once`` from the config the same way.
        """
        conn = None
        fingerprint = self.board_db_fingerprint(slug)
        if not self._quarantine_lifted(slug, fingerprint):
            return None
        kwargs = {
            k: v for k, v in asdict(self.settings).items()
            if k not in ("interval", "max_spawn_by_board")
        }
        kwargs["max_spawn"] = self.settings.max_spawn_for_board(slug)
        if host_budget_share is not None:
            kwargs["host_budget_share"] = int(host_budget_share)
        try:
            # No explicit init_db(): connect() runs the migration once per
            # process (see the matching note in the notifier collector).
            # Pin-first: the tick is machine flow — on a box whose env pins
            # HERMES_KANBAN_DB every enumerated slug must resolve to the pinned
            # file, or the dispatcher reads per-slug DBs nobody writes.
            from hermes_cli import kanban_db as _kb
            with _kb.pin_first_board_resolution():
                conn = _kbc().connect(board=slug)
                return _kbd().dispatch_once(conn, board=slug, **kwargs)
        except Exception as exc:
            if self.is_corrupt_board_db_error(exc):
                self.disabled_corrupt_boards[slug] = (fingerprint, time.monotonic())
                logger.error(
                    "kanban dispatcher: board %s database %s is not a valid "
                    "SQLite database; pausing dispatch for this board until "
                    "the file changes, the gateway restarts, or the "
                    "quarantine timer expires. Move or restore the file, "
                    "then run `hermes kanban init` if you need a fresh board.",
                    slug, fingerprint[0],
                )
                return None
            logger.exception("kanban dispatcher: tick failed on board %s", slug)
            return None
        finally:
            if conn is not None:
                with contextlib.suppress(Exception):
                    conn.close()

    def tick_once(self) -> list[tuple[str, Optional[object]]]:
        """Run one dispatch_once per board. Returns (slug, result) pairs.

        The host-wide budget is SHARED and allocated in GLOBAL PRIORITY ORDER.
        Every startable card on every dispatchable board is ranked by the same
        EFFECTIVE priority (declared priority plus the age credit) the dispatcher
        already orders one board by, and the free host slots are handed out down
        that ONE list — with a FLOOR of one slot per board holding work — bounded
        by each board's remaining ``kanban.max_spawn_by_board`` /
        ``kanban.max_spawn`` capacity and still by
        ``kanban.max_in_progress_per_profile`` inside the board's own pass. So a
        999999 card anywhere runs before any 999000 card anywhere, and an aged
        card that has climbed past a fresher higher band runs first too. A board
        is still visited for reclaim, promotion, decomposition and health whether
        or not it won a slot; only the SPAWN allocation moves.

        Rotation survives only as the tie-break INSIDE one priority band
        (``board_visit_order``), so equal-priority work still round-robins. A
        board that drew nothing reports itself (``deferred_host_capped``) rather
        than looking idle, and a board at its own ceiling reports
        ``deferred_board_capped`` from inside its own tick. ``free is None``
        (uncapped, or the free count could not be read) keeps every board's
        whole-budget behaviour.
        """
        snapshot = self._board_work_snapshot()
        priorities: dict = {}
        for slug, work in snapshot.items():
            rows = work[0] if work is not None else []
            # ``eff_priority`` — the key the board's own dispatch order ranked
            # this row by (``kanban_db_dispatch.spawnable_rows``). Ranking on the
            # declared ``priority`` re-demoted an aged card that the lane order
            # had just promoted (card t_a0678a13).
            priorities[slug] = int(rows[0]["eff_priority"]) if rows else None
        order = self.board_visit_order(priorities)
        with_work: list = [slug for slug in order if priorities.get(slug) is not None]
        free = self.free_host_budget(snapshot)
        shares: dict = {}
        if free is not None:
            # Capacity = the board's ceiling minus what it is already running,
            # so a board at its ceiling neither consumes nor strands a slot the
            # global list would hand to the next board down.
            capacities: dict = {}
            cards: list = []
            for slug in with_work:
                rows, running = snapshot[slug]  # type: ignore[misc]
                ceiling = self.settings.max_spawn_for_board(slug)
                capacities[slug] = (
                    None if ceiling is None else max(int(ceiling) - int(running), 0)
                )
                cards.extend((int(row["eff_priority"]), slug) for row in rows)
            shares = host_budget_shares_by_priority(free, cards, capacities)
        results: list[tuple[str, Optional[object]]] = []
        for slug in order:
            share = shares.get(slug, 0) if (free is not None and slug in with_work) else None
            results.append((slug, self.tick_once_for_board(slug, host_budget_share=share)))
        deferred = sum(
            1 for _slug, res in results if getattr(res, "deferred_host_capped", None)
        )
        if deferred:
            logger.info(
                "kanban dispatcher: host budget split over %d board(s) with work; "
                "%d board(s) drew no share this tick",
                len(with_work), deferred,
            )
        return results

    def zero_run_ready(self) -> Any:
        """Stuck-ready probe across every board, as a plain ``dict`` or ``None``.

        Wraps ``kanban_db_dispatch.zero_run_ready`` (one query, defined in
        ``kanban_db`` so the CLI/ops API and this health surface cannot drift)
        and keeps the board with the most stuck cards — the count is the size of
        the fault, and the board slug lets the health line name it. ``None``
        means no board reports one, including when a board could not be read, so
        a probe failure can never invent a stuck board.
        """
        kbd = _kbd()
        worst: Any = None
        for slug in self._board_slugs():
            conn = None
            try:
                conn = _kbc().connect(board=slug)
                stats = kbd.zero_run_ready(conn)
            except Exception:
                continue
            finally:
                if conn is not None:
                    with contextlib.suppress(Exception):
                        conn.close()
            if not stats or not int(stats.get("count") or 0):
                continue
            if worst is None or int(stats["count"]) > int(worst.get("count") or 0):
                worst = dict(stats, board=slug)
        return worst

    def oldest_pending(self) -> Any:
        """Longest-waiting spawnable card on any board, as ``PendingWork``.

        Same filter as :meth:`ready_nonempty` — ready (or review, when review
        dispatch is on), assigned to a real profile, unclaimed — but it also
        reports WHICH card and how long it has waited, so health telemetry can
        tell "work just arrived" from "work has been waiting since before the
        stall" (``kanban_db_dispatch.oldest_spawnable_pending``; age counts from
        ``created_at``, so it is an upper bound). An empty ``PendingWork``
        (``.pending`` False) means nothing is spawnable — including when a board
        could not be read, so a probe failure can never invent a stall.
        """
        kbd = _kbd()
        review_probe = kbd.review_dispatch_enabled()
        oldest = kbd.PendingWork()
        from hermes_cli import kanban_db as _kb
        # Same pinning as ready_nonempty above: the slug here is an iteration
        # variable, not caller intent, so on a host that pins HERMES_KANBAN_DB
        # every slug must resolve to that one file.
        with _kb.pin_first_board_resolution():
            for slug in self._board_slugs():
                conn = None
                try:
                    conn = _kbc().connect(board=slug)
                    task_id, age = kbd.oldest_spawnable_pending(
                        conn, include_review=review_probe
                    )
                except Exception:
                    continue
                finally:
                    if conn is not None:
                        with contextlib.suppress(Exception):
                            conn.close()
                if task_id and age > oldest.age_seconds:
                    oldest = kbd.PendingWork(
                        board=slug, task_id=task_id, age_seconds=age
                    )
        return oldest

    def ready_nonempty(self) -> bool:
        """Is there a ready+assigned+unclaimed task on ANY board the dispatcher would spawn for?

        Control-plane lanes (e.g. ``orion-cc``) are pulled by terminals via
        ``claim_task`` and never spawnable — a queue full of those is
        "correctly idle", not "stuck". The review column is probed only when
        review dispatch is on (same gate as the dispatcher): a task waiting
        for a human reviewer is idle, not stuck.
        """
        kbd = _kbd()
        _review_probe = kbd.review_dispatch_enabled()
        from hermes_cli import kanban_db as _kb
        with _kb.pin_first_board_resolution():
            for slug in self._board_slugs():
                conn = None
                try:
                    conn = _kbc().connect(board=slug)
                    if kbd.has_spawnable_ready(conn) or (_review_probe and kbd.has_spawnable_review(conn)):
                        return True
                except Exception:
                    continue
                finally:
                    if conn is not None:
                        with contextlib.suppress(Exception):
                            conn.close()
        return False

    def auto_decompose_tick(self, auto_decompose_per_tick: int) -> int:
        """Auto-decompose up to N triage tasks across all boards into ready workgraphs.

        Runs before dispatch fans out; the per-tick cap keeps a bulk triage
        load from burst-spending the aux LLM. Returns the number decomposed.
        """
        try:
            from hermes_cli import kanban_decompose as _decomp
            from hermes_cli.kanban_db import scoped_current_board
        except Exception as exc:  # pragma: no cover
            logger.warning("kanban auto-decompose: import failed (%s); skipping", exc)
            return 0
        attempted = 0
        successes = 0
        from hermes_cli import kanban_db as _kb
        with _default_profile_secret_scope(), _kb.pin_first_board_resolution():
            for slug in self.decompose_board_order():
                if attempted >= auto_decompose_per_tick:
                    break
                # The decomposer connects with no board kwarg. Pin the board for this context only: an
                # env pin is process-wide, so for the whole aux-LLM call every gateway turn, kanban tool
                # and spawned subprocess that names no board would resolve this one instead.
                with scoped_current_board(slug):
                    try:
                        triage_ids = _decomp.list_triage_ids()
                    except Exception as exc:
                        logger.debug("kanban auto-decompose: list_triage_ids failed on board %s (%s)", slug, exc)
                        triage_ids = []
                    for tid in triage_ids:
                        if attempted >= auto_decompose_per_tick:
                            break
                        attempted += 1
                        successes += self._decompose_one(_decomp, slug, tid)
        return successes

    @staticmethod
    def _decompose_one(_decomp: Any, slug: str, tid: str) -> int:
        """Decompose one triage task; returns 1 on success, 0 otherwise."""
        try:
            outcome = _decomp.decompose_task(tid, author="auto-decomposer")
        except Exception:
            logger.exception("kanban auto-decompose: decompose_task crashed on %s", tid)
            return 0
        if not outcome.ok:
            # A FILING-BUDGET REFUSAL is a decision, not a no-op: it must be visible in this
            # producer's own output (operator rule: no silent failures), because the work it
            # refused stays in triage and a debug-only line is how a spent pool goes unnoticed.
            if getattr(outcome, "refused", False):
                logger.warning("kanban auto-decompose [%s]: %s refused by the filing budget: %s",
                               slug, tid, outcome.reason)
                return 0
            # Common no-op reasons (no aux client) must not spam logs every tick.
            logger.debug("kanban auto-decompose [%s]: %s skipped: %s", slug, tid, outcome.reason)
            return 0
        if outcome.fanout and outcome.child_ids:
            logger.info("kanban auto-decompose [%s]: %s → %d children", slug, tid, len(outcome.child_ids))
        else:
            logger.info("kanban auto-decompose [%s]: %s → single task (no fanout)", slug, tid)
        return 1


@contextlib.contextmanager
def _default_profile_secret_scope():
    """Install the gateway launch profile's secret scope while multiplexing is on.

    The tick runs via ``_to_thread_process_service`` in a fresh context, so no
    per-turn scope exists and ``get_secret`` fails closed. The decomposer's aux
    LLM reads ``auxiliary.*`` from ``get_hermes_home()``, so its credentials come
    from that same home. No-op for single-profile gateways.
    """
    from agent.secret_scope import is_multiplex_active, reset_secret_scope, set_secret_scope
    from hermes_constants import get_hermes_home
    from tui_gateway.launch_profile_policy import owner_secret_scope

    if not is_multiplex_active():
        yield
        return
    token = set_secret_scope(owner_secret_scope(Path(get_hermes_home())), profile_home=str(get_hermes_home()))
    try:
        yield
    finally:
        reset_secret_scope(token)


def _log_tick_yields(results: Optional[list]) -> bool:
    """Log a REFUSED (skew-yielded) tick; returns whether any board yielded.

    The gate logs its own refusal loudly, with the non-green status record's path; this is the
    GATEWAY-level surface, so an operator reading the gateway log cannot see a run of silent ticks
    and read them as a healthy idle loop (ruling ``t_8fed34c8``: never a silent/false green).
    """
    yielded = False
    for slug, res in (results or []):
        reason = getattr(res, "tick_yielded", "") if res is not None else ""
        if not reason:
            continue
        yielded = True
        logger.warning("kanban dispatcher [%s]: tick REFUSED (non-green): %s", slug, reason)
    return yielded


def _log_spawn_results(results: Optional[list]) -> bool:
    """Log per-board spawn summaries; returns whether any board spawned."""
    any_spawned = False
    for slug, res in (results or []):
        if res is not None and getattr(res, "spawned", None):
            any_spawned = True
            # Quiet by default: an idle gateway stays silent.
            logger.info(
                "kanban dispatcher [%s]: spawned=%d reclaimed=%d "
                "crashed=%d timed_out=%d promoted=%d auto_blocked=%d",
                slug, len(res.spawned), res.reclaimed,
                len(res.crashed) if hasattr(res.crashed, "__len__") else 0,
                len(res.timed_out) if hasattr(res.timed_out, "__len__") else 0,
                res.promoted,
                len(res.auto_blocked) if hasattr(res.auto_blocked, "__len__") else 0,
            )
    return any_spawned
