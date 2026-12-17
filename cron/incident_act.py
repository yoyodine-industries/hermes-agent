"""Cron failure incidents ACT: one deterministic act for every failure class.

Design ruling: t-5d13c2c10e (platform-stl 2026-12-15).  ``cron.incidents`` detects and groups
failures; before this module a ``detected`` row was a TERMINAL resting state - 104 of them sat
unconsumed on the live ledger, no row ever reached an owner.  This module is the missing
consumption, deliberately deterministic - no inference, no prose a human must interpret:

  * THRESHOLD by failure type: ``config``, ``auth``, ``script`` and ``unreachable_path`` act at
    N=1 (the job cannot recover by itself); every other (transient) type acts at
    ``cron.failure_nudge_threshold`` (default 3), the same number ``_failure_streak_nudge``
    already computes.
  * ONE CARD per incident id through the yaanban board seam, idempotency key
    ``cron_incident:<incident_id>``, routed by the job's declared ``owner_lane`` else a
    job-id/name prefix table else ``default`` (the platform worker seat) on board ``platform``.
  * CARD ID / BOARD recorded on the incident row (the existing routing columns) or the failure
    recorded in ``unreachable_card_error`` - a failure-to-act is itself observable.
  * PARK the job (the existing cron pause flag) with the resume condition written in the card
    body and on the incident: ``incident closed/resolved OR job config edited``.  A parked job
    is resumed only when that condition evaluates true (``resume_parked_jobs``).
  * BACKLOG SWEEP: every incident in ``detected``/``alerted`` with no card id whose age exceeds
    ``cron.incident_dispatch_within_minutes`` (default 60) is acted on regardless of N, oldest
    first and bounded (``--limit`` via ``cron.incident_sweep_limit``, default 20).

Every step is best-effort and never raises into the scheduler: the act's failure is written to
the incident row the operator reads the failure on.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import subprocess
import sys
from dataclasses import dataclass
from typing import Any, Callable, Optional

logger = logging.getLogger(__name__)

#: Failure types that act at the first failure: the job cannot recover by itself.
IMMEDIATE_FAILURE_TYPES = frozenset({"config", "auth", "script", "unreachable_path"})
DEFAULT_NUDGE_THRESHOLD = 3
DEFAULT_DISPATCH_WITHIN_MINUTES = 60
DEFAULT_SWEEP_LIMIT = 20

#: The yaanban board seam: the one door a non-yaanban process files a card through.
DEFAULT_FILER_PATH = "/opt/hermes_prod/yaan-platform/scripts/board_file_card.py"
FILER_ENV = "HERMES_CRON_INCIDENT_FILER"
CARD_AUTHOR = "cron-incident-act"
KEY_PREFIX = "cron_incident:"

#: Deterministic owner resolution: a job's declared ``owner_lane`` first, else the job-id/name
#: prefix table below, else DEFAULT_OWNER.  Unowned is NEVER an excuse.
DEFAULT_OWNER = "default"
DEFAULT_BOARD = "platform"
OWNER_BY_PREFIX = {
    "cross-markets": "research-stl",
    "fundamental": "research-stl",
    "material-events": "research-stl",
    "trading-strategy": "research-stl",
    "price-extraction": "research-stl",
    "atc": "research-stl",
    "yaan-main": "research-stl",
    "financially": "financially-stl",
}
BOARDS = ("platform", "research", "financially")

#: The resume condition written in the card body, on the incident and in the job's pause reason.
RESUME_CONDITION = "incident closed/resolved OR job config edited"
PARK_PREFIX = "cron-incident "
_PARK_RE = re.compile(
    r"^cron-incident (?P<incident>\S+): parked until .*\(config_sig=(?P<sig>[0-9a-f]+)\)$"
)

#: Fields that change on every run/tick and are NOT part of the job's config: excluded from the
#: signature that answers "was the job's config edited since it was parked?".
_VOLATILE_JOB_KEYS = frozenset({
    "created_at", "enabled", "state", "paused_at", "paused_reason", "failure_streak",
    "last_status", "last_error", "last_run_at", "last_failure", "last_result",
    "last_delivery_error", "last_delivery_unverified", "last_dispatch", "next_run_at",
    "fire_claim", "model_snapshot", "provider_snapshot", "schedule_display", "monitor_state",
    "quota_hold", "last_duration", "repeat", "latest_execution", "live_execution",
})


@dataclass
class ActResult:
    """What the act did (or declined to do) for one incident."""

    incident_id: str
    acted: bool = False
    card_id: Optional[str] = None
    board: str = DEFAULT_BOARD
    owner: str = DEFAULT_OWNER
    parked: bool = False
    error: Optional[str] = None
    threshold: int = 1
    streak: int = 0
    reason: str = ""
    resume_condition: str = RESUME_CONDITION


def _cron_cfg(cfg: Optional[dict]) -> dict:
    if isinstance(cfg, dict) and isinstance(cfg.get("cron"), dict):
        return cfg["cron"]
    return {}


def load_cfg() -> dict:
    """The live config; a broken load must never stop the act (an empty config is the default)."""
    try:
        from hermes_cli.config import load_config

        loaded = load_config()
        return loaded if isinstance(loaded, dict) else {}
    except Exception:
        return {}


def threshold_for(failure_type: str, cfg: Optional[dict] = None) -> int:
    """Consecutive-failure count at which this failure type acts. 0 = acts disabled."""
    if str(failure_type or "") in IMMEDIATE_FAILURE_TYPES:
        return 1
    raw = _cron_cfg(cfg).get("failure_nudge_threshold", DEFAULT_NUDGE_THRESHOLD)
    try:
        value = int(raw)
    except (TypeError, ValueError):
        value = DEFAULT_NUDGE_THRESHOLD
    if value <= 0:
        return 0
    return value


def current_streak(job: Optional[dict]) -> int:
    """This run's consecutive-failure count (the failure message is composed BEFORE the run is
    recorded, exactly as ``_failure_streak_nudge`` computes it)."""
    return int((job or {}).get("failure_streak") or 0) + 1


def owner_for_job(job_id: str, job: Optional[dict] = None) -> str:
    """The lane that owns the job's fix: declared ``owner_lane``, else prefix table, else default."""
    job = job or {}
    declared = str(job.get("owner_lane") or "").strip()
    if declared:
        return declared
    name = str(job.get("name") or "").strip().lower()
    ident = str(job.get("id") or job_id or "").strip().lower()
    haystack = f"{ident} {name}"
    for prefix, lane in OWNER_BY_PREFIX.items():
        if prefix in haystack:
            return lane
    return DEFAULT_OWNER


