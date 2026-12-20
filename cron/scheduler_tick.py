"""In-process tick admission and dispatch; job execution stays in scheduler.py."""

import concurrent.futures
import contextlib
import logging
import time

from cron import store_health
from cron.constants import is_recurring

logger = logging.getLogger("cron.scheduler")

# (engagement_key, job_id) pairs already reported as held by an ESTOP lane scope: the log line is
# worth having once per engagement, not once per tick.
_ESTOP_HELD_LOGGED: set[tuple[str, str]] = set()

# Log the yield at most once per episode (reset when the skew changes) to avoid per-interval spam.
_YIELD_LOG_INTERVAL_SECONDS = 3600.0
_last_yield_log: dict[str, object] = {}

# Same shape, same reason, for the substrate hold (card t_0ae49984): the probe runs every tick and
# a line per interval would be the noise that makes a starved loop read as an idle one.
_last_substrate_hold_log: dict[str, object] = {}


def _log_substrate_hold_once(key: str, reason: str) -> None:
    """Log a substrate hold at error level once per episode (keyed by signature / job set)."""
    global _last_substrate_hold_log
    now = time.monotonic()
    last_key = _last_substrate_hold_log.get("key")
    last_at = _last_substrate_hold_log.get("at")
    last_at = float(last_at) if isinstance(last_at, (int, float)) else 0.0
    if last_key != key or (now - last_at) >= _YIELD_LOG_INTERVAL_SECONDS:
        logger.error(
            "Cron tick held by substrate admission (%s): %s. Nothing was advanced or marked "
            "failed -- the overdue work fires on the first tick after the substrate is readable.",
            key, reason)
    _last_substrate_hold_log = {"key": key, "at": now}


def _substrate_tick_gate():
    """DOOR 2 (design §3.3): probe the GLOBAL tier; the report when it denies, else ``None``.

    Called from the tick BEFORE the lock race and BEFORE any advance, so a refusal costs nothing
    and loses nothing. Fail-open in every direction that is not a real refusal: a probe that
    raises, a broken map, or an indeterminate reading all let the tick through (invariant I4) --
    the gate may never be the reason work stops.

    The DECISION is recorded on every pass (ruling ``t_5411cc41`` §2 C1, card ``t_253a5e55``):
    a denial writes the episode record (in recorder mode too -- the kill switch suppressed the
    REFUSAL, not the evidence), and a healthy pass writes the resting-state heartbeat, which is
    what makes ``ok`` reachable at all. Both writes are fault-isolated: the record is evidence,
    never the reason a tick stops.
    """
    from hermes_cli import substrate_access as _sa

    try:
        report = _sa.probe_all(tier="global")
    except Exception:  # health: allow BLE001 -- the gate must never decide by crashing
        logger.debug("Cron tick: global substrate probe failed; admitting the tick", exc_info=True)
        return None
    refused = _sa.refusal_for(report, tier="global")
    denied = bool(report.held_by_tier("global"))
    if not refused and not denied:
        try:
            _sa.heartbeat(report, door="cron")
        except Exception:  # health: allow BLE001 -- the record is evidence, never the gate
            logger.warning("Cron tick: could not write the substrate heartbeat", exc_info=True)
        return None
    try:
        _sa.record(report, door="cron")
    except Exception:  # health: allow BLE001 -- the record is evidence, never the refusal itself
        logger.warning("Cron tick: could not record the substrate refusal", exc_info=True)
    return report if refused else None


def _job_substrate_roots(_sched, job: dict) -> list:
    """The roots THIS job's entrypoint needs: its absolute script paths and its workdir."""
    from pathlib import Path

    out: list = []
    script = str(job.get("script") or "").strip()
    if script.startswith("/"):
        out.append(Path(script))
    workdir = str(job.get("workdir") or "").strip()
    if workdir.startswith("/"):
        out.append(Path(workdir))
    elif not out:
        # No absolute path at all: the job runs from the cron dir, so that is what must be readable.
        try:
            out.append(Path(_sched._get_lock_paths()[0]))
        except Exception:  # health: allow BLE001 -- no derivable root means fail open
            return []
    return out


