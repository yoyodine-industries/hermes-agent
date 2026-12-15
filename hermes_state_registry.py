"""Compatibility module for outside plugins that still import ``hermes_state_registry``; removed in v0.27.0.

``acquire`` opens a ``hermes_state.SessionDB`` on the storage interface and ``release`` closes it; nothing is shared
between callers. The first ``acquire`` in a process emits the ``hermes_state`` stand-in's one deprecation warning,
unless another stand-in name has already emitted it. A process that loaded an older release's ``hermes_state`` before
an update (a long-running server importing this module lazily) gets that release's ``SessionDB``, without the warning.
"""

import warnings as _warnings

import hermes_state as _hermes_state


def acquire(db_path=None):
    """A ``hermes_state.SessionDB`` on the store of ``db_path`` (a ``state.db``), or of the current profile."""
    first_warning = getattr(_hermes_state, "_first_warning", None)
    if first_warning is None:
        return _hermes_state.SessionDB(db_path)
    if first_warning():
        _warnings.warn(
            f"hermes_state_registry.acquire is deprecated and is removed in {_hermes_state._REMOVAL_RELEASE}; use "
            f"persistence_assembly.open_persistence(profile_scope()) instead ({_hermes_state._MIGRATION_GUIDE}).",
            DeprecationWarning, stacklevel=2)
    return _hermes_state._SessionDB(db_path)


def release(db) -> bool:
    """Close ``db``: ``True``, as for any ``SessionDB`` ``acquire`` lent, and ``False`` for None."""
    if db is None:
        return False
    db.close()
    return True


def _teardown_swept_generations(
    generations: list[_Generation],
    teardown_barriers: dict[Path, _TeardownBarrier],
    active_teardowns: list[_TeardownBarrier],
) -> int:
    """Close *generations* outside the registry lock; wait for already-admitted teardowns."""
    by_path: dict[Path, list[_Generation]] = {}
    for generation in generations:
        by_path.setdefault(generation.path, []).append(generation)
    for path, path_generations in by_path.items():
        with _lock:
            lifecycle_lock = _path_lifecycle_lock_locked(path)
        try:
            with lifecycle_lock:
                for generation in path_generations:
                    _teardown(generation.db)
        finally:
            _finish_teardown(path, teardown_barriers[path])
    for barrier in active_teardowns:
        barrier.event.wait()
    return len(generations)


def close_all() -> int:
    """Close every shared SessionDB regardless of refcount; returns the count. For gateway
    shutdown, after all agents and cron jobs finished. Idempotent."""
    teardown_barriers: dict[Path, _TeardownBarrier] = {}
    with _lock:
        active_teardowns = list(_tearing_down.values())
        generations = list(_generations.values()) + list(_retired.values())
        for path in {generation.path for generation in generations}:
            teardown_barriers[path] = _admit_teardown_locked(path)
        _generations.clear()
        _retired.clear()
        for generation in generations:
            generation.retired = True
    return _teardown_swept_generations(generations, teardown_barriers, active_teardowns)


def close_all_under(directory: str | Path) -> int:
    """Force-close every shared SessionDB under *directory* and release its cached header-probe
    fds; returns the SessionDB close count.

    Profile delete rmtree (and a same-name recreate) fails while this process still holds
    ``state.db``. Same contract as ``MemoryStore.release_all_under``: a live holder is
    expected to fail afterward; a process that holds none is a no-op returning 0.

    A final ``release()`` can drop the generation and admit teardown before the physical
    close finishes. Wait for those directory-matching barriers even when no generation
    remains, otherwise rmtree still sees the open handle.
    """
    try:
        root = Path(directory).expanduser().resolve()
    except OSError:
        root = Path(directory).expanduser()
    teardown_barriers: dict[Path, _TeardownBarrier] = {}
    with _lock:
        generations = [
            generation
            for generation in list(_generations.values()) + list(_retired.values())
            if _path_is_under(generation.path, root)
        ]
        # Collect by directory, not by remaining generations: a last release already
        # popped the generation and left only ``_tearing_down``.
        active_teardowns = [
            barrier for path, barrier in _tearing_down.items()
            if _path_is_under(path, root)
        ]
        selected_paths = {generation.path for generation in generations}
        for path in selected_paths:
            teardown_barriers[path] = _admit_teardown_locked(path)
        for generation in generations:
            generation.retired = True
            if _generations.get(generation.path) is generation:
                _generations.pop(generation.path, None)
            _retired.pop(id(generation.db), None)
    closed = _teardown_swept_generations(generations, teardown_barriers, active_teardowns)
    _release_header_probes_under(root)
    return closed


