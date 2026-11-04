"""Text / ``--json`` output helpers shared by the ``hermes kanban`` CLI modules."""

from __future__ import annotations

import argparse
import json
import sys
import time
from typing import Any, Callable, Iterable, Optional

from hermes_cli import kanban_db as kb
from hermes_cli import kanban_workflow

_STATUS_ICONS = {c.key: c.icon for c in kanban_workflow.DEFAULT_WORKFLOW} | {kanban_workflow.ARCHIVED: "—"}

_TASK_DICT_FIELDS = (
    "id", "title", "body", "assignee", "status", "priority", "tenant",
    "workspace_kind", "workspace_path", "branch_name", "project_id",
    "created_by", "created_at", "started_at", "completed_at", "result",
    "skills", "max_runtime_seconds", "max_retries", "model_override", "provider_override",
    "session_id", "workflow_template_id", "current_step_key", "completion_contract", "last_failure_error",
    # The BLOCK STATE columns, so a `list --json` reader can tell a human-ask park from a
    # dependency wait without a second query into the store (card t_67ed1645). The reason
    # TEXT is not a column - it rides the block event, so `show --json` adds a `block`
    # object for that (see kb.block_state).
    "block_kind", "block_recurrences",
)
_SHOW_RUN_FIELDS = (
    "id", "profile", "step_key", "status", "outcome", "summary", "error",
    "metadata", "worker_pid", "started_at", "ended_at",
)
_RUNS_RUN_FIELDS = (
    "id", "profile", "status", "outcome", "started_at", "ended_at",
    "summary", "error", "metadata", "worker_pid", "step_key",
)
_ATTACHMENT_FIELDS = ("id", "filename", "content_type", "size", "uploaded_by", "stored_path", "created_at")


def _fmt_ts(ts: Optional[int]) -> str:
    return time.strftime("%Y-%m-%d %H:%M", time.localtime(ts)) if ts else ""


def _fmt_age(seconds: Optional[int]) -> str:
    """Compact "how long ago" for a hold: ``<1m`` / ``42m`` / ``7h`` / ``8d``."""
    if seconds is None:
        return ""
    secs = max(0, int(seconds))
    if secs < 60:
        return "<1m"
    if secs < 3600:
        return f"{secs // 60}m"
    if secs < 86400:
        return f"{secs // 3600}h"
    return f"{secs // 86400}d"


#: One line per block kind: what the READER must do about it. The distinction is the
#: point - a "waiting on a human" and a "waiting on the scheduler" park read identically
#: as bare ``blocked`` and get escalated the same way (card t_67ed1645).
_BLOCK_KIND_LABELS = {
    "needs_input": "a human must answer",
    "dependency": "waits on a parent card, then resumes on its own",
    "capability": "a hard wall - no access, no credential, or an act no agent can do",
    "transient": "a flaky failure that may clear on its own",
}


def _block_headline(block: dict) -> str:
    """``<kind> — <what the reader must do>`` for the ``show`` block line."""
    kind = block.get("kind")
    if not kind:
        return "untyped - the failure breaker parked this card with no kind recorded"
    label = _BLOCK_KIND_LABELS.get(kind)
    return f"{kind} - {label}" if label else str(kind)


def _print_json(obj: Any, *, ascii: bool = False) -> None:
    print(json.dumps(obj, indent=2, ensure_ascii=ascii))


def _json_out(args: argparse.Namespace, obj: Any, *, ascii: bool = False) -> bool:
    """Print ``obj`` as JSON and return True when ``--json`` was passed."""
    if not getattr(args, "json", False):
        return False
    _print_json(obj, ascii=ascii)
    return True


def _fmt_counts(counts: dict, empty: str = "") -> str:
    return ", ".join(f"{k}={v}" for k, v in sorted(counts.items())) or empty


def _err(msg: str, rc: int = 1) -> int:
    print(msg, file=sys.stderr)
    return rc


#: Second line of the board-pin refusal (card t_398313ec). The first line is the sentence the
#: model-facing tools already use for this condition, so an operator learns ONE refusal; this
#: line carries the remedy the CLI can offer, because a shell CAN clear the pin for one command
#: (there is no escaping path inside a dispatched worker — the fence is the claim).
#: Shared here so the `--board` seam (``kanban.py``) and ``kanban boards show``
#: (``kanban_boards.py``) cannot drift into two different remedies.
BOARD_PIN_REMEDY: str = (
    "kanban: a board pin is a fence, not a default: run the command from a top-level session, "
    "or clear the pin for this command — "
    "`env -u HERMES_KANBAN_DB -u HERMES_KANBAN_BOARD hermes kanban …`"
)


def _bulk_apply(ids: Iterable[str], op: Callable[[str], Any],
                ok_msg: Callable[[str], str], fail_msg: Callable[[str], str]) -> int:
    """Run ``op(tid) -> bool`` per id, print ok/fail lines, exit 1 if any failed."""
    failed = False
    for tid in ids:
        if op(tid):
            print(ok_msg(tid))
        else:
            failed = True
            print(fail_msg(tid), file=sys.stderr)
    return 1 if failed else 0


def _fmt_task_line(t: kb.Task) -> str:
    icon = _STATUS_ICONS.get(t.status, "?")
    assignee = t.assignee or "(unassigned)"
    tenant = f" [{t.tenant}]" if t.tenant else ""
    return f"{icon} {t.id}  {t.status:8s}  {assignee:20s}{tenant}  {t.title}"


def _obj_dict(obj: Any, fields: tuple[str, ...]) -> dict[str, Any]:
    return {k: getattr(obj, k) for k in fields}


def _task_to_dict(t: kb.Task) -> dict[str, Any]:
    d = _obj_dict(t, _TASK_DICT_FIELDS)
    d["skills"] = list(t.skills) if t.skills else []
    return d


#: The loss classes (``task_runs.metadata.loss_class``) that mean the HARNESS lost the process
#: and the card's work was never judged. Both the human renderers below print them on their own
#: line so a run cannot be read as "the work failed" -- or as "review requested changes" -- when
#: nobody ever judged it. ONE vocabulary, shared with ``kanban_db_dispatch.LOSS_CLASSES``.
HARNESS_LOSS_CLASSES = frozenset({
    "receipt_timeout", "storage_unclassified", "storage_locked",
    "owner_admission_unavailable", "worker_vanished", "killed", "spawn_failed",
})


def loss_class_of(run: Any) -> Optional[str]:
    """The run's own harness-loss class, when it reported one; ``None`` otherwise."""
    meta = getattr(run, "metadata", None)
    if isinstance(meta, str):
        try:
            meta = json.loads(meta)
        except (TypeError, ValueError):
            return None
    if not isinstance(meta, dict):
        return None
    value = meta.get("loss_class")
    return value if isinstance(value, str) and value in HARNESS_LOSS_CLASSES else None


def fmt_loss_line(run: Any, prefix: str = "     ") -> Optional[str]:
    """One line distinguishing a harness loss (work not judged) from a work failure."""
    loss_class = loss_class_of(run)
    if loss_class is None:
        return None
    return f"{prefix}⛔ harness loss ({loss_class}) — the WORK WAS NOT JUDGED"