def _job_overdue_seconds(job: dict, now: float):
    """How overdue this job is, in seconds; ``None`` when it cannot be read (then HOLD, not skip)."""
    raw = job.get("next_run_at")
    if raw is None:
        return None
    try:
        return max(0.0, now - float(raw))
    except (TypeError, ValueError):
        pass
    try:
        from datetime import UTC, datetime

        text = str(raw).strip().replace("Z", "+00:00")
        stamp = datetime.fromisoformat(text)
        if stamp.tzinfo is None:
            stamp = stamp.replace(tzinfo=UTC)
        return max(0.0, now - stamp.timestamp())
    except Exception:  # health: allow BLE001 -- unreadable age must fail toward HOLD
        return None


def _split_jobs_by_substrate(_sched, due_jobs: list):
    """``(admitted, held, overdue)`` -- DOOR 3 for cron (design §3.4).

    A due job whose OWN entrypoint sits on a denied root is HELD: removed from this tick with
    ``next_run_at`` untouched and no ``last_status: error``. Its readable siblings still fire
    (invariant I2 -- the blast radius rule), which is why this is per job and not a tick refusal.

    ``overdue`` is the deterministic exception the design names: a job already older than the
    map's ``hold_catchup_hours`` is SKIPPED-AND-ADVANCED rather than held, because a three-day
    outage must not burst-fire fifty DAGs into the recovery window. That decision is made from
    ``next_run_at`` and the map's own number -- no inference -- and it is recorded.
    """
    from hermes_cli import substrate_access as _sa

    if not due_jobs:
        return due_jobs, [], []
    try:
        catchup_h = float(_sa.roots().hold_catchup_hours or 6.0)
    except Exception:  # health: allow BLE001 -- an unreadable map means the 6 h default
        catchup_h = 6.0
    now = time.time()
    kept: list = []
    held: list = []
    overdue: list = []
    for job in due_jobs:
        roots = _job_substrate_roots(_sched, job)
        if not roots:
            kept.append(job)
            continue
        probe = _sa.unit_substrate(roots, tier="unit")
        denied = _sa.refusal_for(probe, tier="unit")
        if not denied:
            kept.append(job)
            continue
        age = _job_overdue_seconds(job, now)
        entry = {
            "job": job.get("id"),
            "name": job.get("name"),
            "roots": [str(p) for p in roots],
            "errno": getattr(denied[0], "errno", None),
            "op": getattr(denied[0], "op", None),
            "overdue_s": age,
        }
        entry["_probe"] = probe
        if age is not None and age > catchup_h * 3600.0:
            overdue.append(entry)
            kept.append(job)  # advance + fire: the design's bounded-catchup rule
        else:
            held.append(entry)
    return kept, held, overdue


def _note_substrate_units(door_entries: list, *, door: str = "cron") -> None:
    """Record held/skipped units on the AUTHORITY record, and say so once per episode.

    ``held`` enumerates EVERY unit (job id, its roots, the errno) -- that list is the authoritative
    record, so the matrix of the first denied probe is the illustration, never the claim.
    """
    from hermes_cli import substrate_access as _sa

    entries = [e for e in door_entries if e.get("_probe") is not None]
    if not entries:
        return
    public = [{k: v for k, v in e.items() if k != "_probe"} for e in entries]
    probe = entries[0]["_probe"]
    try:
        _sa.record(probe, door=door, held=public)
    except Exception:  # health: allow BLE001
        logger.warning("Cron tick: could not record %d held unit(s)", len(public), exc_info=True)
    try:
        matrix = _sa._matrix_sentence(probe.matrix())
    except Exception:  # health: allow BLE001
        matrix = "probe matrix unavailable"
    _log_substrate_hold_once(
        f"{door}:{','.join(str(e.get('job')) for e in public)}",
        f"{len(public)} due job(s) held ({matrix})",
    )



def _log_tick_yield_once(reason: str) -> None:
    """Log the yield at error level once per episode (skew signature)."""
    global _last_yield_log
    now = time.monotonic()
    last_reason = _last_yield_log.get("reason")
    last_at = _last_yield_log.get("at", 0.0)
    if last_reason != reason or (now - float(last_at)) >= _YIELD_LOG_INTERVAL_SECONDS:
        logger.error(
            "Cron tick yielded: this process is running stale code (%s) and a "
            "fresher gateway owns the runtime lock — jobs will fire from that "
            "process. Restart this one to reclaim its ticks.",
            reason)
    _last_yield_log = {"reason": reason, "at": now}