def _release_header_probes_under(root: Path) -> int:
    """Without this, a probe fd stays open until exit: one per profile a multiplexed gateway ever
    served. Invariant: a probe is never closed while another descriptor in this process holds its
    inode, because closing any descriptor cancels every POSIX lock the process holds on the file.
    The paths' lifecycle locks, held from the scan to the close, make a registry open in flight
    finish before the scan and keep a new one from starting. Those locks are keyed by pathname, so
    the inode is rescanned inside ``offline_file_access``, which blocks tracked opens through any
    spelling (a hard link too) until the close. An untracked ``sqlite3.connect`` that opens between
    the scan and the close is not covered."""
    from hermes_state_dbfile import close_header_probe_if_unchanged, header_probes_under

    candidates = _probe_candidates(header_probes_under(root), root=root)
    return _release_header_probes(candidates, close_header_probe_if_unchanged)


def release_idle_header_probes(
    max_idle_seconds: float, *, root: Optional[Path] = None
) -> int:
    """Close this process's cached header probes that nothing has read for *max_idle_seconds*.

    The bounded half of the probe cache: a multiplexed READER (``hermes dashboard``) opens each
    profile's ``state.db`` read-only per request and closes it, but the lock-safe header probe
    keeps one O_RDONLY fd per store for the life of the process -- so a store the dashboard once
    listed stays a foreign holder forever and its owner-applied ``auto_vacuum`` rewrite is
    skipped (``hermes_state_holders``). Releasing the idle entries is what makes the dashboard a
    holder of only the stores it is actually serving.

    Same lock discipline as :func:`_release_header_probes_under`: a probe closes only while no
    other descriptor in this process holds its inode, and re-checked under the path's lifecycle
    lock + ``offline_file_access``, so a store with a live connection (the gateway, an open chat)
    keeps its probe. Returns the number of probes closed.
    """
    from hermes_state_dbfile import close_header_probe_if_idle, idle_header_probes

    candidates = _probe_candidates(idle_header_probes(max_idle_seconds), root=root)
    return _release_header_probes(
        candidates,
        lambda key, entry: close_header_probe_if_idle(key, entry, max_idle_seconds),
    )


def _probe_candidates(
    probes: Dict[str, Tuple[int, int, int]], *, root: Optional[Path] = None
) -> Dict[str, Tuple[Path, Tuple[int, int, int]]]:
    candidates: Dict[str, Tuple[Path, Tuple[int, int, int]]] = {}
    for key, entry in probes.items():
        try:
            path = Path(key).resolve()
        except OSError:
            path = Path(key)
        if root is not None and not _path_is_under(path, root):
            continue
        candidates[key] = (path, entry)
    return candidates