def board_for_owner(owner: str) -> str:
    """The board that serves the owner's domain."""
    domain = str(owner or "").split("-", 1)[0].strip().lower()
    return domain if domain in BOARDS else DEFAULT_BOARD


def job_config_signature(job: Optional[dict]) -> str:
    """A stable fingerprint of the job's CONFIG (volatile run state excluded)."""
    payload = {}
    for key in sorted((job or {}).keys()):
        if key in _VOLATILE_JOB_KEYS or str(key).startswith("_"):
            continue
        payload[key] = (job or {})[key]
    blob = json.dumps(payload, sort_keys=True, default=str, separators=(",", ":"))
    return hashlib.sha256(blob.encode()).hexdigest()[:12]


def dedupe_key(incident_id: str) -> str:
    """One card per incident id; the board holds the key."""
    return f"{KEY_PREFIX}{incident_id}"


def card_title(job_id: str, job_name: Optional[str], failure_type: str, incident_id: str) -> str:
    return (f"[CRON-INCIDENT] cron job {job_name or job_id} failing ({failure_type}) "
            f"incident {incident_id}")


def card_body(*, incident_id: str, job_id: str, job_name: Optional[str], failure_type: str,
              owner: str, error: str, streak: int, threshold: int) -> str:
    return (
        f"A scheduled job's failure was recorded as incident `{incident_id}` and this is the ONE "
        f"card that consumes it (idempotency key `{dedupe_key(incident_id)}`).\n\n"
        f"- job: `{job_name or job_id}` (`{job_id}`)\n"
        f"- failure type: `{failure_type}`\n"
        f"- consecutive failures: {streak} (threshold for this class: {threshold})\n"
        f"- owner: `{owner}`\n\n"
        f"MEASURED FAILURE (the job's own error text, redacted):\n\n"
        f"```\n{error}\n```\n\n"
        f"THE JOB IS PARKED until the resume condition is true: "
        f"**{RESUME_CONDITION}**. Close this card once fixed; editing the job's config "
        f"(`hermes cron edit {job_id} ...`) also resumes it on the next tick.\n\n"
        f"This card is filed once per incident id; a changed error mints a new incident and a "
        f"new card."
    )


