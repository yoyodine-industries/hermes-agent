"""``hermes pause`` / ``hermes resume`` — the global emergency stop.

``pause`` writes a hold into the ESTOP registry at ``$HERMES_HOME/ESTOP``; cron, kanban and
new gateway turns halt on their next check (in-flight work is never killed). ``resume``
releases the CALLER'S OWN hold — never another holder's — and reports any that remain.
Ported from gastownhall/gastown estop.go (MIT).

Two scopes used to share this sentinel; ONE remains:

* ``hermes pause --lockdown --allow-profile P [--ttl D]`` is the only hold this verb arms. The
  stop holds every lane EXCEPT the ones named, for the leased window. The lanes are the key:
  **board placement is not a factor**, so an admitted lane spawns on any board and a held lane
  spawns on none. There is no ``--board``.

* a BARE ``hermes pause`` is NO LONGER a supported operation (operator ruling 2026-10-10). It
  used to arm ``mode=estop`` — the total panic button, no exemptions anywhere — and one leaked
  arm stranded every lane at once (37 ready + 3 review cards froze). It now REFUSES (rc=2) and
  prints the three scoped controls: one board (``hermes kanban boards set-dispatch <slug> off``),
  one job (``hermes cron pause <job_id>``), one run (``hermes pause --lockdown --allow-profile P
  --ttl <dur>``). Stopping the whole fleet is a COMPOSITION of those, one scope at a time.

``--allow-user`` (the operator's authenticated id) keeps messaging working THROUGH either
scope. Every hold carries its owner and a handle; ``--ttl`` arms a deadman that lifts only
ITS OWN hold if the window job dies before release.

WHO this command arms AS is resolved from the environment (``agent.estop.actor_handle``), not
from a default: an interactive operator session arms as ``operator``; an unattended caller
arms as ``bot:<profile>``, a dispatched card as ``card:<id>``. The hold is recorded under that
actor's own name, and the ``--owner``-shaped claim is kept on the record as ``claimed_owner``
rather than worn. A third-party re-arm that lands after the operator's resume needs
``--order`` (or HERMES_ESTOP_ORDER) — see ``agent.estop.order_gate`` — and is alerted to the
ops board. ``--json`` prints one machine-readable object on stdout (human notices move to
stderr).
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

# The lanes the operator's ruling names as the always-on set ("ops BOTS should always be
# enabled, but not ops BOARD", defcon t_067be5b6, 2026-09-27). Printed as the recommendation
# when a lockdown names no lane; never applied silently — the allowlist is the operator's.
#
# This is the POLICY seed, not a roster: each member must be a LIVE profile id, and the tuple
# is projected onto the live roster by :func:`recommended_lanes` before it is ever printed.
# `platform-worker` sat here until 2026-10-13 — a lane RENAMED to `default`, which the set
# already named — so the advice the refusal printed was itself refused by the arm path's own
# `_profile_is_real` gate: following the recommendation broke the pause it recommended.
RECOMMENDED_LANES = ("default", "platform-stl", "platform-coder")

# D9: the ops board and the lane the re-arm alert is filed to — the lane that owns host
# administration, `default` today (the seat `platform-worker` was renamed to). The pre-rename
# DISPLAY handle `yoyodine-majordomo` resolves nowhere, and a dispatched worker's filer fails
# CLOSED on it (kanban_db.create_task -> gate_assignee), so the alert could not be filed at all.
OPS_BOARD = "ops"
OPS_ALERT_ASSIGNEE = "default"


def _say(message: str, json_mode: bool) -> None:
    """Print a human line — to STDERR under ``--json``, so stdout stays parseable."""
    print(message, file=sys.stderr if json_mode else sys.stdout)


def _file_ops_alert(*, resume_at: str, actor: str, reason, order, ttl) -> dict:
    """D9: file ONE card on the ops board for a re-arm that overrode the operator's resume.

    Best-effort by contract: it NEVER changes the exit status of the pause, and its failure is
    returned (and recorded as a ledger event by the caller) rather than swallowed. Deduped on
    the RESUME timestamp through ``idempotency_key``, so a flapping re-arm files one card for
    the resume it overrode, not one per attempt.
    """
    title = f"ESTOP re-armed without an operator order (after the operator resume at {resume_at})"
    body = "\n".join([
        "Filed by `hermes pause` (D9 alert): a third-party actor re-armed the emergency stop",
        "AFTER the operator had resumed, carrying an order the platform did not adjudicate.",
        "",
        f"- actor: {actor}",
        f"- operator resume overridden: {resume_at}",
        f"- order given: {order}",
        f"- reason: {reason}",
        f"- ttl: {ttl}",
        "",
        "The pause IS in force (the arm landed). This card exists so the override is visible to",
        "the lane that owns host administration, not discovered later in a ledger nobody read.",
    ])
    try:
        from hermes_cli.kanban_db import create_task
        from hermes_cli.kanban_db_connect import connect
    except ImportError as exc:  # pragma: no cover - defensive
        return {"filed": False, "id": "", "detail": f"kanban unavailable: {exc}"}
    try:
        conn = connect(board=OPS_BOARD)
        try:
            task_id = create_task(
                conn,
                title=title,
                body=body,
                assignee=OPS_ALERT_ASSIGNEE,
                created_by="hermes-pause",
                idempotency_key=f"estop-rearm-after-resume-{resume_at}",
            )
        finally:
            conn.close()
    except Exception as exc:
        return {"filed": False, "id": "", "detail": f"{type(exc).__name__}: {exc}"}
    return {"filed": True, "id": task_id, "detail": ""}


def _print_history(limit: int, json_out: bool) -> int:
    """Operator-facing read of the hold history (the D6 ledger), oldest first.

    Answers *what was held, by whom, over which lanes, and whether it was lifted* from the
    append-only record beside the sentinel — the record that survives a lift. READ-ONLY: it
    never arms or lifts, so it is safe from ANY venue (a fenced worker may still read the
    record of the hold that is starving it). This is the surface the record exists for: the
    history is legible to the lane that needs it, not a file only the armer can see.
    """
    from agent.estop import _ledger_files, read_events

    rows = read_events()
    if limit and limit > 0:
        rows = rows[-limit:]
    sources = [str(p) for p in _ledger_files() if p.exists()]
    where = ", ".join(sources) if sources else "no ledger file written yet"
    if json_out:
        print(json.dumps(
            {"ledgers": sources, "count": len(rows), "events": rows},
            indent=2, sort_keys=True, default=str,
        ))
        return 0
    print(f"ESTOP hold history — ledger(s): {where}  "
          f"({len(rows)} row{'s' if len(rows) != 1 else ''} shown)")
    if not rows:
        print("  (no recorded holds — no arm or lift has been logged beside this sentinel)")
        return 0
    for row in rows:
        lanes = row.get("allow_profiles")
        if lanes is None:
            allow = row.get("allow")
            lanes = (allow or {}).get("profiles") if isinstance(allow, dict) else None
        scope = ", ".join(lanes) if lanes else (
            "total halt" if row.get("mode") == "estop" else "none")
        parts = [
            str(row.get("at") or "?"),
            f"{(row.get('event') or '?')!s:<16}",
            f"handle={row.get('handle') or '-'}",
            f"mode={row.get('mode') or '-'}",
            f"lanes=[{scope}]",
        ]
        if row.get("actor"):
            parts.append(f"actor={row['actor']}")
        if row.get("reason"):
            parts.append(f"reason={row['reason']}")
        # R3: the CAUSE and the VENUE of every release — "who lifted it, and why" — must stay
        # readable after the sentinel body (and with it the released lane list) is gone.
        if row.get("cause"):
            parts.append(f"cause={row['cause']}")
        if row.get("via"):
            parts.append(f"via={row['via']}")
        # t_7b226853: WHY the hold may not lift yet, and who else the arm let lift it.
        if row.get("purpose_cards"):
            parts.append(f"for={','.join(str(c) for c in row['purpose_cards'])}")
        if row.get("release_grant"):
            parts.append(f"may_lift={','.join(str(a) for a in row['release_grant'])}")
        print("  " + "  ".join(parts))
    return 0


def _arm_refusal(action: str = "arm") -> str | None:
    """Non-None when THIS process must not arm or lift a hold.

    Thin delegate to :func:`agent.estop.arm_admission`: the fence lives on the HOLD
    (``agent/estop.py``), so this command, the gateway's ``/pause`` path and a direct
    ``estop.acquire()``/``release()`` all enforce ONE policy, not three copies of it. A
    dispatched kanban worker and a delegated child are both work the fleet itself started:
    the lane being held would be the one releasing its own hold, which is the one thing the
    allowlist must never be — lane-editable. Interactive operator/ops-head contexts (and the
    yoyoflow runner that owns its own handle) arm and release normally.

    Returns the refusal STRING this module's callers print (``None`` when admitted), and
    fails OPEN on any probe error: nothing may block the operator's panic button.
    """
    try:
        from agent.estop import arm_admission
    except ImportError:  # pragma: no cover - defensive
        return None
    try:
        _admitted, _venue, refusal = arm_admission(action)
    except Exception:  # pragma: no cover - defensive
        return None
    return refusal or None


def _live_profile_names() -> list[str]:
    """Every live profile name, for an allowlist-typo refusal message."""
    try:
        from hermes_cli.profiles import list_profiles
    except ImportError:  # pragma: no cover - defensive
        return []
    try:
        return sorted({info.name for info in list_profiles()})
    except Exception:  # pragma: no cover - defensive
        return []


def _declared_roster_home() -> str:
    """The home whose ``profiles/`` roster a lane name must be judged against, if declared.

    An arm can be pointed at a home that is NOT the home that serves the lanes: the update
    flow rehearses its window against a sandbox ``HERMES_HOME`` precisely so the hold cannot
    strand the fleet, and it names the REAL lanes it would admit. Judged against the sandbox
    -- which carries no ``profiles/`` at all -- every lane read as UNKNOWN and the gate
    refused every rehearsal arm (measured 2026-11-03: 18 consecutive hermes-update runs died
    in ``drain_gate``; card t_53aeba04). The caller that knows where the roster lives declares
    it here; with nothing declared the gate answers exactly as it always has, from
    ``HERMES_HOME``.
    """
    return (os.environ.get("HERMES_ESTOP_ROSTER_HOME") or "").strip()


def _profile_is_real(name: str) -> bool:
    try:
        from hermes_cli.profiles import profile_exists
    except ImportError:  # pragma: no cover - defensive
        return True
    roster = _declared_roster_home()
    try:
        if roster:
            return bool(profile_exists(name, home=os.path.expanduser(roster)))
        return bool(profile_exists(name))
    except Exception:  # pragma: no cover - defensive
        return True


def recommended_lanes() -> tuple[str, ...]:
    """The always-on set, MINUS any name that is no longer a live profile.

    Keyed to the live roster through the SAME predicate the arm path judges by
    (:func:`_profile_is_real` -> ``hermes_cli.profiles.profile_exists``), never to the literal
    tuple, so a renamed lane leaves the recommendation instead of being printed as advice that
    the arming call then refuses. Fails OPEN with the full set when the predicate cannot be
    consulted: an unreadable roster is not evidence that a lane is dead.
    """
    return tuple(name for name in RECOMMENDED_LANES if _profile_is_real(name))


def _stale_recommended_lanes(live: tuple[str, ...]) -> list[str]:
    """The members :func:`recommended_lanes` DROPPED — a rename is reported, never silent."""
    return [name for name in RECOMMENDED_LANES if name not in live]


def _renew(handle: str, ttl, budget, json_out: bool) -> int:
    """``hermes pause --renew <handle>`` — push a LIVE hold's lease forward (D2).

    The one verb that keeps an armed section alive: a run-owned hold is a lease, and a live
    section renews while a dead one cannot, so *expiry means owner-dead within one lease
    period*. It never arms and never lifts: rc=3 when the hold layer refuses the venue or the
    handle names no live hold, rc=4 when the renewal could not be written.
    """
    from agent.estop import EstopRefusal, renew

    try:
        outcome = renew(handle, ttl=ttl, budget=budget)
    except EstopRefusal as exc:
        print(f"⛔ {exc}")
        return 3
    except OSError as exc:
        print(f"⛔ The renewal could NOT be recorded: {exc}")
        return 4
    if json_out:
        print(json.dumps(
            {
                "handle": outcome.handle,
                "renewed": outcome.renewed,
                "stale": outcome.stale,
                "expires_at": outcome.expires_at,
                "ttl_s": outcome.ttl_s,
                "owner_run": outcome.owner_run,
                "actor": outcome.actor,
                "ledger": outcome.ledger,
            },
            indent=2, sort_keys=True,
        ))
        return 0
    if outcome.stale:
        print(f"⛔ {outcome.message}")
        return 3
    print(f"⏱️  {outcome.message}")
    if outcome.owner_run:
        print(f"    owner run: {outcome.owner_run}")
    if not outcome.ledger:
        print("    ⚠ the ledger could not be written — this renewal is NOT recorded")
    return 0


def cmd_pause(args: argparse.Namespace) -> int:
    """Engage the global emergency stop (total, or lane-scoped with ``--lockdown``)."""
    from agent.estop import (
        ANY_VENUE, MODE_LOCKDOWN, EstopOrderRequired, EstopRefusal, EstopTotalHaltRetired,
        ORDER_ENV, actor_handle, arm, get_state, is_engaged, ledger_path, parse_duration,
        record_event, scoped_controls_help,
    )

    if getattr(args, "history", False):
        # READ-ONLY, and handled BEFORE the arm fence: any venue (including a fenced worker)
        # may read the record of the hold that is in force.
        return _print_history(int(getattr(args, "history_limit", 20) or 0),
                              bool(getattr(args, "json", False)))

    if getattr(args, "renew", None):
        # D2 — RENEWAL is the liveness proof of a run-owned hold: it pushes the lease forward
        # and records it, and it armed or lifted nothing. Handled before the arm fence so the
        # HOLD layer answers (with rc=3 either way), exactly as it does for arm/lift.
        return _renew(args.renew, getattr(args, "ttl", None),
                      getattr(args, "budget", None), bool(getattr(args, "json", False)))

    lanes = list(getattr(args, "allow_profile", None) or [])
    lockdown = bool(getattr(args, "lockdown", False))
    reason = getattr(args, "reason", None)

    if not lockdown:
        # RETIRED OPERATION (operator ruling 2026-10-10): a hold is LEGAL iff it names a scope.
        # A bare `hermes pause` armed a fleet-wide halt, and ONE leaked arm stranded every lane
        # at once (37 ready + 3 review cards froze; no bot could lift it). Refused for EVERY
        # venue, before any hold exists — nothing is written.
        print("⛔ Refusing to arm a fleet-wide emergency stop: it names no scope, so one leaked")
        print("   hold would strand every lane at once. Stop what you meant to stop, by scope:")
        print(scoped_controls_help("     "))
        if lanes or getattr(args, "allow_user", None):
            print("   --allow-profile/--allow-user do not scope a stop on their own — they name who")
            print("   keeps working THROUGH one. A hold that names a scope is:")
            print("     hermes pause --lockdown --allow-profile <lane> --ttl <dur> --reason \"…\"")
        return 2

    refusal = _arm_refusal()
    if refusal:
        print(f"⛔ Refusing to arm the emergency stop: {refusal}.")
        print("   The stop is operator/ops-head owned: a lane cannot arm it for itself, and the")
        print("   worker whose card a hold is starving cannot be the thing that lifts it.")
        return 3

    if not lanes:
        print("⛔ --lockdown names no lane — refusing to arm a lockdown that admits nobody.")
        live = recommended_lanes()
        if live:
            print("   Pass --allow-profile for at least one lane "
                  f"(recommended: {', '.join(live)}).")
        else:
            print("   Pass --allow-profile for at least one lane.")
        stale = _stale_recommended_lanes(live)
        if stale:
            # A RENAME, not a silent drop: the operator learns the lane moved instead of being
            # handed a shorter list with no reason beside it.
            print(f"   note: no live profile named {', '.join(stale)} — the recommendation is"
                  " drawn from the live roster, so a renamed lane is dropped, never advised.")
        print("   An empty lockdown holds the very lanes it was meant to let through.")
        return 2

    unknown = [name for name in lanes if not _profile_is_real(name)]
    if unknown and lockdown:
        print(f"⛔ Unknown profile(s) in --allow-profile: {', '.join(unknown)} — refusing to arm.")
        print("   The lane gate fails CLOSED on an unknown id (unknown ids grant nothing), so")
        print("   this lockdown would hold the very lane it meant to admit.")
        roster = _declared_roster_home()
        if roster:
            print(f"   Roster judged: {os.path.expanduser(roster)}/profiles "
                  "(HERMES_ESTOP_ROSTER_HOME)")
        live = _live_profile_names()
        if live:
            print(f"   Live profiles: {', '.join(live)}")
        return 2

    ttl = getattr(args, "ttl", None)
    if ttl and parse_duration(ttl) is None:
        print(f"⛔ Invalid --ttl {ttl!r} — use a duration such as 45m, 90m or 2h. NOT pausing.")
        return 2

    allow = {
        "user_ids": list(getattr(args, "allow_user", None) or []),
        "profiles": lanes,
        "jobs": list(getattr(args, "allow_job", None) or []),
    }
    mode = MODE_LOCKDOWN
    json_out = bool(getattr(args, "json", False))
    actor = actor_handle()
    order = (getattr(args, "order", None) or os.environ.get(ORDER_ENV) or "").strip() or None
    # Card t_7b226853: WHO ELSE may lift this hold, and WHAT it is for, are both decided HERE,
    # at the arm, and signed onto the hold. A release cannot invent either afterwards.
    release_grant = [str(item).strip() for item in (getattr(args, "release_by", None) or [])
                     if str(item).strip()]
    if getattr(args, "release_by_any_venue", False):
        release_grant.append(ANY_VENUE)
    purpose_cards = [str(item).strip() for item in (getattr(args, "purpose_card", None) or [])
                     if str(item).strip()]
    already = is_engaged()
    try:
        outcome = arm(
            reason=reason, allow=allow, ttl=ttl, mode=mode, actor=actor, order=order,
            budget=getattr(args, "budget", None),
            purpose=purpose_cards or None, release_grant=release_grant or None,
            # A repeated `hermes pause` is idempotent for its OWN holder: it replaces the entry
            # recorded under this actor, never stacking a second hold for the same venue.
            replace_owner=True,
        )
    except EstopOrderRequired as exc:
        # D8: the venue is admitted, but this arm would resurrect a stop the operator lifted
        # and carries no order. Nothing was written — the sentinel is untouched.
        print(f"⛔ {exc}")
        return 5
    except EstopTotalHaltRetired as exc:
        # The HOLD refuses a fleet-wide halt (agent/estop.py): the pre-check above and this
        # catch are the same rule, and this one is what a caller that skipped the pre-check
        # hits. Nothing was written.
        print(f"⛔ {exc}")
        return 2
    except EstopRefusal as exc:
        # The HOLD itself refused this venue (agent/estop.py::arm_admission), i.e. exactly the
        # refusal the pre-check above prints. Same leading shape, rc=3, nothing armed —
        # whatever surface got here (this CLI, the gateway, a direct acquire()).
        print(f"⛔ {exc}")
        return 3
    except OSError as exc:
        # A pause the operator believes is armed but that never reached the disk is the one
        # failure this command must never hide.
        print(f"⛔ The pause could NOT be recorded: {exc}")
        return 4

    path = outcome.path
    # Attribution facts that must survive BOTH output modes (under --json they go to stderr,
    # so stdout stays one parseable object).
    if outcome.renamed:
        _say(
            f"    ⚠ armed as {outcome.owner}: the body's claim '{outcome.claimed_owner}' is "
            "RECORDED, not worn (agent.estop.actor_handle decided who may wear what).",
            json_out,
        )
    if not outcome.verified:
        _say(
            "    ⚠ no provenance key could be written: this hold is UNSIGNED and will read "
            "back as unverified — a TOTAL halt.",
            json_out,
        )
    if not outcome.ledger:
        _say("    ⚠ the ledger could not be written — this arm is NOT recorded.", json_out)
    if outcome.after_resume:
        _say(
            f"    ⚠ RE-ARM over the operator's resume: {outcome.actor} re-armed the stop the "
            f"operator lifted at {outcome.after_resume}.", json_out,
        )
        _say(f"      order carried: {outcome.order}", json_out)
        _say(f"      ledger: {ledger_path()}", json_out)
        alert = _file_ops_alert(
            resume_at=outcome.after_resume, actor=outcome.actor, reason=reason,
            order=outcome.order, ttl=ttl,
        )
        recorded = record_event(
            "alert", sentinel=Path(path), path=str(path), action="arm_after_resume",
            actor=outcome.actor, filed=alert["filed"], task=alert["id"] or None,
            detail=alert["detail"] or None, after_resume=outcome.after_resume,
        )
        if alert["filed"]:
            _say(
                f"      alert card {alert['id']} filed on the '{OPS_BOARD}' board to "
                f"{OPS_ALERT_ASSIGNEE}", json_out,
            )
        else:
            _say(
                f"      ⚠ the ops alert card could NOT be filed ({alert['detail']}) — recorded "
                "as a ledger event instead", json_out,
            )
        if not recorded:
            _say("      ⚠ the ledger could not be written — this re-arm is NOT recorded", json_out)

    if json_out:
        # D10: the exact machine shape (sorted, stable keys).
        print(json.dumps(
            {
                "handle": outcome.handle,
                "owner": outcome.owner,
                "actor": outcome.actor,
                "mode": outcome.mode,
                "path": outcome.path,
                "order": outcome.order,
                "verified": outcome.verified,
                "ttl_s": outcome.ttl_s,
                "purpose": list(outcome.purpose),
                "release_grant": list(outcome.release_grant),
            },
            indent=2, sort_keys=True,
        ))
        return 0

    state = get_state() or {}
    verb = "Still held" if already else "Hold armed"
    detail = f" — reason: {state.get('reason')}" if state.get("reason") else ""
    print(f"⏸️  {verb}{detail} ({mode})")
    print(f"    sentinel: {path}")
    print(f"    handle:   {outcome.handle}   (release this one: "
          f"`hermes resume --handle {outcome.handle}`)")
    deadline = f" until {state['expires_at']}" if state.get("expires_at") else " until released"
    print(f"    scope: hold {outcome.handle} lanes=[{', '.join(lanes)}]{deadline}")
    if outcome.purpose:
        print(f"    for: {', '.join(outcome.purpose)} — this hold will NOT lift while any of")
        print("    them is non-terminal (the holder may still end it early with --purpose-met).")
    if outcome.release_grant:
        print(f"    may also be lifted by: {', '.join(outcome.release_grant)}")
    print("    those lanes keep working; every other lane's cards and cron jobs are HELD per")
    print("    item and recorded, never silently skipped. A board is NOT a key: an admitted lane")
    print("    spawns on any board, a held lane on none.")
    if unknown:
        print(
            f"    note: no live profile named {', '.join(unknown)} — the lane gate fails CLOSED, "
            "so that name admits nobody")
    allowed = state.get("allow") or {}
    if allowed.get("user_ids"):
        print(f"    allowlist (turns): {', '.join(allowed['user_ids'])} — served through the pause")
    if state.get("expires_at"):
        bound = f"--ttl {ttl}" if ttl else (
            f"--budget {getattr(args, 'budget', None) or '30m'} (default lease)")
        print(f"    deadman: auto-resumes at {state['expires_at']} ({bound})")
    print("    In-flight work keeps running. `hermes resume` releases YOUR hold only.")
    return 0


def cmd_resume(args: argparse.Namespace) -> int:
    """Release a hold — the caller's own, or the one ``--handle``/``--owner`` names.

    ``--all`` is RETIRED as a recovery path (operator ruling 2026-10-10): it lifts only a
    PRE-RULING ``mode: estop`` hold, from any admitted venue, and is logged as such.
    """
    from agent.estop import (
        EstopRefusal, actor_handle, holds, is_engaged, is_legacy_total, release,
        resume_all_refusal, sentinel_path,
    )

    refusal = _arm_refusal("lift")
    if refusal:
        print(f"⛔ Refusing to lift an emergency-stop hold: {refusal}.")
        print("   Release must come from the hold's own holder, not from the work it holds.")
        return 3

    handle = getattr(args, "handle", None)
    owner = getattr(args, "owner", None)
    lift_all = bool(getattr(args, "all", False))
    json_out = bool(getattr(args, "json", False))
    asked = [name for name, given in (("--handle", handle), ("--owner", owner), ("--all", lift_all))
             if given]
    if len(asked) > 1:
        print(f"⛔ Pass ONE of --handle/--owner/--all, not {len(asked)} of them ({', '.join(asked)}).")
        return 2

    if lift_all:
        # `--all` is the fleet-wide override, and it is no longer an exit: every hold is
        # nameable and liftable BY HANDLE, from any admitted venue (the ops seat included).
        # The single exception is PRE-RULING state — a `mode: estop` hold left by older bytes,
        # under a name nobody owns — which is lifted here, once, loudly, and logged.
        legacy = [hold for hold in holds() if is_legacy_total(hold)]
        if not legacy:
            print(f"⛔ {resume_all_refusal()}")
            live = holds()
            if live:
                print("   Live holds (lift the one you mean, by handle):")
                for hold in live:
                    print(f"     {hold['handle']}  owner={hold.get('owner')}  "
                          f"mode={hold.get('mode')}")
            return 2
        print("⚠  `hermes resume --all` is RETIRED — running its one-time legacy path for")
        print(f"   pre-ruling `mode: estop` hold(s): {', '.join(hold['handle'] for hold in legacy)}")
        print("   Logged as release{cause: all}. Every OTHER holder's scope is left untouched.")

    actor = actor_handle()
    if not is_engaged():
        if json_out:
            print(json.dumps(
                {"released": [], "actor": actor, "unverified_cleared": 0, "remaining": []},
                indent=2, sort_keys=True,
            ))
        else:
            print(f"Hermes is not paused (no live hold at {sentinel_path()}).")
        return 0

    try:
        result = release(handle=handle, owner=owner, actor=actor, all_holds=lift_all,
                         purpose_met=bool(getattr(args, "purpose_met", False)))
    except EstopRefusal as exc:
        # The HOLD refused this venue (agent/estop.py::arm_admission) — same shape as the
        # pre-check above. The live hold stays in force: nothing was lifted.
        print(f"⛔ {exc}")
        print("   Release must come from the hold's own holder, not from the work it holds.")
        return 3
    if result.forbidden:
        # D7: admitted, but this is not the caller's to lift. Exit 6, distinct from a stale
        # handle (rc=2) and from "nothing released" (rc=3), so a script can tell them apart.
        print(f"⛔ {result.message}")
        if result.remaining:
            print(f"   Still held: {', '.join(sorted(result.remaining_owners))}")
        return 6
    if result.purpose_unfinished:
        # Card t_7b226853: the caller may well be the holder — the WORK the hold exists for is
        # not finished. Exit 7 is distinct from forbidden (6): the remedy is "finish the card"
        # or the holder's explicit --purpose-met, not "get a different venue".
        print(f"⛔ {result.message}")
        if result.remaining:
            print(f"   Still held: {', '.join(sorted(result.remaining_owners))}")
        return 7
    if result.stale:
        print(f"⛔ Release refused: {result.message}")
        print("   Nothing was released — a blind release would lift someone else's scope.")
        return 2
    if not result.released:
        print(f"Nothing released: {result.message}")
        if result.remaining:
            print(f"Still held by: {', '.join(result.remaining_owners)} — this is NOT a resume.")
        return 3

    if not result.ledger:
        print("⚠  the ledger could not be written — this release is NOT recorded (the re-arm")
        print("   gate reads those records, so a later third-party arm will not be gated).")

    if json_out:
        # D10: the exact machine shape.
        print(json.dumps(
            {
                "released": list(result.handles),
                "actor": result.actor,
                "unverified_cleared": result.unverified_cleared,
                "remaining": sorted(result.remaining_owners),
                "authority": result.authority,
                "purpose_cards": list(result.purpose_cards),
            },
            indent=2, sort_keys=True,
        ))
        return 0

    print(f"▶️  {result.message}")
    if result.remaining:
        print(f"    STILL HELD by {', '.join(result.remaining_owners)} — the fleet is NOT resumed.")
        print("    Each remaining hold keeps its own scope until its holder releases it.")
    else:
        print("    Hermes resumed — dispatch picks up on the next tick.")
    return 0


def build_pause_parser(subparsers) -> None:
    """Attach the ``pause`` and ``resume`` subcommands to ``subparsers``."""
    pause_parser = subparsers.add_parser(
        "pause", help="Arm a SCOPED hold: pause cron/kanban dispatch and new gateway turns",
        description="Arm a SCOPED hold over new work only — cron dispatch, kanban dispatch, "
            "and new gateway turns — until `hermes resume`. In-flight work is never "
            "killed. The one hold this verb arms is `--lockdown --allow-profile <lane> "
            "[--ttl <dur>]`: it holds every lane EXCEPT the ones named, for the leased "
            "window. There is no --board (the lock is on the lane) and NO fleet-wide stop: "
            "a bare `hermes pause` refuses and names the three scoped controls (one "
            "board / one job / one run). See the operator ruling of 2026-10-10.")
    pause_parser.add_argument(
        "--reason", default=None, help="Optional reason stored in the sentinel and shown to users")
    pause_parser.add_argument(
        "--lockdown", action="store_true",
        help="REQUIRED for a scoped hold: hold every lane EXCEPT the ones in --allow-profile "
             "(at least one lane). Without it the verb refuses — the fleet-wide stop is retired")
    pause_parser.add_argument(
        "--allow-profile", action="append", default=None, metavar="PROFILE",
        help="Lane admitted through --lockdown (repeatable; validated against the live "
             "profile roster) — the lanes that keep working while every other lane is held")
    pause_parser.add_argument(
        "--allow-job", action="append", default=None, metavar="JOB",
        help="Cron job (id or name) admitted through --lockdown (repeatable) — the JOB-level "
             "exemption, so a window never holds its own release leg. The engine ALSO reserves "
             "the release carriers (deploy-train, hermes-update) structurally, so this is "
             "belt-and-braces rather than the only guard.")
    pause_parser.add_argument(
        "--allow-user", action="append", default=None, metavar="ID",
        help="Authenticated user id served through the pause (repeatable) — normally the operator's")
    pause_parser.add_argument(
        "--ttl", default=None, metavar="DUR",
        help="Deadman: auto-lift THIS hold after this long (e.g. 45m, 90m, 2h, or seconds). "
            "Bounds a window job that dies between arm and release. With no --ttl the "
            "section's --budget applies, so a hold always carries a deadline.")
    pause_parser.add_argument(
        "--budget", default=None, metavar="DUR",
        help="The SECTION's declared budget: the lease applied when --ttl is not given "
             "(default 30m). A run-owned hold is a lease — never unbounded.")
    pause_parser.add_argument(
        "--renew", default=None, metavar="HANDLE",
        help="Push the lease of this LIVE hold forward and record the renewal. Renewal is "
             "the liveness proof of a run-owned hold: a live section renews, a dead one "
             "cannot, so expiry means owner-dead within one lease period. Arms/lifts nothing; "
             "a handle naming no live hold is refused (rc=3).")
    pause_parser.add_argument(
        "--order", default=None, metavar="TEXT",
        help="The authority for a re-arm that lands AFTER the operator's resume (also "
             "HERMES_ESTOP_ORDER). Without one such an arm is refused (rc=5): it would "
             "resurrect a stop the operator lifted, silently.")
    pause_parser.add_argument(
        "--release-by", action="append", default=None, metavar="ACTOR",
        help="Also allow ACTOR to lift THIS hold (repeatable — e.g. an ops-seat handle). "
             "Recorded AND SIGNED at arm time: a release cannot grant itself the right to "
             "lift a hold it did not arm.")
    pause_parser.add_argument(
        "--release-by-any-venue", action="store_true",
        help="Record the pre-card behaviour on THIS hold: any admitted venue may lift it "
             "(the ops-seat un-strand path). Off by default — a fleet hold is its holder's.")
    pause_parser.add_argument(
        "--purpose-card", action="append", default=None, metavar="CARD",
        help="The card this hold EXISTS FOR (repeatable). A release refuses while it is "
             "non-terminal (rc=7), so a window cannot be voided mid-landing. Card ids named "
             "in --reason are picked up automatically.")
    pause_parser.add_argument(
        "--history", action="store_true",
        help="Print the ESTOP hold history (the append-only ledger beside the sentinel) and "
             "exit. READ-ONLY — it neither arms nor lifts; it shows what was held, by whom, "
             "over which lanes, and whether it was released.")
    pause_parser.add_argument(
        "--history-limit", type=int, default=20, metavar="N",
        help="With --history, show only the newest N rows (default 20; 0 shows every row)")
    pause_parser.add_argument(
        "--json", action="store_true",
        help="Print one machine-readable object on stdout "
             "{handle, owner, actor, mode, path, order, verified, ttl_s}; notices go to stderr")
    pause_parser.set_defaults(func=cmd_pause)

    resume_parser = subparsers.add_parser(
        "resume", help="Lift a hold set by `hermes pause` (your own, or the one named)",
        description="Release a hold: the calling holder's OWN, or the one named by "
            "--handle/--owner. Any hold may be lifted BY HANDLE from an admitted venue — "
            "that is how the ops seat un-strands the fleet without the operator. NEVER "
            "silently another holder's: a co-holder's hold that remains is reported and the "
            "fleet is not resumed. `--all` is RETIRED as a recovery path: it refuses with an "
            "explanation naming the by-handle release and the scoped controls, and lifts only "
            "a PRE-RULING `mode: estop` hold left by older bytes (one-time, logged, and "
            "executable by any admitted venue).")
    resume_parser.add_argument(
        "--handle", default=None, metavar="H",
        help="Release exactly this hold (the value in `hermes pause --history`). Only its "
             "HOLDER, the operator, or an actor the arm named in --release-by may lift it "
             "(rc=6 otherwise); a card-scoped hold ALSO refuses while its card is "
             "non-terminal (rc=7). A stale handle is refused, never silently ignored.")
    resume_parser.add_argument(
        "--purpose-met", action="store_true",
        help="The HOLDER's assertion that the card(s) this hold exists for are finished "
             "early. Required to lift a card-scoped hold while a card is still non-terminal; "
             "refused for a caller that is not the hold's holder (or the operator).")
    resume_parser.add_argument(
        "--owner", default=None, metavar="OWNER",
        help="Release the holds owned by OWNER. Releasing a hold THE OPERATOR armed is "
             "refused (rc=6); a bot-armed hold that merely CLAIMS `operator` is not that "
             "hold — an admitted venue lifts it (R2).")
    resume_parser.add_argument(
        "--all", action="store_true",
        help="RETIRED as a recovery path. Lifts ONLY a pre-ruling `mode: estop` hold (legacy "
             "state under a name nobody owns), from any admitted venue, logged as "
             "release{cause: all}; with none on disk it refuses and names the by-handle "
             "release plus the scoped controls")
    resume_parser.add_argument(
        "--json", action="store_true",
        help="Print one machine-readable object on stdout "
             "{released, actor, unverified_cleared, remaining}")
    resume_parser.set_defaults(func=cmd_resume)