def _release_header_probes(candidates, close_one) -> int:
    """Close each candidate probe exactly as the two callers above need: *close_one(key, entry)*
    is ``close_header_probe_if_unchanged`` or the idle variant, both of which re-check the entry
    under the probe lock."""
    from hermes_cli.sqlite_safe_read import LiveConnectionError, offline_file_access
    from hermes_state_dbfile import inodes_with_other_descriptors

    if not candidates:
        return 0
    with _lock:
        locks = {path: _path_lifecycle_lock_locked(path) for path, _entry in candidates.values()}
    closed = 0
    with contextlib.ExitStack() as stack:
        for path in sorted(locks, key=str):  # one fixed order: two sweeps never deadlock
            stack.enter_context(locks[path])
        held_elsewhere = inodes_with_other_descriptors({entry[1:] for _path, entry in candidates.values()})
        if held_elsewhere is None:
            return 0  # descriptor table unreadable: unknown is unsafe
        for key, (path, entry) in candidates.items():
            if entry[1:] in held_elsewhere:
                continue
            try:
                with offline_file_access(path, what="close the header probe of"):
                    held = inodes_with_other_descriptors({entry[1:]})
                    if held is None or entry[1:] in held:
                        continue  # opened after the first scan, maybe through another pathname
                    if close_one(key, entry):
                        closed += 1
            except LiveConnectionError:
                continue  # a tracked connection opened after the scan
    return closed


def other_generations_for_path(
    db_path: Path, *, exclude: Optional[SessionDB] = None
) -> list[str]:
    """Describe every other LIVE SessionDB generation THIS process holds for *db_path*.

    The registry is path-keyed, so it can answer the in-process half of "is this store quiet?"
    that a ``/proc`` descriptor scan structurally cannot: that scan skips our own pid, so it only
    ever proves other PROCESSES are away.

    RETIRED generations are deliberately not holders here. A generation is retired only after its
    file was replaced, which is exactly when ``SessionDB`` fences it: every write raises
    ``StateDbReplacedError`` and the close-time checkpoint is disabled, so it is not the live writer
    this gate protects. It also leaves ``_retired`` only when its last holder releases, and a
    gateway handle does not release before shutdown — counting it made ONE inode replacement
    (recovery swap, backup restore, snapshot) skip auto-VACUUM for that path for the rest of the
    process lifetime, turning the unbounded growth this maintenance exists to bound into a
    permanent condition.
    """
    try:
        path = Path(db_path).resolve()
    except OSError:
        path = Path(db_path)
    with _lock:
        return [
            f"in-process live SessionDB generation (refcount {generation.refcount})"
            for generation in _generations.values()
            if generation.db is not exclude
            and generation.path == path
            and not generation.retired
        ]


def live_shared_session_dbs() -> list[SessionDB]:
    """Snapshot of every live (non-retired) shared SessionDB (refcounts untouched), for
    in-process maintenance. A concurrent final release may close an instance, in which
    case the callee sees ``_conn is None``."""
    with _lock:
        return [g.db for g in _generations.values() if not g.retired]


@contextlib.contextmanager
def borrow_live_shared_session_dbs() -> Iterator[list[SessionDB]]:
    """Borrow live handles with registry references pinned for the whole block.

    Maintenance must not operate on the unowned snapshot returned by
    :func:`live_shared_session_dbs`: the last real owner could otherwise
    release and physically close the connection between the snapshot and the
    maintenance call. Each borrowed generation gets one temporary reference;
    the ``finally`` block releases it even when maintenance raises.
    """
    with _lock:
        borrowed_generations = [
            generation for generation in _generations.values() if not generation.retired
        ]
        borrowed = [generation.db for generation in borrowed_generations]
        for generation in borrowed_generations:
            generation.refcount += 1
    try:
        yield borrowed
    finally:
        for db in reversed(borrowed):
            release(db)


def stats() -> dict[str, int]:
    """Registry census for tests and diagnostics (no locks held long)."""
    with _lock:
        return {
            "live_generations": len(_generations), "retired_generations": len(_retired),
            "total_refcounts": sum(g.refcount for g in _generations.values()),
        }


def release_or_close(db: SessionDB) -> None:
    """Release a shared instance, or close it when it is not registry-managed. Drop-in for a
    plain ``db.close()``: read-only opens, CLI one-shots and test fakes fall back."""
    if not release(db):
        _close_quietly(db, "release_or_close fallback close failed")