class BoardSeamFiler:
    """File one card through the yaanban board seam (``board_file_card.py``), in its own process.

    The seam answers one JSON object ``{"id": ..., "replayed": ...}`` on rc=0 and exits
    non-zero with its own words on refusal.  A non-zero exit raises with that text so the
    caller records it in ``unreachable_card_error``.
    """

    def __init__(self, path: Optional[str] = None, *, timeout: int = 60):
        self.path = path
        self.timeout = timeout

    def resolve_path(self) -> str:
        return self.path or os.environ.get(FILER_ENV) or DEFAULT_FILER_PATH

    def __call__(self, *, title: str, body: str, key: str, assignee: str, board: str) -> str:
        path = self.resolve_path()
        if not os.path.isfile(path):
            raise RuntimeError(f"board seam not found at {path}")
        cmd = [
            sys.executable, path,
            "--board", board,
            "--title", title,
            "--body", body,
            "--key", key,
            "--assignee", assignee,
            "--created-by", CARD_AUTHOR,
        ]
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=self.timeout)
        if proc.returncode != 0:
            detail = (proc.stderr or proc.stdout or f"exit {proc.returncode}").strip()
            raise RuntimeError(detail[:500] or f"board seam exited {proc.returncode}")
        text = (proc.stdout or "").strip()
        lines = [ln for ln in text.splitlines() if ln.strip()]
        try:
            payload = json.loads(lines[-1] if lines else "")
        except Exception as exc:
            raise RuntimeError(f"board seam printed no JSON card id ({exc}): {text[:300]}")
        card_id = str((payload or {}).get("id") or "").strip()
        if not card_id:
            raise RuntimeError(f"board seam answered no card id: {payload}")
        return card_id


def _default_parker(job_id: str, incident_id: str, config_sig: str) -> bool:
    """Park the job with the existing cron pause flag; the reason carries the resume condition."""
    from cron import jobs as cron_jobs

    if not cron_jobs.get_job(job_id):
        return False
    reason = (
        f"{PARK_PREFIX}{incident_id}: parked until {RESUME_CONDITION} "
        f"(config_sig={config_sig})"
    )
    return cron_jobs.pause_job(job_id, reason=reason) is not None


def _record(incident_id: str, *, card_id: Optional[str], board: Optional[str],
            error: Optional[str]) -> None:
    try:
        from cron.incidents import record_unreachable_card

        record_unreachable_card(incident_id, card_id=card_id, board=board, error=error)
    except Exception as exc:
        logger.debug("incident act recording failed for %s: %s", incident_id, exc)


def _record_parked(incident_id: str) -> None:
    try:
        from cron.incidents import record_incident_parked

        record_incident_parked(incident_id, RESUME_CONDITION)
    except Exception as exc:
        logger.debug("incident park recording failed for %s: %s", incident_id, exc)


