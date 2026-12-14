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


def release_or_close(db) -> None:
    """Close ``db``."""
    release(db)


def release_idle_header_probes(max_idle_seconds: float, *, root=None) -> int:
    """Close this process's cached lock-safe header probes nothing has read for
    *max_idle_seconds*; returns how many were closed.

    Kept here because the dashboard's reaper imports it by this name
    (``hermes_cli/web_server_probe_reaper``); the implementation lives on the shared registry
    (``persistence.sqlite._registry.release_idle_header_probes``) so the probe cache and the
    holders that gate ``auto_vacuum`` are released by the same lock discipline.
    """
    from persistence.sqlite._registry import release_idle_header_probes as _release_idle

    return _release_idle(max_idle_seconds, root=root)