def tick(verbose=True, adapters=None, loop=None, sync=True, *, can_dispatch=None,
         headless: bool = False):
    from hermes_cli.backend_retirement import retirement
    from hermes_cli.profiles_run_elsewhere import run_elsewhere_for_home
    from hermes_constants import get_hermes_home

    # A plugin runs this profile's backend elsewhere, and that backend ticks this store: leave the
    # lock, the due scan and every job (``no_agent`` scripts build no agent) to it. Checked here
    # because every in-process ticker ends in this call, whatever gate its caller applied.
    if run_elsewhere_for_home(get_hermes_home()) is not None:
        return 0

    # Hold admission through the entire scan/advance/submit handoff. A predicate alone races
    # prepare after the check but before a due job enters the running-job ledger.
    with retirement.work() as admitted:
        if not admitted:
            return 0
        return _tick_admitted(verbose, adapters, loop, sync, can_dispatch=can_dispatch,
                              headless=headless)


def _acquire_tick_lock_or_degrade(_sched):
    """The tick lock fd, or None when this tick must not run: another ticker holds the lock, or
    the store cannot be written (read-only/full/denied: the lock file cannot even be created), in
    which case the store is marked degraded and the MCP orphan sweep still runs."""
    lock_dir, lock_file = _sched._get_lock_paths()
    _sched._ensure_cron_dir(lock_dir)
    try:
        return _sched._acquire_tick_lock(lock_file)
    except OSError as exc:
        if exc.errno not in store_health.UNWRITABLE_ERRNOS:
            raise  # EMFILE/ENFILE etc. stay a FAILED tick (#87644)
        store_health.note_unwritable(exc, "tick lock unavailable", "lock", cron_dir=lock_dir)
        _sched._sweep_mcp_orphans()
        return None


def _split_jobs_by_estop_lane(_sched, due_jobs: list) -> tuple[list, list]:
    """Hold the due jobs whose LANE the live hold does not admit — before the advance.

    ``check_paused`` above is the TOTAL-halt gate: it stops the whole tick. A scoped
    ``lockdown`` is NOT that — the tick must run, and admission is decided PER JOB by lane
    (operator ruling 2026-10-10 §5, card t_7f6ccfc6). The hold has to land BEFORE
    ``_advance_or_drop_recurring`` or the job's slot is consumed by a fire that never happened
    and its catch-up is lost; a held job is simply left due and fires on the first tick after
    the hold lifts.

    Returns ``(kept, held)`` where ``held`` entries are ``(job, lane)``. Reading the state ONCE
    means one tick can never gate two jobs against two different modes.
    """
    if not due_jobs:
        return due_jobs, []
    try:
        from agent.estop import engagement_key, is_lane_allowed, read_state
        from cron.jobs import job_lane
    except ImportError:
        return due_jobs, []
    state = read_state()
    if not state.engaged:
        return due_jobs, []
    key = engagement_key()
    kept: list = []
    held: list = []
    for job in due_jobs:
        lane = job_lane(job)
        if is_lane_allowed(lane, state=state):
            kept.append(job)
        else:
            held.append((job, lane))
            # Visibility, not silence: the starved job names itself and the lane that holds it,
            # once per (engagement, job) so a long window does not spam the log.
            marker = (key, str(job.get("id") or ""))
            if marker not in _ESTOP_HELD_LOGGED:
                _ESTOP_HELD_LOGGED.add(marker)
                _sched.logger.info(
                    "ESTOP lockdown holds cron job %s (%s): lane %r is not admitted by hold %s",
                    job.get("id"), job.get("name") or "unnamed", lane, key)
    return kept, held