def act_on_incident(
    incident: Optional[dict], job: Optional[dict], cfg: Optional[dict] = None, *,
    filer: Optional[Callable[..., str]] = None,
    parker: Optional[Callable[[str, str, str], bool]] = None,
    force: bool = False,
) -> ActResult:
    """ACT on one incident: file ONE card, record it, park the job.  Never raises."""
    incident = dict(incident or {})
    incident_id = str(incident.get("id") or "")
    if not incident_id:
        return ActResult(incident_id="", reason="no incident to act on")
    failure_type = str(incident.get("failure_type") or "unknown")
    cfg = cfg if isinstance(cfg, dict) else load_cfg()
    threshold = threshold_for(failure_type, cfg)
    streak = current_streak(job)
    job_id = str(incident.get("job_id") or (job or {}).get("id") or "")
    job_name = (job or {}).get("name")

    if str(incident.get("state") or "") == "closed":
        # The operator acked this signature: closed is terminal for it. Acting would resurrect
        # an acked incident (new card + parked job) on the next repeat of the same error.
        return ActResult(
            incident_id=incident_id, acted=False, threshold=threshold, streak=streak,
            reason="incident closed by operator (acked)",
        )

    existing = str(incident.get("unreachable_card_id") or "").strip()
    if existing:
        owner = str(incident.get("owner_lane") or "") or owner_for_job(job_id, job)
        board = str(incident.get("unreachable_card_board") or board_for_owner(owner))
        parked = bool(incident.get("parked_at"))
        if not parked and job_id:
            # A prior failure filed the card but the park did not land: retry the park here
            # instead of leaving the job running forever behind an "already acted" verdict.
            park_fn = parker or _default_parker
            sig = job_config_signature(job)
            try:
                parked = bool(park_fn(job_id, incident_id, sig))
            except Exception as exc:
                logger.warning("incident act park failed for %s/%s: %s", incident_id, job_id, exc)
            if parked:
                _record_parked(incident_id)
        return ActResult(
            incident_id=incident_id, acted=False, card_id=existing,
            board=board, owner=owner, parked=parked, threshold=threshold,
            streak=streak, reason="already acted: the incident already names its card",
        )
    if not force and threshold and streak < threshold:
        return ActResult(
            incident_id=incident_id, acted=False, threshold=threshold, streak=streak,
            reason=(f"below threshold: {failure_type} acts at {threshold} consecutive "
                    f"failure(s); this is failure {streak}"),
        )
    if not force and threshold == 0:
        return ActResult(
            incident_id=incident_id, acted=False, threshold=0, streak=streak,
            reason="incident act disabled for this failure type (cron.failure_nudge_threshold=0)",
        )

    owner = owner_for_job(job_id, job)
    board = board_for_owner(owner)
    key = dedupe_key(incident_id)
    from cron.incidents import _redact_error

    error_text = _redact_error(str(incident.get("error") or ""))
    body = card_body(incident_id=incident_id, job_id=job_id, job_name=job_name,
                     failure_type=failure_type, owner=owner, error=error_text,
                     streak=streak, threshold=threshold or 1)
    title = card_title(job_id, job_name, failure_type, incident_id)
    if filer is None:
        configured = _cron_cfg(cfg).get("incident_card_filer")
        file_fn = BoardSeamFiler(str(configured) if configured else None)
    else:
        file_fn = filer
    try:
        card_id = file_fn(title=title, body=body, key=key, assignee=owner, board=board)
    except Exception as exc:
        reason = f"{type(exc).__name__}: {exc}"[:500]
        _record(incident_id, card_id=None, board=board, error=reason)
        logger.warning("incident act filing failed for %s (%s): %s", incident_id, key, exc)
        return ActResult(incident_id=incident_id, acted=False, board=board, owner=owner,
                         error=reason, threshold=threshold, streak=streak,
                         reason="filing failed")
    if not card_id:
        reason = "the board seam returned no card id"
        _record(incident_id, card_id=None, board=board, error=reason)
        return ActResult(incident_id=incident_id, acted=False, board=board, owner=owner,
                         error=reason, threshold=threshold, streak=streak,
                         reason="filing failed")
    _record(incident_id, card_id=card_id, board=board, error=None)

    parked = False
    sig = job_config_signature(job)
    park_fn = parker or _default_parker
    try:
        if job_id:
            parked = bool(park_fn(job_id, incident_id, sig))
    except Exception as exc:
        logger.warning("incident act park failed for %s/%s: %s", incident_id, job_id, exc)
    if parked:
        _record_parked(incident_id)
    return ActResult(incident_id=incident_id, acted=True, card_id=card_id, board=board,
                     owner=owner, parked=parked, threshold=threshold, streak=streak,
                     reason="filed card and parked job" if parked else "filed card")


def parse_park_reason(reason: Optional[str]) -> Optional[tuple[str, str]]:
    """``(incident_id, config_sig)`` from an incident-act pause reason, else None."""
    match = _PARK_RE.match(str(reason or "").strip())
    if not match:
        return None
    return match.group("incident"), match.group("sig")


def resume_parked_jobs(cfg: Optional[dict] = None) -> list[str]:
    """Resume incident-parked jobs whose resume condition is true; returns resumed job ids.

    The condition is ``incident closed/resolved OR job config edited`` - the config edited is
    judged by the job's CONFIG signature against the one recorded in its pause reason.
    """
    try:
        from cron import jobs as cron_jobs
        from cron import incidents

        jobs = cron_jobs.list_jobs(include_disabled=True)
    except Exception as exc:
        logger.debug("incident park resume scan skipped: %s", exc)
        return []
    resumed: list[str] = []
    for job in jobs:
        parsed = parse_park_reason(job.get("paused_reason"))
        if not parsed:
            continue
        incident_id, sig = parsed
        try:
            incident = incidents.get_incident(incident_id)
        except Exception:
            incident = None
        state = (incident or {}).get("state")
        edited = job_config_signature(job) != sig
        if incident is None or state in ("closed", "resolved") or edited:
            try:
                out = cron_jobs.resume_job(job["id"], door="incident_act")
                if out is not None:
                    resumed.append(job["id"])
            except Exception as exc:
                logger.warning("incident park resume failed for %s: %s", job["id"], exc)
    return resumed


