"""``session.maintenance``: the owner runs one state.db maintenance pass for its own store.

The always-on gateway owns ``state.db``; a CLI rewriting it underneath is the second writer the
held-store refusal exists to stop. ``session.prune`` set the shape (the CLI reads a preview, the
OWNER performs the write) and this is its counterpart for the maintenance pass: prune, archived-row
retention, stale-open close, orphan reap, the FTS merge and the bounded reclaim
(``SessionDB.maybe_auto_prune_and_vacuum``), on the owner's OWN live handle, in a worker thread.
The owner is exempt from its own holder scan, which is why this is the one path that can migrate a
store (``auto_vacuum`` NONE -> INCREMENTAL, one rewrite per store) while every lane stays up.

A skipped reclaim is DATA, not a silent success: the receipt carries ``vacuum_skipped_holders`` and
the holder list, so a caller can print who to move and tell "reclaimed 0 bytes" from "never
attempted".
"""
import asyncio
from pathlib import Path

from persistence.core.errors import AuthorityRefusal as RuntimeStoreError


def _optional_bool(params, name):
    value = params.get(name)
    if value is not None and not isinstance(value, bool):
        raise RuntimeStoreError('invalid_params')
    return value


def _optional_retention(params):
    value = params.get('retention_days')
    if value is not None and (isinstance(value, bool) or not isinstance(value, int) or value < 0):
        # A negative window builds a future cutoff and matches every ended session: refuse it here,
        # exactly as the store does (auto_prune=false is the disable switch, not a negative bound).
        raise RuntimeStoreError('invalid_params')
    return value


def _holder_pids(admin):
    """``"PID 381 (hermes gateway run) (state.db)"`` for every holder of the store RIGHT NOW.

    Read AFTER the pass: the store's own scan only counts them, and a refusal the caller cannot
    act on is a log line. Never raises — the count in the receipt is already the verdict.
    """
    try:
        from hermes_state_holders import describe_holder_pid
        holders = admin.vacuum_blockers()
        out = []
        for pid, target in holders:
            name = Path(target.removesuffix(' (deleted)')).name
            out.append(f"{describe_holder_pid(pid)} ({name})")
        return out
    except Exception:
        return []


async def maintain(connection, ref, params):
    authority, actor = connection.authority, connection.actor
    # A store-wide rewrite on the host's own store: the local operator only (a ticket from this
    # host's private control socket), never a remote or browser grant.
    if not connection.native_owner or 'session:operator' not in actor.capabilities:
        raise RuntimeStoreError('permission_denied')
    if actor.profile_id != authority.profile_id:
        raise RuntimeStoreError('profile_mismatch')
    retention_days = _optional_retention(params)
    vacuum = _optional_bool(params, 'vacuum')
    dry_run = bool(_optional_bool(params, 'dry_run'))
    authority._require_admission_open()
    # Resolve the profile's own `sessions` config HERE, while dispatch still holds the owner scope:
    # the tracked task below starts later, after the scope may have been left.
    from hermes_cli.config import load_config
    from hermes_constants import get_hermes_home
    sessions_cfg = dict(load_config().get('sessions') or {})
    sessions_dir = Path(get_hermes_home()) / 'sessions'
    from gateway.session_runtime_workers import track_mutation
    task = track_mutation(authority, _apply(authority, sessions_cfg, sessions_dir,
                                            retention_days, vacuum, dry_run))
    return await asyncio.shield(task)


def _geometry(admin):
    """The store's shape from the admin stats snapshot (None-safe, never raises)."""
    try:
        stats = admin.stats() or {}
    except Exception:
        stats = {}
    pages = stats.get('page_count')
    page_size = stats.get('page_size')
    freelist = stats.get('freelist_count')
    out = {
        'page_count': pages, 'page_size': page_size, 'freelist_count': freelist,
        'live_bytes': None, 'prunable_bytes': None, 'file_bytes': stats.get('logical_size_bytes'),
        'slack_bytes': None,
    }
    if pages is not None and page_size is not None and freelist is not None:
        out['prunable_bytes'] = freelist * page_size
        out['live_bytes'] = (pages - freelist) * page_size
    return out


async def _apply(authority, sessions_cfg, sessions_dir, retention_days, vacuum, dry_run):
    import json
    import time
    from datetime import datetime, timezone
    from gateway.session_ingress_media import native_inputs_root
    from gateway.session_persistence import authority_persistence
    from hermes_state_maintenance import resolve_maintenance_kwargs
    from persistence_assembly import open_store_admin
    from session_retention import run_auto_prune_and_vacuum
    store = authority_persistence(authority)
    admin = open_store_admin(store.scope, read_only=False)
    kwargs = resolve_maintenance_kwargs(sessions_cfg, retention_days=retention_days, vacuum=vacuum)
    if dry_run:
        before = await asyncio.to_thread(_geometry, admin)
        prunable = await asyncio.to_thread(
            store.maintenance.count_prune_matches, older_than_days=kwargs['retention_days'])
        return {
            'dry_run': True, 'retention_days': kwargs['retention_days'], 'vacuum': kwargs['vacuum'],
            'prune_candidates': prunable, 'freelist_ratio': await asyncio.to_thread(admin.freelist_ratio),
            'reclaim_mode': ('vacuum' if kwargs['vacuum'] else None),
            'before': before, 'after': before,
        }
    before = await asyncio.to_thread(_geometry, admin)
    from persistence.core.admin import AdminUnsupported
    real_admin = None if isinstance(admin, AdminUnsupported) else admin
    try:
        receipt = await asyncio.to_thread(
            run_auto_prune_and_vacuum, store, real_admin,
            store_home=store.scope.profile_dir, media_root=str(native_inputs_root()),
            retention_days=kwargs['retention_days'], min_interval_hours=kwargs['min_interval_hours'],
            min_vacuum_interval_days=kwargs['min_vacuum_interval_days'],
            vacuum=kwargs['vacuum'], sessions_dir=sessions_dir)
    finally:
        if real_admin is not None and hasattr(real_admin, 'release_auto_maintenance_lock'):
            pass
    receipt['retention_days'] = kwargs['retention_days']
    if receipt.get('vacuum_skipped_holders'):
        try:
            receipt['vacuum_skipped_holder_pids'] = await asyncio.to_thread(_holder_pids, admin)
        except Exception:
            receipt['vacuum_skipped_holder_pids'] = []
    after = await asyncio.to_thread(_geometry, admin)
    record = {
        'at': time.time(),
        'at_iso': datetime.now(timezone.utc).isoformat(),
        'retention_days': kwargs['retention_days'], 'pruned': receipt.get('pruned', 0),
        'vacuumed': bool(receipt.get('vacuumed')),
    }
    try:
        await asyncio.to_thread(store.state_meta.set, 'last_state_db_maintenance', json.dumps(record))
    except Exception:
        pass
    return {**receipt, 'before': before, 'after': after}