def _advance_or_drop_recurring(_sched, due_jobs: list) -> list:
    """Persist the recurring jobs' advance before any runs; when the store refuses it, drop them
    (no durable advance -> a crash mid-run would re-fire them, so skipping is the at-most-once
    side). One-shots still go through their own fire claim."""
    try:
        _sched.advance_next_runs([job["id"] for job in due_jobs])
        return due_jobs
    except OSError as exc:
        skipped = [j for j in due_jobs if is_recurring(j)]
        store_health.note_unwritable(exc, f"skipped {len(skipped)} recurring job(s)", "advance", skipped)
        return [j for j in due_jobs if not is_recurring(j)]


def _pre_dispatch_housekeeping(_sched, headless: bool) -> None:
    """Admission reconcile, legacy upgrade drain and dead-owner reap, run under the tick lock
    before due jobs are read."""
    from cron.scheduler_authority import reconcile_pending
    if headless:
        reconcile_pending(allow_connect=False)
    else:
        reconcile_pending()
    # Upgrade drain for the retired CLI lane's records: never let it stop due jobs below.
    try:
        from cron.bot_chat_legacy import drain_legacy_pending
        drain_legacy_pending()
    except Exception as _legacy_exc:
        _sched.logger.warning("Legacy Bot Chat pending drain failed: %s", _legacy_exc, exc_info=True)
    _sched._maybe_reap_dead_owners()