def run_incident_sweep(
    cfg: Optional[dict] = None, *, limit: Optional[int] = None,
    filer: Optional[Callable[..., str]] = None,
) -> list[ActResult]:
    """Dispatch the unacted backlog: detected/alerted incidents with no card id older than the
    dispatch window, oldest first, bounded by ``limit`` (``--limit``).  Never raises."""
    cfg = cfg if isinstance(cfg, dict) else load_cfg()
    cron_cfg = _cron_cfg(cfg)
    try:
        minutes = float(cron_cfg.get("incident_dispatch_within_minutes",
                                     DEFAULT_DISPATCH_WITHIN_MINUTES))
    except (TypeError, ValueError):
        minutes = float(DEFAULT_DISPATCH_WITHIN_MINUTES)
    if limit is None:
        try:
            limit = int(cron_cfg.get("incident_sweep_limit", DEFAULT_SWEEP_LIMIT))
        except (TypeError, ValueError):
            limit = DEFAULT_SWEEP_LIMIT
    try:
        from cron import incidents

        rows = incidents.unacted_incidents(older_than_minutes=minutes, limit=limit)
    except Exception as exc:
        logger.debug("incident sweep skipped: %s", exc)
        return []
    if not rows:
        return []
    jobs: dict[str, dict] = {}
    try:
        from cron import jobs as cron_jobs

        jobs = {str(j.get("id")): j for j in cron_jobs.load_jobs()}
    except Exception:
        jobs = {}
    results: list[ActResult] = []
    for row in rows:
        try:
            results.append(act_on_incident(
                row, jobs.get(str(row.get("job_id"))), cfg, filer=filer, force=True))
        except Exception as exc:  # never raise into the tick
            logger.warning("incident sweep failed for %s: %s", row.get("id"), exc)
    return results


def tick_maintenance(cfg: Optional[dict] = None) -> None:
    """The scheduler tick's incident upkeep: resume condition evaluation, then the backlog sweep."""
    try:
        resume_parked_jobs(cfg)
    except Exception as exc:
        logger.debug("incident park resume failed: %s", exc)
    try:
        run_incident_sweep(cfg)
    except Exception as exc:
        logger.debug("incident sweep failed: %s", exc)


# ── Notice (R3): what the system DID, never a CLI remedy ────────────────────────────────────


def notice_text(job: dict, result: Optional[Any], incident_id: Optional[str] = None) -> str:
    """The failure notice's act statement.  Empty when there is nothing to state."""
    if isinstance(result, dict):
        try:
            result = ActResult(**result)
        except TypeError:
            result = None
    if result is None:
        return ""
    iid = (result.incident_id if result is not None else "") or str(incident_id or "")
    streak = result.streak if result is not None and result.streak else current_streak(job)
    job_ref = job.get("name") or job.get("id") or "this job"
    head = f"\n{job_ref} has failed {streak} consecutive runs (incident {iid})"
    if result is None:
        return ""
    if result.acted and result.card_id:
        if result.parked:
            tail = (f"filed card {result.card_id} on {result.board} owned by {result.owner}; "
                    f"job parked until {result.resume_condition}.")
        else:
            tail = (f"filed card {result.card_id} on {result.board} owned by {result.owner}; "
                    f"the job could not be parked automatically.")
        return f"{head}; {tail}"
    if result.error:
        return f"{head}; filing the incident card FAILED: {result.error}."
    if result.card_id:
        return (f"{head}; incident card {result.card_id} already filed on {result.board} "
                f"owned by {result.owner}.")
    if not result.acted:
        if result.threshold == 0:
            return f"{head}; the incident act is disabled for this failure type."
        return (f"{head}; the incident act has not fired: {result.reason}. It fires at "
                f"{result.threshold} consecutive failures.")
    return ""
