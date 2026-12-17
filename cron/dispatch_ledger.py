"""The fire-time dispatch ledger: one append-only row per cron dispatch (card t-6a97d3bfe9).

The store's only record of a dispatch used to be ``job["last_dispatch"]`` -- a LAST-WRITER-WINS
field. The evidence for one scheduled instant was therefore DESTROYED by that row's next dispatch:
"did the 07:00 row fire?" could not be asked a day later, and three different states -- never fired,
fired and declined, fired and refused -- all read as an empty hour.

This module is the record. ``cron/jobs._evaluate_due_job`` calls :func:`record_dispatched` at the
seam that produces the dispatch, so every row is covered (recurring and one-shot, scheduled and
manual), keyed by ``(job_id, scheduled_at)`` and never overwritten. ``last_dispatch`` STAYS as the
projection the CLI reads; it is no longer the record.

Shape and best-effort discipline mirror ``cron/carrier_gate.py``'s per-judged-file ledger: a
``jsonl`` file under ``<HERMES_HOME>/logs``, one row per event, a write failure swallowed to debug
because observability must never break a launcher.
"""

import json
import logging
from datetime import datetime, UTC
from pathlib import Path
from typing import Any, Dict, List, Optional

from hermes_constants import get_hermes_home

logger = logging.getLogger(__name__)

LEDGER_NAME = "cron-dispatch.jsonl"
LEDGER_TAG = "cron-dispatch"


def ledger_path() -> Path:
    """``<HERMES_HOME>/logs/cron-dispatch.jsonl`` (``~/.hermes/logs`` for the default profile)."""
    return get_hermes_home() / "logs" / LEDGER_NAME


def _lane(job: Dict[str, Any]) -> str:
    """The lane the row's store belongs to, read from the store's path (never the caller)."""
    try:
        from cron.jobs import cron_store_lane

        return cron_store_lane()
    except Exception:  # pragma: no cover - health: allow BLE001 -- attribution never blocks a launch
        return ""


def record_dispatched(job: Dict[str, Any], scheduled_at: Any, scheduled_dt: datetime,
                      now: datetime, grace: float, *,
                      manual: bool = False) -> Optional[Dict[str, Any]]:
    """Append ONE fire-time row for a dispatch the due scan has just decided.

    Lateness and its kind are read from the caller's own helpers (imported lazily: ``cron.jobs``
    imports this module), so the ledger cannot drift from the ``last_dispatch`` projection.
    Best effort: a ledger failure never breaks a dispatch. Returns the row, or ``None`` on failure.
    """
    from cron.jobs import _classify_dispatch_lateness, _elapsed_seconds

    lateness = max(0.0, _elapsed_seconds(now, scheduled_dt))
    lateness_kind = _classify_dispatch_lateness(lateness, grace)
    entry: Dict[str, Any] = {
        "ledger": LEDGER_TAG,
        "job_id": job.get("id"),
        "name": job.get("name"),
        "lane": _lane(job),
        "scheduled_at": scheduled_at,
        "dispatched_at": now.isoformat(),
        "lateness_seconds": round(float(lateness), 1),
        "kind": lateness_kind,
        "source": "manual" if manual else "schedule",
        "manual": bool(manual),
        "schedule_kind": (job.get("schedule") or {}).get("kind"),
        "script": job.get("script") or None,
    }
    # The pre-dispatch shim (card t-a55390067b) supplies its verdict here when it judges the row.
    gate = job.get("_dispatch_gate")
    if gate:
        entry["gate"] = gate
    try:
        path = ledger_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        with open(path, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(entry, sort_keys=True) + "\n")
        return entry
    except Exception as exc:  # pragma: no cover - health: allow BLE001 -- observability never breaks a launch
        logger.debug("cron: could not append dispatch ledger row: %s", exc)
        return None


def _same_instant(left: Any, right: Any) -> bool:
    """Two stored instants name the same moment (zone-offset independent), else exact text."""
    if left is None or right is None:
        return False
    if str(left) == str(right):
        return True
    try:
        return (datetime.fromisoformat(str(left)).astimezone(UTC)
                == datetime.fromisoformat(str(right)).astimezone(UTC))
    except (TypeError, ValueError):
        return False


def read(job_id: Optional[str] = None, scheduled_at: Any = None,
         limit: Optional[int] = None) -> List[Dict[str, Any]]:
    """Read the fire-time ledger, optionally filtered. A corrupt line is skipped, never fatal.

    ``limit`` keeps the LAST n matching rows: a reader asking "has this row fired lately" wants the
    newest evidence, and the ledger only grows.
    """
    try:
        path = ledger_path()
    except Exception:  # health: allow BLE001 -- an unreadable home reads as "no evidence", never a raise
        return []
    rows: List[Dict[str, Any]] = []
    try:
        with open(path, "r", encoding="utf-8") as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                try:
                    row = json.loads(line)
                except ValueError:
                    continue
                if not isinstance(row, dict) or row.get("ledger") != LEDGER_TAG:
                    continue
                if job_id is not None and row.get("job_id") != job_id:
                    continue
                if scheduled_at is not None and not _same_instant(row.get("scheduled_at"), scheduled_at):
                    continue
                rows.append(row)
    except FileNotFoundError:
        return []
    except OSError as exc:
        logger.debug("cron: could not read dispatch ledger: %s", exc)
        return rows
    if limit is not None and limit >= 0:
        rows = rows[-limit:] if limit else []
    return rows


def fired_at(job_id: str, scheduled_instant: Any) -> Optional[Dict[str, Any]]:
    """THE read for "did this row fire at its slot": its ledger row, or ``None``.

    Never consult ``last_dispatch`` for this question -- it only ever holds the LATEST dispatch, so
    an older slot reads as never fired.
    """
    for row in read(job_id=job_id, scheduled_at=scheduled_instant):
        return row
    return None