def _tick_admitted(
    verbose: bool = True, adapters=None, loop=None, sync: bool = True, *, can_dispatch=None,
    headless: bool = False):
    """Check and run all due jobs. File-locked so only one tick runs at a time (gateway ticker vs
    standalone daemon / manual tick). ``can_dispatch``: optional gate; false leaves due jobs for the
    next allowed tick. ``headless``: the tick runs outside any gateway (system crontab, ``hermes
    cron tick``) and must refuse agent jobs rather than spawn one. Returns the number of jobs
    executed (0 if another tick holds the lock)."""
    from cron import scheduler as _sched

    # Stale-code yield gate — BEFORE the lock race. A process whose checkout was updated under it
    # serves mixed sys.modules (jobs die on ImportErrors); if a fresher gateway holds the runtime
    # lock, ITS ticker dispatches. With no fresh holder (desktop-standalone) the tick proceeds.
    _skew = _sched._should_yield_tick_to_fresh_gateway()
    if _skew is not None:
        _log_tick_yield_once(f"boot={_skew[0]} disk={_skew[1]}")
        raise _sched.CronTickYielded(_skew[0], _skew[1])

    # Substrate admission, DOOR 2 (card t_0ae49984, design t_72e9bf03 §3.3) — BEFORE the lock race
    # and BEFORE any advance, exactly like the stale-code gate above. A refused root means a job
    # dispatched now would die on EPERM and write an error row for a machine fault; the tick is held
    # instead, next_run_at untouched, and the overdue work fires on the first readable tick.
    _substrate = _substrate_tick_gate()
    if _substrate is not None:
        from hermes_cli import substrate_access as _sa
        _log_substrate_hold_once(
            f"global:{_sa.signature(_substrate)}", _sa._matrix_sentence(_substrate.matrix()),
        )
        raise _sched.CronSubstrateDenied(_substrate)

    lock_fd = _acquire_tick_lock_or_degrade(_sched)
    if lock_fd is None:
        return 0

    try:
        # `hermes pause` ESTOP: skip dispatch, never touch in-flight runs; check_paused logs once.
        with contextlib.suppress(ImportError):
            from agent.estop import check_paused as _estop_check_paused
            if _estop_check_paused("cron", _sched.logger):
                return 0

        if can_dispatch is not None and not can_dispatch():
            _sched.logger.debug("Cron dispatch paused while gateway drains existing work")
            return 0

        _pre_dispatch_housekeeping(_sched, headless)
        # Periodic worktree GC (6h, threaded) — the only sweep gateway-only boxes get.
        try:
            _sched._maybe_run_worktree_maintenance()
        except Exception as _wt_exc:
            _sched.logger.debug("Worktree maintenance dispatch failed: %s", _wt_exc)

        due_jobs = _sched.get_due_jobs()
        _sched._sweep_stale_inflight_for_tick(due_jobs)
        if headless:
            from cron.scheduler_gateway_gate import refuse_agent_jobs_without_gateway
            due_jobs = refuse_agent_jobs_without_gateway(due_jobs)

        # Substrate admission, DOOR 3 for cron (design §3.4): hold only the jobs whose OWN
        # entrypoint sits on a denied root — before the advance, so no fire is lost and no
        # `last_status: error` row is written for a machine fault. Readable siblings still fire.
        due_jobs, _substrate_held, _substrate_overdue = _split_jobs_by_substrate(_sched, due_jobs)
        if _substrate_held or _substrate_overdue:
            _note_substrate_units(_substrate_held + _substrate_overdue)

        # ESTOP lockdown, DOOR for cron (card t_7f6ccfc6): the hold is scoped by LANE, so it is
        # decided per job and lands BEFORE the advance — a held job stays due and fires as soon
        # as its lane is admitted, and nothing is silently skipped.
        due_jobs, _estop_held = _split_jobs_by_estop_lane(_sched, due_jobs)
        if _estop_held and verbose:
            _sched.logger.info(
                "%s - %d due job(s) held by the ESTOP lockdown's lane scope",
                _sched._hermes_now().strftime('%H:%M:%S'), len(_estop_held))

        if not due_jobs:
            # Idle tick: skip config load + pool setup, but still reap crashed jobs' MCP orphans.
            if _substrate_held:
                _sched.logger.info(
                    "%s - %d due job(s) held by substrate admission; nothing else due",
                    _sched._hermes_now().strftime('%H:%M:%S'), len(_substrate_held),
                )
            elif verbose:
                # Idle tick: skip config load + pool partitioning entirely (#33612 — the gateway ticker
                # calls tick(verbose=False) every 60s, so idle ticks previously fell through to
                # load_config()). Still run the post-tick MCP orphan sweep: main intentionally sweeps on
                # idle ticks so orphaned stdio children from crashed jobs are reaped even when nothing is
                # due.
                _sched.logger.info("%s - No jobs due", _sched._hermes_now().strftime('%H:%M:%S'))
            store_health.recheck_idle()
            _sched._sweep_mcp_orphans()
            return 0

        if store_health.dispatch_blocked(due_jobs):
            # Known-unwritable store, re-probed at most once a minute: every advance/claim would
            # fail, so skip them (the skip is recorded) and keep the tick's housekeeping alive.
            _sched._sweep_mcp_orphans()
            return 0

        if verbose:
            _sched.logger.info("%s - %s job(s) due", _sched._hermes_now().strftime('%H:%M:%S'), len(due_jobs))

        # Advance next_run_at for recurring jobs FIRST, under the lock, before any execution
        # (at-most-once). Re-advancing running jobs keeps the grace window alive; mark_job_run
        # overwrites it on completion. Composes with the claim-time advance in claim_job_for_fire.
        due_jobs = _advance_or_drop_recurring(_sched, due_jobs)
        if not due_jobs:
            _sched._sweep_mcp_orphans()
            return 0

        _max_workers = _sched._resolve_max_parallel_workers()
        if verbose:
            _sched.logger.info(
                "Running %d job(s) in parallel (max_workers=%s)",
                len(due_jobs),
                _max_workers if _max_workers else "unbounded")

        def _process_job(job: dict) -> bool:
            return _sched._process_due_job(job, adapters, loop, verbose)

        # Persistent pool, non-blocking dispatch. Already-running jobs are skipped; mark_job_run
        # re-arms next_run_at on completion, so no catch-up queue is needed.
        _results: list = []
        _all_futures: list = []
        pool = _sched._get_parallel_pool(_max_workers)
        for job in due_jobs:
            fut = _sched._submit_with_guard(job, pool, _process_job)
            if fut is None:
                continue
            _all_futures.append(fut)
            if not sync:
                _results.append(True)  # optimistically counted

        if sync:
            for f in concurrent.futures.as_completed(_all_futures):
                try:
                    _results.append(f.result())
                except Exception as exc:
                    _sched.logger.error("Cron job future failed: %s", exc)
                    _results.append(False)
            _sched._sweep_mcp_orphans()
            return sum(_results)

        _sched._sweep_mcp_orphans_when_all_done(_all_futures)
        return sum(_results)
    finally:
        _sched._release_tick_lock(lock_fd)
