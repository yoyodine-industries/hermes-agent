"""Canonical runtime transactions; callers authorize and resolve session identity.

No execution, transport, or authority objects live here. Every mutation uses the
SessionDB transaction owner, including its inode guard and SQLite retry policy.
"""
import heapq
import json
import logging
import os
import time
import uuid
from pathlib import Path
from typing import NamedTuple, Optional

from agent.conversation_compression_archive import ABSORBED_ROW_IDS
from agent.message_metadata import (
    CANONICAL_ROW, DATA_USE, DB_ROW_SNAPSHOT, MESSAGE_UID, PERSISTENCE_ONLY_MESSAGE_FIELDS, TOOL_CALL_UID, TOOL_CALL_UIDS,
)
from hermes_state_keys import admission_fingerprint

logger = logging.getLogger(__name__)


class SessionGoneEvent(NamedTuple):
    """The ``on_session_delete`` event a committed runtime mutation owes its plugins."""
    session_ids: tuple
    reason: str


class RuntimeStoreError(ValueError):
    """A refusal by the state authority. ``reason`` is the bounded wire code (callers compare it as a
    string); ``field`` and ``detail`` name the check that fired and why, so a client and the gateway
    log can tell the reasons' many checks apart instead of reporting the bare code."""

    def __init__(self, reason: str, *, field: str | None = None, detail: str | None = None,
                 retry_after: float | None = None):
        self.reason = reason
        self.field = _one_line(field, 80)
        self.detail = _one_line(detail, 160)
        # A refusal that reserved NOTHING (no idempotency row, no place in the FIFO) is retryable:
        # ``retry_after`` is the honest answer, and callers must not label it "do not resend".
        self.retry_after = retry_after
        super().__init__(reason)

    @property
    def retryable(self) -> bool:
        return self.retry_after is not None


#: The one ``admission_conflict`` that proves the request was already admitted: this principal's
#: request id on this target holds an admission with another payload. Every other conflict (route,
#: binding, lineage) carries no such proof, so a client tells them apart by this field.
ADMITTED_REQUEST_CONFLICT = {'field': 'request_id', 'detail': 'this request id was already admitted with another payload'}


def _one_line(value, limit):
    """A refusal's ``field``/``detail`` as the log line and the client frame carry it: either may hold
    client text, so whitespace collapses to single spaces, other non-printables drop (no forged log
    lines), and the length is bounded below the client's frame limit."""
    if value is None:
        return None
    text = ''.join(ch for ch in ' '.join(str(value).split()) if ch.isprintable())
    return text[:limit] or None


def _named_ids(ids, limit=160):
    """A refusal's ``field``/``detail`` naming the rows that block a session.

    The blocking admission is an id an operator has to type into
    ``hermes gateway admission retire --id`` — the bare reason code left them guessing which
    row, and a stale one can be days old. Bounded to the ``detail`` budget: whole ids, then a
    count of the rest, never a truncated id.
    """
    ids = [text for text in ids if isinstance(text, str) and text]
    if not ids:
        return None
    shown, used = [], 0
    for admission_id in ids:
        cost = len(admission_id) + (1 if shown else 0)
        reserve = len(f' (+{len(ids) - len(shown)} more)')
        if shown and used + cost + reserve > limit:
            break
        shown.append(admission_id)
        used += cost
    text = ','.join(shown)
    if len(shown) < len(ids):
        text += f' (+{len(ids) - len(shown)} more)'
    return text


def _text(value):
    if not isinstance(value, str) or not value or len(value) > 1024:
        raise RuntimeStoreError('invalid_params')
    return value


def _json(value):
    if not isinstance(value, dict):
        raise RuntimeStoreError('invalid_params')
    try:
        return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(',', ':'), allow_nan=False)
    except (TypeError, ValueError, UnicodeError) as exc:
        raise RuntimeStoreError('invalid_params') from exc


def _epoch(conn, epoch):
    row = conn.execute('SELECT epoch FROM runtime_epoch WHERE singleton=1').fetchone()
    if type(epoch) is not int or row is None or row[0] != epoch:
        raise RuntimeStoreError('stale_epoch')


def _session(conn, session_id):
    row = conn.execute('SELECT * FROM sessions WHERE id=?', (session_id,)).fetchone()
    if row is None:
        raise RuntimeStoreError('not_found')
    return row


def _admission(conn, admission_id):
    row = conn.execute('SELECT * FROM session_admissions WHERE admission_id=?', (admission_id,)).fetchone()
    if row is None:
        from hermes_state_terminal import terminal_admission
        row = terminal_admission(conn, admission_id)
    if row is None:
        raise RuntimeStoreError('not_found')
    return row


def _retire_admission_workers(conn, row, owner_epoch):
    """Retire the worker rows this admission's generation owns on BOTH the logical
    FIFO owner and its current physical transcript (reset/compression move the private
    worker assignment to the child while target_session_id stays the logical ID)."""
    lineage = json.loads(row['lineage_json'])
    targets = list({row['target_session_id'], lineage[-1] if lineage else row['target_session_id']})
    scope = f"session_id IN ({','.join('?' * len(targets))}) AND generation=? AND owner_epoch=?"
    # Settlement closes an execution that never wrote execution.finish: its read copies go too.
    from hermes_state_runtime_workers import compact_terminal_receipts
    for (execution_id,) in conn.execute(f"SELECT execution_id FROM worker_executions WHERE {scope} "
                                        "AND status!='terminal'", (*targets, row['generation'], owner_epoch)).fetchall():
        compact_terminal_receipts(conn, execution_id)
    conn.execute(f"UPDATE worker_executions SET status='terminal' WHERE {scope}",
                 (*targets, row['generation'], owner_epoch))


def _row(row):
    if row is None:
        return None
    result = dict(row)
    result['payload'] = json.loads(result.pop('payload_json'))
    result.pop('payload_digest')
    result.pop('lineage_json')
    result.pop('retired_at', None)  # tombstone retention stamp, not admission state
    return result


def _release_stale_in_flight(conn, epoch) -> int:
    """Abandon every in-flight row an EARLIER epoch owned, in the caller's transaction.

    One rule, two callers, deliberately: the epoch bump and the boot sweep must not be able to
    disagree about what a stale epoch means. A row whose owner epoch is gone can never be settled
    by anyone, so leaving it ``started``/``unknown`` would make the target refuse every future
    claim for ever (``unknown_execution``) with the message behind it stranded. A stale-epoch turn
    that produced no completion is terminal-abandoned.

    Returns the number of admissions released.
    """
    from hermes_state_runtime_workers import retire_stale_children
    retire_stale_children(conn, epoch)
    conn.execute("UPDATE worker_executions SET status='terminal' WHERE status='unknown' AND owner_epoch!=?", (epoch,))
    # A steer handed to a lost claim may or may not have reached its agent: never replayed.
    conn.execute("UPDATE session_admissions SET outcome='interrupted' WHERE status='terminal' AND outcome=? "
                 "AND owner_epoch!=?", (STEERING, epoch))
    stale = conn.execute("SELECT admission_id,target_session_id FROM session_admissions "
                         "WHERE status IN ('started','unknown') AND owner_epoch!=?", (epoch,)).fetchall()
    for row in stale:
        conn.execute("UPDATE session_admissions SET status='terminal',outcome='interrupted' "
                     "WHERE admission_id=? AND owner_epoch!=? AND status IN ('started','unknown')",
                     (row['admission_id'], epoch))
    for session_id in {row['target_session_id'] for row in stale}:
        conn.execute('UPDATE sessions SET runtime_revision=runtime_revision+1 WHERE id=?', (session_id,))
    return len(stale)


def _profile_home_of(db) -> Optional[Path]:
    """The profile home that owns *db*'s store (the state.db's directory), or None.

    None for a store with no directory of its own (an in-memory or URI database): there is no
    profile home, so there is no profile lock to be fenced out of."""
    raw = str(getattr(db, "db_path", "") or "")
    if not raw or raw == ':memory:' or raw.startswith('file:'):
        return None
    return Path(raw).parent


def _assert_profile_unowned(db) -> None:
    """Refuse an epoch bump while another process holds the profile's ``gateway.lock``.

    The bump is a takeover, and the epoch is the fence every write is checked against: the
    owner captures it ONCE at boot, so a bump by a process that does not own the profile
    leaves the live owner permanently behind the fence (#142330).

    A reservation this process holds right now is ours: the gateway, a served secondary or a
    maintenance reservation here (a flock probe from this process would contend with its own
    lock). The lock record never grants it: it outlives a release, and a recorded pid cannot be
    checked across PID namespaces (#123081). Otherwise the flock decides, which also answers
    before a holder publishes its record. No lock file means no owner: the bump is the takeover."""
    from gateway.runtime_ownership import canonical_home, held_by_this_process, runtime_lock_held_elsewhere
    from gateway.status import _live_pid_from_record, _read_gateway_lock_record

    home = _profile_home_of(db)
    if home is None:
        return
    home = canonical_home(home)
    lock_path = home / 'gateway.lock'
    if held_by_this_process(home) or not lock_path.exists() or not runtime_lock_held_elsewhere(home):
        return
    record = _read_gateway_lock_record(lock_path)
    holder = _live_pid_from_record(record) if record else None
    raise RuntimeStoreError(
        'ownership_conflict',
        field='runtime_epoch',
        detail=f'profile {home} is owned by {f"pid {holder}" if holder else "another process"}',
    )


def _live_turn_lease(db, conn, session_id):
    """The live turn lease on this session's conversation, as a refusal ``detail``; None when none.

    ``session_turn_leases`` is the only proof a turn is still being driven across processes: the
    holder names the pid, and ``expires_at`` moves as the turn renews. A ``started`` admission with
    a live lease behind it is a turn in flight and must not be retired; one without is a fossil.
    """
    key_fn = getattr(db, '_session_turn_lease_key_on_conn', None)
    if key_fn is None:
        return None
    key = key_fn(conn, session_id)
    row = conn.execute('SELECT holder, expires_at FROM session_turn_leases WHERE conversation_id=?',
                       (key,)).fetchone()
    if row is None:
        return None
    remaining = float(row['expires_at']) - time.time()
    if remaining <= 0:
        return None
    holder = row['holder'] or ''
    pid = None
    for part in holder.split(':'):
        if part.startswith('pid='):
            pid = part[4:]
            break
    who = f'pid {pid}' if pid else (holder[:60] or 'an unnamed process')
    return f'live turn lease held by {who}, {int(remaining)}s left'


def retire_stale_admissions(db, *, epoch: int, reason: str = 'boot', _terminal_write=None):
    """Boot recovery: retire NON-TERMINAL admissions stamped by a DEAD runtime generation.

    The epoch advances once per owner start, so a row whose ``owner_epoch`` is another epoch is
    owned by a process that no longer exists: its turn can never settle. Such a row — ``started``
    or ``unknown`` — makes ``claim_session_input`` refuse its session forever, and neither
    ``settle_session_input`` nor ``cancel_session_input`` can reach it (the one requires the old
    generation and epoch, the other refuses ``started`` outright). Retiring it ``interrupted`` —
    the shape a settled interrupted turn has — restores the FIFO; the input is never replayed.

    ``_terminal_write(conn, row)`` is the owner's same-transaction transcript boundary, exactly as
    ``resolve_unknown_session_input`` takes it. The whole sweep is ONE transaction, so a failure
    never leaves a session half-repaired, and every retirement is logged with its session,
    admission id, owner epoch and generation: the recovery is evidence, not a silent deletion.
    Terminal rows are never touched — history is not rewritten.
    """
    def write(conn):
        _epoch(conn, epoch)
        rows = conn.execute(
            "SELECT * FROM session_admissions WHERE status IN ('started','unknown') "
            "AND (owner_epoch IS NULL OR owner_epoch != ?) ORDER BY seq", (epoch,)).fetchall()
        retired = []
        for row in rows:
            if _terminal_write is not None:
                _terminal_write(conn, row)
            changed = conn.execute(
                "UPDATE session_admissions SET status='terminal',outcome='interrupted' "
                "WHERE admission_id=? AND status IN ('started','unknown')",
                (row['admission_id'],)).rowcount
            if not changed:  # settled by the live owner between the read and the write: leave it
                continue
            _retire_admission_workers(conn, row, row['owner_epoch'])
            conn.execute('UPDATE sessions SET runtime_revision=runtime_revision+1 WHERE id=?',
                         (row['target_session_id'],))
            retired.append({'admission_id': row['admission_id'], 'session_id': row['target_session_id'],
                            'owner_epoch': row['owner_epoch'], 'generation': row['generation'],
                            'status': row['status']})
        return retired
    retired = db._execute_write(write)
    for entry in retired:  # after the commit: a rolled-back sweep logs nothing
        logger.info('Retired stale admission %s session=%s owner_epoch=%s generation=%s reason=%s '
                    'outcome=interrupted (owner generation gone; input not replayed)',
                    entry['admission_id'], entry['session_id'], entry['owner_epoch'],
                    entry['generation'], reason)
    return retired


def begin_runtime_epoch(db, *, instance_id: str) -> int:
    """Caller MUST hold the profile ownership lock, not merely an endpoint ticket.

    The bump is the takeover of the store, and the owner captures the epoch once at boot:
    a bump from a process that does not own the profile leaves the live owner permanently
    behind the fence, and every write on that store then fails with ``stale_epoch`` until
    the owner restarts (#142330). The ownership is therefore verified here, not assumed.

    THE BUMP IS THE EVENT. Rows the previous epoch left in flight are released in the SAME
    transaction as the increment, so no code path can bump the epoch and return with a claim
    still latched behind it waiting for a sweep that may never run (the dashboard's offline epoch
    is one such path). The later boot sweep then finds nothing to do, which is the point: it
    reconciles, it is not the release edge.
    """
    _text(instance_id)
    _assert_profile_unowned(db)
    def write(conn):
        conn.execute('''INSERT INTO runtime_epoch(singleton,epoch,instance_id) VALUES(1,1,?)
            ON CONFLICT(singleton) DO UPDATE SET epoch=runtime_epoch.epoch+1, instance_id=excluded.instance_id''', (instance_id,))
        epoch = conn.execute('SELECT epoch FROM runtime_epoch WHERE singleton=1').fetchone()[0]
        _release_stale_in_flight(conn, epoch)
        return epoch
    return db._execute_write(write)


# Main's busy-queue cap (GatewayRunner._BUSY_QUEUE_MAX_PENDING): queued inputs one session holds.
# The cap is PER DELIVERY CLASS, never shared: one FIFO carries two kinds of input with wildly
# different value, and a backlog of hints must never refuse a fact (t_0b41230f).
ADMISSION_QUEUE_MAX = 32
#: How long a ``queue_full`` refusal asks the sender to wait. The cap is a FIFO length, not a
#: reservation: nothing was written, so the refusal is retryable and carries this.
ADMISSION_RETRY_AFTER_SECONDS = 30.0

#: The automation class: a notice the seat may read later (a liveness tick, a completion batch, a
#: kanban/loop wake). It is the class a full FIFO may hold back.
AUTOMATION = 'automation'
#: The interactive class: a fact another seat is waiting on -- an operator prompt, an API turn, a
#: peer DM (a relayed bot message carries ``turn_author``). It is never held behind the other class.
INTERACTIVE = 'interactive'

# ``queue_full`` refusals name the class whose budget fired. The reason is unchanged (callers and
# the retryable envelope key on it); the field only says WHICH budget refused.
_QUEUE_FULL_CLASS = {'automation': 'automation_fifo', 'interactive': 'interactive_fifo'}

# A queued row is automation iff it carries a gateway automation descriptor with no
# ``turn_author``. The gateway writes that descriptor in TWO shapes, one per route: a LOCAL route
# gets ``local_automation_v1`` (``snapshot_local_automation``), a native route gets
# ``native_text_v1.automation`` (``snapshot_automation``'s non-local branch). Every notice the
# gateway produces itself carries one of them (a watch tick, a completion batch, a route wake),
# while a relayed peer DM carries ``turn_author`` inside its own shape and a person's prompt or an
# API turn carries no descriptor at all. ``payload_json`` is always written by ``_json``, so the
# extract never throws.
AUTOMATION_DESCRIPTOR_PATHS = ('local_automation_v1', 'native_text_v1.automation')


def _automation_row_sql(path: str) -> str:
    """One shape's test over ``payload_json`` -- the SQL twin of the Python walk below.

    ``COALESCE(json_type(...),'')='object'`` is the SQL spelling of the helper's
    ``isinstance(block, dict)``: a descriptor a transport wrote as a string or a list is NOT
    automation in either twin (an unknown payload is a fact), so the two can never disagree about a
    shape neither recognises. The COALESCE is load-bearing, not decoration: an absent path makes
    ``json_type`` NULL, and ``NULL = 'object'`` would poison the whole OR with NULL -- which the
    class budgets read as ``NOT NULL`` (nothing counted), so the interactive FIFO would never fill."""
    pointer = "'$." + path + "'"
    return ("(COALESCE(json_type(payload_json," + pointer + "),'') = 'object'"
            " AND json_extract(payload_json,'$." + path + ".turn_author') IS NULL)")


# Any shape carrying a descriptor with no ``turn_author`` is automation: the OR is exactly what
# :func:`admission_class` does over the same list, so the two never disagree.
_AUTOMATION_ROW_SQL = '(' + ' OR '.join(_automation_row_sql(path)
                                        for path in AUTOMATION_DESCRIPTOR_PATHS) + ')'
# Interactive rows sort before automation rows in the claim; seq keeps FIFO order inside a class.
_CLAIM_ORDER_SQL = _AUTOMATION_ROW_SQL + ', seq'


def _automation_descriptors(payload):
    """Every automation descriptor ``payload`` carries, in either shape the gateway writes."""
    for path in AUTOMATION_DESCRIPTOR_PATHS:
        block = payload
        for key in path.split('.'):
            block = block.get(key) if isinstance(block, dict) else None
        if isinstance(block, dict):
            yield block


def admission_class(payload) -> str:
    """``(AUTOMATION | INTERACTIVE)`` for an admission payload -- the same test as
    :data:`_AUTOMATION_ROW_SQL` in Python, so a caller that ranks queued rows agrees with the
    claim's own ORDER BY. An unknown payload is INTERACTIVE: holding back a hint is recoverable,
    dropping a fact is not."""
    if any(descriptor.get('turn_author') is None for descriptor in _automation_descriptors(payload)):
        return AUTOMATION
    return INTERACTIVE


def admission_claim_rank(row) -> tuple:
    """``(class_rank, seq)`` -- the order :func:`claim_session_input` drains a FIFO in."""
    return (1 if admission_class(row.get('payload')) == AUTOMATION else 0, row.get('seq') or 0)


def admit_session_input(db, *, epoch: int, principal_id: str, session_id: str,
                        request_id: str, payload: dict, intent: str = 'queue',
                        _authorize_write=None, _replay_guard=None) -> dict:
    """Admit input; the trusted private guard raises to refuse a NEW write.

    The guard receives the owning transaction connection, must not commit it or
    perform external effects, and may run again on SQLite retry. Exact existing
    and terminal replays bypass it: they cannot create or change accepted work.
    ``_replay_guard(conn)`` runs on the exact live replay instead, inside the same
    transaction (a replacement's binding to the admission it retired).
    """
    for value in (principal_id, session_id, request_id):
        _text(value)
    if intent not in ('queue', 'steer', 'redirect'):
        raise RuntimeStoreError('invalid_params')
    encoded = _json(payload)
    from hermes_state_terminal import retry_terminal_admission
    retired = retry_terminal_admission(db, epoch=epoch, principal_id=principal_id, session_id=session_id,
        request_id=request_id, payload=payload, intent=intent)
    if retired is not None:
        return retired
    digest = admission_fingerprint(canonical_target=session_id, payload={'input': json.loads(encoded), 'intent': intent})
    def write(conn):
        _epoch(conn, epoch)
        _session(conn, session_id)
        old = conn.execute('''SELECT * FROM session_admissions
            WHERE principal_id=? AND target_session_id=? AND request_id=?''', (principal_id, session_id, request_id)).fetchone()
        if old is not None:
            if old['payload_digest'] != digest:
                raise RuntimeStoreError('admission_conflict',
                                        field=ADMITTED_REQUEST_CONFLICT['field'],
                                        detail=ADMITTED_REQUEST_CONFLICT['detail'])
            if _replay_guard is not None:
                _replay_guard(conn)
            return _row(old)
        queued = conn.execute('''SELECT COUNT(*) FROM session_admissions WHERE target_session_id=?
            AND status='queued' ''', (session_id,)).fetchone()[0]
        # Main's cap holds in both states: a FIFO paused behind an unknown turn runs every accepted
        # input after Discard, so it must not grow without bound while nobody resolves it.
        if queued >= ADMISSION_QUEUE_MAX:
            # Refused BEFORE the INSERT: no idempotency row was reserved and nothing joined the
            # FIFO, so this is retryable and says so (``do not resend`` would be a lie).
            raise RuntimeStoreError('queue_full', field='queue',
                                    detail=f'{queued}/{ADMISSION_QUEUE_MAX} queued; nothing was '
                                           f'reserved - retry after {ADMISSION_RETRY_AFTER_SECONDS:.0f}s',
                                    retry_after=ADMISSION_RETRY_AFTER_SECONDS)
        if _authorize_write is not None:
            # Ahead of the cap: a replacement retires the queued row it supersedes in this same
            # transaction, so at a full FIFO it frees the slot it takes. Checked first, a
            # replacement would be refused queue_full forever while it is the row that keeps the
            # depth bounded (a liveness tick superseding its own queued predecessor).
            _authorize_write(conn)
        klass = admission_class(payload)
        queued = conn.execute('''SELECT COUNT(*) FROM session_admissions WHERE target_session_id=?
            AND status='queued' AND ''' + (_AUTOMATION_ROW_SQL if klass == AUTOMATION
                                           else 'NOT ' + _AUTOMATION_ROW_SQL), (session_id,)).fetchone()[0]
        # Each class holds its own budget: a FIFO paused behind an unknown turn runs every accepted
        # input after Discard, so neither class may grow without bound while nobody resolves it --
        # but a backlog of automation hints never refuses a peer DM or an operator prompt.
        if queued >= ADMISSION_QUEUE_MAX:
            raise RuntimeStoreError('queue_full', field=_QUEUE_FULL_CLASS[klass])
        admission_id = uuid.uuid4().hex
        conn.execute('''INSERT INTO session_admissions(admission_id,request_id,principal_id,
            target_session_id,lineage_json,payload_json,payload_digest,intent,status,owner_epoch)
            VALUES(?,?,?,?,?,?,?,?,'queued',?)''',
            (admission_id, request_id, principal_id, session_id, json.dumps([session_id]), encoded, digest, intent, epoch))
        return _row(_admission(conn, admission_id))
    return db._execute_write(write)


def get_session_admission(db, *, admission_id: str) -> dict | None:
    with db._read_ctx() as conn:
        from hermes_state_terminal import terminal_admission
        row = conn.execute('SELECT * FROM session_admissions WHERE admission_id=?', (admission_id,)).fetchone()
        return _row(row if row is not None else terminal_admission(conn, admission_id))


def find_session_admission(db, *, principal_id: str, session_id: str, request_id: str) -> dict | None:
    """The admission at its exact durable identity: the UNIQUE (principal, target, request) key."""
    with db._read_ctx() as conn:
        return _row(conn.execute('SELECT * FROM session_admissions WHERE principal_id=? AND target_session_id=? '
                                 'AND request_id=?', (principal_id, session_id, request_id)).fetchone())


def list_session_admissions(db, *, session_id: str, pending_only: bool = True) -> list[dict]:
    with db._read_ctx() as conn:
        # Pending is an explicit index-range IN, not ``!='terminal'``: a negated status cannot
        # bound the (target, status, seq) index, so every probe scanned the session's history.
        sql = ("SELECT * FROM session_admissions WHERE target_session_id=? "
               + ("AND status IN ('queued','started','unknown') " if pending_only else "") + "ORDER BY seq")
        return [_row(row) for row in conn.execute(sql, (session_id,))]


_ADMISSION_STATUSES = ('queued', 'started', 'unknown', 'terminal')  # the table's status CHECK


def latest_session_admission(db, *, session_id: str, accept) -> dict | None:
    """The newest admission whose payload ``accept`` takes, stopping at the first match: a restored
    lane needs only its latest envelope, not the session's whole history. One newest-first stream
    per status, merged by ``seq``, so each walks the (target, status, seq) index with no sort."""
    sql = "SELECT * FROM session_admissions WHERE target_session_id=? AND status=? ORDER BY seq DESC"
    with db._read_ctx() as conn:
        cursors = [conn.execute(sql, (session_id, status)) for status in _ADMISSION_STATUSES]
        try:
            rows = heapq.merge(*cursors, key=lambda row: row['seq'], reverse=True)
            return next((row for row in map(_row, rows) if accept(row['payload'])), None)
        finally:
            for cursor in cursors:  # before the connection goes back to the pool
                cursor.close()


_ANY_HEAD = object()


def claim_session_input(db, *, epoch: int, session_id: str, _guard=None, head=_ANY_HEAD) -> dict | bool | None:
    """Claim the FIFO head. ``_guard(conn)`` (owner admission gate) raises to refuse inside the
    write transaction, so a drain that began while this waited on the writer still wins.
    ``head`` is the admission id the caller's preclaim checks validated (None: it saw nothing
    queued); if the head is another row by the time this write runs, nothing is claimed and False
    tells the caller to re-read and validate the row that is now first."""
    def write(conn):
        _epoch(conn, epoch)
        if _guard is not None:
            _guard(conn)
        session = _session(conn, session_id)
        blocked = conn.execute("SELECT seq, admission_id, status FROM session_admissions WHERE target_session_id=? AND status IN ('started','unknown') ORDER BY seq", (session_id,)).fetchall()
        unknown = [row for row in blocked if row[2] == 'unknown']
        if unknown:
            # Name the rows and what clears them: the session is paused by an admission id an
            # operator clears with ``hermes gateway admission retire --id``, and a sender must be
            # able to tell "waiting" from "permanently dead" without reading this file.
            unknown_ids = [row[1] for row in unknown]
            detail = (f"seq={unknown[0][0]} {_named_ids(unknown_ids, limit=110)} "
                      "cleared_by=settle_session_input|epoch_sweep")
            raise RuntimeStoreError('unknown_execution', field='admission_id', detail=detail)
        from hermes_state_runtime_workers import runtime_lineage, worker_states
        workers = worker_states(conn, session_id)
        if 'unknown' in workers:
            worker_ids = [row[0] for row in conn.execute(
                "SELECT DISTINCT execution_id FROM worker_executions WHERE session_id IN "
                "(SELECT value FROM json_each(?)) AND status='unknown' ORDER BY execution_id",
                (json.dumps(sorted(runtime_lineage(conn, session_id))),)).fetchall()]
            detail = (f"{_named_ids(worker_ids, limit=110)} "
                      "cleared_by=settle_session_input|epoch_sweep")
            raise RuntimeStoreError('unknown_execution', field='execution_id', detail=detail)
        if blocked or workers:
            return None
        row = conn.execute("SELECT * FROM session_admissions WHERE target_session_id=? AND status='queued' "
                           "ORDER BY " + _CLAIM_ORDER_SQL + " LIMIT 1", (session_id,)).fetchone()
        if head is not _ANY_HEAD and (row['admission_id'] if row is not None else None) != head:
            return False
        if row is None:
            return None
        generation = session['runtime_generation'] + 1
        conn.execute('UPDATE sessions SET runtime_generation=? WHERE id=?', (generation, session_id))
        changed = conn.execute("UPDATE session_admissions SET status='started',owner_epoch=?,generation=? WHERE admission_id=? AND status='queued'", (epoch, generation, row['admission_id']))
        if changed.rowcount != 1:
            raise RuntimeStoreError('stale_generation')
        claimed = _row(_admission(conn, row['admission_id']))
        # The transcript high-water mark at the claim (``messages.id`` is AUTOINCREMENT across every
        # session): a row above it on this conversation was written by this turn, so settlement can
        # tell this turn's own failed-turn boundary from an earlier turn's (#134889 GW-21).
        claimed['transcript_mark'] = conn.execute('SELECT COALESCE(MAX(id), 0) FROM messages').fetchone()[0]
        return claimed
    return db._execute_write(write)


def settle_session_input(db, *, epoch: int, admission_id: str, generation: int, outcome: str,
                         result: dict | None = None, _transfers=None, _terminal_write=None) -> dict:
    """``_terminal_write(conn, row)`` is the owner's same-transaction effect (a transcript notice,
    ``gateway.session_results.finish_result``); like ``resolve_unknown_session_input``'s it must
    not commit, may run again on SQLite retry, and raising rolls the settlement back."""
    if outcome not in ('completed', 'interrupted', 'rejected', 'failed'):
        raise RuntimeStoreError('invalid_params')
    from hermes_state_terminal import compact_result
    def write(conn):
        _epoch(conn, epoch)
        row = _admission(conn, admission_id)
        session = _session(conn, row['target_session_id'])
        if (row['status'] != 'started' or row['owner_epoch'] != epoch
                or type(generation) is not int or row['generation'] != generation
                or session['runtime_generation'] != generation):
            raise RuntimeStoreError('stale_generation')
        _retire_admission_workers(conn, row, epoch)
        if _terminal_write is not None:
            _terminal_write(conn, row)
        if result is not None:
            from hermes_state_terminal import store_result, stored_result_json, trim_result_cache
            store_result(conn, admission_id, stored_result_json(
                compact_result(result, user_message=json.loads(row['payload_json']).get('text'))))
            # Same transaction as the insert, so the cache cannot outgrow its cap between
            # maintenance passes; bounded per write so a store still carrying a legacy flood
            # pays its one-time eviction in maintenance, not inside a turn's settlement.
            trim_result_cache(conn, seed=False, max_evictions=200)
        conn.execute("UPDATE session_admissions SET status='terminal',outcome=? WHERE admission_id=?", (outcome, admission_id))
        settle_steer_transfers(conn, epoch=epoch, generation=generation, transfers=_transfers, outcome=outcome)
        conn.execute('UPDATE sessions SET runtime_revision=runtime_revision+1 WHERE id=?', (row['target_session_id'],))
        return _row(_admission(conn, admission_id))
    return db._execute_write(write)


_CANCEL_QUEUED = "UPDATE session_admissions SET status='terminal',outcome='cancelled' WHERE admission_id=?"


def cancel_session_input(db, *, epoch: int, admission_id: str) -> dict:
    def write(conn):
        _epoch(conn, epoch)
        row = _admission(conn, admission_id)
        if row['status'] == 'unknown':
            raise RuntimeStoreError('unknown_execution')
        # A steer in transfer reads as its running claim and settles with it: as started, not cancellable.
        if row['status'] == 'started' or row['outcome'] == STEERING:
            raise RuntimeStoreError('stale_generation')
        if row['status'] == 'queued':
            conn.execute(_CANCEL_QUEUED, (admission_id,))
        return _row(_admission(conn, admission_id))
    return db._execute_write(write)


# A queued admission handed to its FIFO's running claim: terminal (never claimable, outside the queue
# cap) but not yet an outcome. It is bound to that claim's ``(owner_epoch, generation)`` and settles
# with it: ``steered`` once the claim completes with the text delivered, ``interrupted`` otherwise, or
# back to ``queued`` (its own FIFO place) when the text never reached the claim's agent.
STEERING = 'steering'


def steer_replayed(row) -> bool:
    """``row`` is a committed transfer (still in flight, or settled ``steered``): an exact retry of
    ``prompt.steer_queued`` replays it."""
    return row['status'] == 'terminal' and row['outcome'] in (STEERING, 'steered')


def _requeue_transfer(conn, *, admission_id: str, epoch: int, generation: int) -> bool:
    """A transfer still bound to the claim ``(epoch, generation)`` goes back to its FIFO place (``seq``)."""
    return conn.execute("UPDATE session_admissions SET status='queued',outcome=NULL,generation=NULL "
                        "WHERE admission_id=? AND status='terminal' AND outcome=? AND owner_epoch=? "
                        "AND generation=?", (admission_id, STEERING, epoch, generation)).rowcount == 1


def steer_session_input(db, *, epoch: int, admission_id: str, generation: int) -> tuple[dict, bool]:
    """Hand a still-queued admission to its FIFO's running claim: queued -> terminal ``steering``
    bound to ``generation`` in one write, only while ``generation`` is the started claim this owner
    holds, so the drain can never also claim it. ``(row, True)`` when this call committed the
    transfer, ``(row, False)`` for an exact retry of one already committed (never delivered twice)."""
    def write(conn):
        _epoch(conn, epoch)
        row = _admission(conn, admission_id)
        if steer_replayed(row):
            return _row(row), False
        if row['status'] != 'queued':
            raise RuntimeStoreError('admission_started')
        if type(generation) is not int or conn.execute(
                "SELECT 1 FROM session_admissions WHERE target_session_id=? AND status='started' "
                "AND owner_epoch=? AND generation=?", (row['target_session_id'], epoch, generation)).fetchone() is None:
            raise RuntimeStoreError('session_idle')
        conn.execute("UPDATE session_admissions SET status='terminal',outcome=?,owner_epoch=?,generation=? "
                     "WHERE admission_id=?", (STEERING, epoch, generation, admission_id))
        return _row(_admission(conn, admission_id)), True
    return db._execute_write(write)


def settle_steer_transfers(conn, *, epoch: int, generation: int, transfers, outcome: str) -> None:
    """In the receiving claim's terminal write: each admission bound to it settles ``steered`` only if
    its text reached the claim's agent (``transfers[id]``) and the claim completed; a delivered text
    under any other ending is ``interrupted`` (never replayed); an undelivered one is queued again."""
    for admission_id, delivered in (transfers or {}).items():
        if not delivered:
            _requeue_transfer(conn, admission_id=admission_id, epoch=epoch, generation=generation)
            continue
        conn.execute("UPDATE session_admissions SET outcome=? WHERE admission_id=? AND status='terminal' "
                     "AND outcome=? AND owner_epoch=? AND generation=?",
                     ('steered' if outcome == 'completed' else 'interrupted', admission_id, STEERING, epoch, generation))


def revert_steer_input(db, *, epoch: int, admission_id: str, generation: int) -> bool:
    """A transfer whose text never reached the claim's agent: the admission is queued again, in its
    original FIFO place (its ``seq``). False when the claim's settlement already decided it."""
    def write(conn):
        _epoch(conn, epoch)
        return _requeue_transfer(conn, admission_id=admission_id, epoch=epoch, generation=generation)
    return db._execute_write(write)


REPLACEMENT_PREFIX = 'gateway.queued_replacement.v1.'


def replacement_binding(principal_id: str, session_id: str, request_id: str) -> str:
    """The durable key binding a replacement's identity to the admission it retired."""
    return REPLACEMENT_PREFIX + admission_fingerprint(canonical_target=session_id,
                                                      payload={'principal': principal_id, 'request': request_id})


def retire_replaced_input(conn, admission_id: str, binding: str) -> None:
    """Inside the replacement's own admission write: the replaced row, still queued, is cancelled
    in the same transaction that admits its successor at the FIFO tail, which is bound to it."""
    row = _admission(conn, admission_id)
    if row['status'] != 'queued':
        raise RuntimeStoreError('admission_started')
    conn.execute(_CANCEL_QUEUED, (admission_id,))
    conn.execute('INSERT OR REPLACE INTO state_meta(key,value) VALUES(?,?)', (binding, json.dumps(admission_id)))


def check_replaced_input(conn, admission_id: str, binding: str) -> None:
    """The exact replay of a replacement answers only the request that retired ``admission_id``."""
    saved = conn.execute('SELECT value FROM state_meta WHERE key=?', (binding,)).fetchone()
    if saved is None or json.loads(saved[0]) != admission_id:
        raise RuntimeStoreError('admission_conflict')


def release_session_input(db, *, epoch: int, admission_id: str, generation: int) -> bool:
    """Hand an unstarted claim back to its FIFO place: ``started`` -> ``queued`` at its own seq.

    A drain that claimed a row and could not do the work releases it rather than settling it. The
    row then pins the frontier at its own seq and is the first row the next pass retries, so no
    later row can be claimed past it. Only the claim's own owner and generation may release it.
    """
    def write(conn):
        _epoch(conn, epoch)
        row = _admission(conn, admission_id)
        if row['status'] != 'started' or row['owner_epoch'] != epoch:
            return False
        if type(generation) is not int or row['generation'] != generation:
            return False
        changed = conn.execute("UPDATE session_admissions SET status='queued',generation=NULL "
                               "WHERE admission_id=? AND status='started' AND owner_epoch=? "
                               "AND generation=?", (admission_id, epoch, generation))
        if changed.rowcount != 1:
            return False
        conn.execute('UPDATE sessions SET runtime_revision=runtime_revision+1 WHERE id=?',
                     (row['target_session_id'],))
        return True
    return db._execute_write(write)


def rehome_queued_inputs(db, *, epoch: int, old_session_id: str, new_session_id: str,
                         principal_prefix: str) -> list[str]:
    """Re-target the old owner's still-queued ``principal_prefix*`` admissions onto
    ``new_session_id`` in one transaction (the compression-exhaustion auto-reset).

    Each row keeps its admission id and request id (so retry dedupe survives) and takes a seq at
    the NEW inbox's TAIL, above whatever frontier that lane has already drained. Keeping the old
    seq instead would land the rows *behind* the target's frontier, where a drain that resumes from
    it never returns: a queued row stranded below a terminal one while still counting as queued.
    The moved rows keep their FIFO order among themselves. The digest is re-keyed to the new
    target. Nothing moves while the old FIFO holds an ``unknown`` row (the operator's to resume).
    Returns the moved admission ids in FIFO order.
    """
    for value in (old_session_id, new_session_id, principal_prefix):
        _text(value)
    def write(conn):
        _epoch(conn, epoch)
        _session(conn, new_session_id)
        if conn.execute("SELECT 1 FROM session_admissions WHERE target_session_id=? AND status='unknown'",
                        (old_session_id,)).fetchone():
            return []
        rows = conn.execute("SELECT * FROM session_admissions WHERE target_session_id=? AND status='queued' "
                            "AND substr(principal_id,1,?)=? ORDER BY seq",
                            (old_session_id, len(principal_prefix), principal_prefix)).fetchall()
        tail = conn.execute("SELECT COALESCE(MAX(seq),0) FROM session_admissions "
                            "WHERE target_session_id=?", (new_session_id,)).fetchone()[0]
        for offset, row in enumerate(rows, start=1):
            digest = admission_fingerprint(canonical_target=new_session_id, payload={
                'input': json.loads(row['payload_json']), 'intent': row['intent']})
            conn.execute("UPDATE session_admissions SET target_session_id=?,lineage_json=?,payload_digest=?,"
                         "seq=? WHERE admission_id=? AND status='queued'",
                         (new_session_id, json.dumps([new_session_id]), digest, int(tail) + offset,
                          row['admission_id']))
        if rows:
            # An explicit seq above the AUTOINCREMENT high-water must raise the sequence too, or
            # the next admitted row would collide with the tail we just wrote.
            conn.execute("UPDATE sqlite_sequence SET seq=MAX(seq, ?) WHERE name='session_admissions'",
                         (int(tail) + len(rows),))
            for sid in (old_session_id, new_session_id):
                conn.execute('UPDATE sessions SET runtime_revision=runtime_revision+1 WHERE id=?', (sid,))
        return [row['admission_id'] for row in rows]
    return db._execute_write(write)


def retarget_local_automation(db, *, epoch: int, session_id: str, principal_id: str,
                               old_targets, new_target: str) -> list[str]:
    """Point a LOCAL owner's still-queued ``principal_id`` automation rows (a Bot Chat's queued
    ``hermes peer dm`` turns, plugin and completion notices) that name a pre-reset transcript in
    ``old_targets`` at ``new_target``, in one transaction (the compression-exhaustion auto-reset).
    A LOCAL FIFO's owner is its receipt id and survives the reset; only the descriptor's ``target``
    goes stale, and the drain refuses a stale one (``admission_conflict``), pausing the FIFO for
    good. Admission id, request id and seq are kept; the digest is re-keyed to the new payload.
    Nothing moves behind an ``unknown`` head. Returns the retargeted admission ids in FIFO order."""
    for value in (session_id, principal_id, new_target, *old_targets):
        _text(value)
    old_targets = set(old_targets)

    def write(conn):
        _epoch(conn, epoch)
        _session(conn, new_target)
        if conn.execute("SELECT 1 FROM session_admissions WHERE target_session_id=? AND status='unknown'",
                        (session_id,)).fetchone():
            return []
        moved = []
        for row in conn.execute("SELECT * FROM session_admissions WHERE target_session_id=? AND status='queued' "
                                "AND principal_id=? ORDER BY seq", (session_id, principal_id)).fetchall():
            payload = json.loads(row['payload_json'])
            descriptor = payload.get('local_automation_v1') if isinstance(payload, dict) else None
            if not isinstance(descriptor, dict) or descriptor.get('target') not in old_targets:
                continue
            descriptor['target'] = new_target
            digest = admission_fingerprint(canonical_target=session_id, payload={'input': payload, 'intent': row['intent']})
            conn.execute("UPDATE session_admissions SET payload_json=?,payload_digest=? WHERE admission_id=? AND status='queued'",
                         (_json(payload), digest, row['admission_id']))
            moved.append(row['admission_id'])
        if moved:
            conn.execute('UPDATE sessions SET runtime_revision=runtime_revision+1 WHERE id=?', (session_id,))
        return moved
    return db._execute_write(write)


def recover_session_inputs(db, *, epoch: int) -> int:
    """Never replay started work. Live worker adoption is a separate explicit operation.

    THE LATCH IS RELEASED AT THE BUMP, NOT HERE. ``begin_runtime_epoch`` releases the rows its
    own increment made stale in the same transaction, so this sweep is the reconciler: it runs
    again at boot to catch anything a bump did not own (an imported store, a row written by a
    path that never bumps) and it returns 0 when the bump already did the work.
    """
    def write(conn):
        _epoch(conn, epoch)
        return _release_stale_in_flight(conn, epoch)
    return db._execute_write(write)


# --------------------------------------------------------------------------
# the admission strand: the finding that ACTS (clause 8)
# --------------------------------------------------------------------------
#: The board and the lane a stranded admission is filed on. Deterministic routing: a target that
#: can never be claimed again is a runtime defect, so the card goes to the platform design owner
#: whose repair it is -- never to the lane whose conversation happens to be latched, which cannot
#: fix a claim predicate. Both are env-overridable for a host that names them differently.
ADMISSION_STRAND_BOARD = os.environ.get('HERMES_ADMISSION_STRAND_BOARD', 'platform')
ADMISSION_STRAND_ASSIGNEE = os.environ.get('HERMES_ADMISSION_STRAND_ASSIGNEE', 'platform-stl')
#: A non-profile producer origin, so the card's provenance names the SWEEP, not a lane.
ADMISSION_STRAND_CREATED_BY = 'state-runtime-sweep'
ADMISSION_STRAND_IDEMPOTENCY_PREFIX = 'admission-strand:'
ADMISSION_STRAND_TITLE = ('[state-runtime] a queued admission sits behind an unknown row and can '
                          'never be claimed')
_log = logging.getLogger(__name__)


def admission_strand_census(db) -> dict:
    """Per target, the ``unknown`` rows that still refuse it and the ``queued`` rows behind them.

    READ ONLY, and timestamped: a count with no instant cannot be re-measured. ``stranded`` is the
    number of queued rows whose ``seq`` is after the target's first ``unknown`` row -- ``seq`` is the
    only ordering this table has (``session_admissions`` carries no timestamp), so it is the only
    evidence a row is behind another. A target with ``unknown`` rows and no queued row behind them is
    reported as latched-with-nothing-behind: the door is dead, no message is stranded today.
    """
    from datetime import datetime, timezone
    with db._read_ctx() as conn:
        # The census sweeps EVERY store, and a store this runtime never booted (the control-plane
        # profile carries session_admissions but no runtime_epoch) must report its latch, not abort
        # the sweep. A missing table is a fact the census states (epoch None / no admissions), never
        # an exception: an unattended sweep that dies on store one reports nothing for all of them.
        tables = {row[0] for row in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' "
            "AND name IN ('runtime_epoch','session_admissions')")}
        epoch = None
        if 'runtime_epoch' in tables:
            row = conn.execute('SELECT epoch FROM runtime_epoch WHERE singleton=1').fetchone()
            epoch = row[0] if row else None
        if 'session_admissions' not in tables:
            unknown, queued = [], []
        else:
            unknown = conn.execute(
                "SELECT seq,target_session_id,owner_epoch,admission_id FROM session_admissions "
                "WHERE status='unknown' ORDER BY seq").fetchall()
            queued = conn.execute(
                "SELECT seq,target_session_id FROM session_admissions WHERE status='queued' "
                "ORDER BY seq").fetchall()
    targets: dict = {}
    for entry in unknown:
        targets.setdefault(entry['target_session_id'], {'unknown': [], 'queued': [], 'stranded': 0}
                           )['unknown'].append({'seq': entry['seq'], 'owner_epoch': entry['owner_epoch'],
                                                'admission_id': entry['admission_id']})
    for entry in queued:
        data = targets.get(entry['target_session_id'])
        if data is not None:
            data['queued'].append({'seq': entry['seq']})
    total = 0
    for data in targets.values():
        first_unknown = min(row['seq'] for row in data['unknown'])
        data['stranded'] = sum(1 for row in data['queued'] if row['seq'] > first_unknown)
        total += data['stranded']
    return {
        'db_path': str(getattr(db, 'db_path', '')),
        'epoch': epoch,
        'read_at': datetime.now(timezone.utc).isoformat(),
        'targets': targets,
        'latched_targets': len(targets),
        'stranded': total,
    }


def admission_strand_key(census: dict) -> str:
    """The incident key: stable while THIS latch stands, new for a different one.

    Derived from the epoch and the (target, unknown seq) pairs only -- no clock, no ledger, so two
    evaluations of the same latch produce the same key and the board returns the same row.
    """
    parts = [f"{target}:{','.join(str(row['seq']) for row in data['unknown'])}"
             for target, data in sorted(census['targets'].items())]
    return f"{ADMISSION_STRAND_IDEMPOTENCY_PREFIX}{census.get('epoch')}:" + '|'.join(parts)


def admission_strand_body(census: dict, *, key: str) -> str:
    """Every number a reader needs to act, and the edge that clears it -- no other tooling."""
    lines = [
        '## Observed -- a queued admission can never be claimed',
        '',
        'A target session holds an `unknown` admission. :func:`claim_session_input` refuses the whole',
        'target with `unknown_execution`, so the `queued` rows behind it are unclaimable until that',
        '`unknown` row is settled. Nothing in the claim path reports this: the sender simply gets no',
        'delivery, which is the silent-failure class this host rules out.',
        '',
        f"- store: `{census['db_path']}`",
        f"- runtime epoch: {census['epoch']} (read_at {census['read_at']})",
        f"- latched targets: {census['latched_targets']}",
        f"- stranded queued rows: {census['stranded']}",
        '',
        '| target session | unknown seq | owner epoch | queued seqs behind it |',
        '|---|---|---|---|',
    ]
    for target, data in sorted(census['targets'].items()):
        unknown = ', '.join(str(row['seq']) for row in data['unknown'])
        owner = ', '.join(str(row['owner_epoch']) for row in data['unknown'])
        behind = ', '.join(str(row['seq']) for row in data['queued']) or '(none)'
        lines.append(f"| `{target}` | {unknown} | {owner} | {behind} |")
    lines += [
        '',
        '### What clears it',
        '',
        '- an `unknown` row whose owner epoch is STALE is abandoned by the next epoch bump or boot',
        '  sweep (`_release_stale_in_flight`), and the row behind it becomes claimable in the same pass;',
        '- an `unknown` row owned by the CURRENT epoch is a person\'s turn with no known outcome: it is',
        '  settled by `settle_session_input` (completed) or `resolve_unknown_session_input` (discard),',
        '  never by the sweep, because replaying it would duplicate the work.',
        '',
        'This card is filed by the state runtime sweep itself, deterministically: no model is',
        'consulted and no backlog is silently tolerated. The key below is one row per LATCH.',
        '',
        f'- idempotency key: `{key}`',
    ]
    return '\n'.join(lines)


def _create_card(*, title: str, body: str, assignee: str, board: str, idempotency_key: str) -> str:
    """The ONE seam the tests stub: the fork's own board API."""
    from hermes_cli import kanban_db as kb
    from hermes_cli import kanban_db_connect as kbc

    with kbc.connect_closing(board=board) as conn:
        return str(kb.create_task(conn, title=title, body=body, assignee=assignee,
                                  created_by=ADMISSION_STRAND_CREATED_BY,
                                  idempotency_key=idempotency_key) or '')


def admission_strand_alert(db, *, board: str | None = None, assignee: str | None = None,
                           create=None, log_fn=None, census: dict | None = None) -> dict:
    """One evaluation: the census, ONE log line, and -- on a latch -- ONE keyed card.

    Never raises on the board's account: a board outage must not turn the boot sweep into an
    outage, and the log line is emitted either way. Returns the census plus ``card_id`` / ``filed``
    / ``error`` / ``body``.
    """
    log = log_fn or (lambda event, record=None, **fields: _log.info('%s %s', event, fields))
    board = board or ADMISSION_STRAND_BOARD
    assignee = assignee or ADMISSION_STRAND_ASSIGNEE
    census = admission_strand_census(db) if census is None else census
    card_id, filed, error, body = None, False, None, None
    if census['latched_targets']:
        key = admission_strand_key(census)
        body = admission_strand_body(census, key=key)
        try:
            card_id = str((create or _create_card)(
                title=ADMISSION_STRAND_TITLE, body=body, assignee=assignee,
                board=board, idempotency_key=key) or '') or None
            filed = card_id is not None
        except Exception as exc:
            error = f'{exc.__class__.__name__}: {exc}'
            _log.warning('admission strand alert could not be filed: %s', error)
    log('admission_strand', None, latched=census['latched_targets'],
        stranded=census['stranded'], epoch=census['epoch'], read_at=census['read_at'],
        card=card_id or '-')
    return dict(census, card_id=card_id, filed=filed, error=error, body=body,
                board=board, assignee=assignee)


def mutation_receipt_key(principal_id, session_id, request_id, *, operation, payload, expected_revision,
                         expected_generation=None):
    """``(state_meta key, digest)`` of a mutation request's durable exact-retry receipt."""
    key = 'gateway.mutation.v1.' + admission_fingerprint(
        canonical_target=session_id, payload={'principal': principal_id, 'request': request_id})
    fingerprint = {'operation': operation, 'payload': payload, 'expected_revision': expected_revision}
    if expected_generation is not None:
        fingerprint['expected_generation'] = expected_generation
    return key, admission_fingerprint(canonical_target=session_id, payload=fingerprint)


def replay_mutation_receipt(conn, key, digest):
    """The stored result of an exact retry, ``None`` when unseen; a different request refuses."""
    old = conn.execute('SELECT value FROM state_meta WHERE key=?', (key,)).fetchone()
    if old is None:
        return None
    receipt = json.loads(old[0])
    if receipt['digest'] != digest:
        raise RuntimeStoreError('admission_conflict')
    return receipt['result']


def mutate_runtime_session(db, *, epoch: int, principal_id: str, session_id: str,
                           request_id: str, expected_revision: int,
                           operation: str, payload: dict, expected_generation: int | None = None,
                           _live_guard=None, _authorize_write=None, _prepare_only=False, _prepared=None) -> dict:
    """Commit a closed metadata edit and its retry receipt in the same transaction.

    Caller authorizes the principal and resolves the canonical session. These
    metadata edits do not stop execution. Existing direct writers must migrate
    before this seam can provide universal revision fencing.
    """
    for value in (principal_id, session_id, request_id):
        _text(value)
    if type(expected_revision) is not int or expected_revision < 0:
        raise RuntimeStoreError('invalid_params')
    from hermes_state_mutations import validate_action, apply_action
    validate_action(operation, payload)
    if expected_generation is not None and (type(expected_generation) is not int or expected_generation < 0):
        raise RuntimeStoreError('invalid_params')
    if operation in {'delete', 'rewind', 'reset', 'branch', 'model', 'compress'} and expected_generation is None:
        raise RuntimeStoreError('invalid_params')
    # Snapshot caller data before waiting for the writer lock.
    payload = json.loads(_json(payload))
    key, digest = mutation_receipt_key(principal_id, session_id, request_id, operation=operation, payload=payload,
                                       expected_revision=expected_revision, expected_generation=expected_generation)

    def write(conn) -> tuple[dict, Optional[SessionGoneEvent]]:
        """The receipt result plus the on_session_delete event this commit owes (None on replay)."""
        _epoch(conn, epoch)
        replay = replay_mutation_receipt(conn, key, digest)
        if replay is not None:
            return replay, None
        session = conn.execute('SELECT * FROM sessions WHERE id=?', (session_id,)).fetchone()
        if session is None and operation != 'import':
            raise RuntimeStoreError('not_found')
        revision = session['runtime_revision'] if session else 0
        if revision != expected_revision:
            raise RuntimeStoreError('revision_conflict')
        if expected_generation is not None and (session is None or session['runtime_generation'] != expected_generation):
            raise RuntimeStoreError('stale_generation')
        if _live_guard is not None:
            from hermes_state_mutation_guards import delete_targets
            targets = delete_targets(conn, session_id) if operation == 'delete' else [session_id]
            _live_guard(targets)
        if _authorize_write is not None:
            _authorize_write(conn)
        if _prepare_only:
            from hermes_state_mutation_prepared import local_snapshot
            snapshot = local_snapshot(db, conn, session_id)
            if operation == 'branch':
                # The branch commit's own idle rule (queued input too), before the owner starts servers.
                from hermes_state_mutation_guards import require_idle
                require_idle(db, conn, list({session_id, snapshot['target']}))
            return {'snapshot': snapshot}, None
        affected, projection = apply_action(db, conn, session_id, operation, payload, prepared=_prepared)
        event = None
        if operation == 'delete':
            event = SessionGoneEvent(tuple(projection.get('deleted_ids') or (session_id,)), 'delete')
        elif payload.get('archived') is True and session is not None and not session['archived']:
            event = SessionGoneEvent(tuple(affected) or (session_id,), 'archive')
        conn.executemany('UPDATE sessions SET runtime_revision=runtime_revision+1 WHERE id=?',
                         [(target,) for target in affected])
        updated = conn.execute('SELECT * FROM sessions WHERE id=?', (session_id,)).fetchone()
        result = {'session_id': session_id, 'revision': updated['runtime_revision'] if updated else expected_revision + 1,
                  'execution_generation': updated['runtime_generation'] if updated else expected_generation,
                  'operation': operation, **projection}
        conn.execute('INSERT INTO state_meta(key,value) VALUES(?,?)',
                     (key, _json({'digest': digest, 'result': result})))
        return result, event
    result, event = db._execute_write(write)
    if event is not None:
        from hermes_state_common import emit_session_deleted
        emit_session_deleted(db, event.session_ids, reason=event.reason, primary=session_id)
    return result


_IMPORT_KEY = 'gateway.prompt_admissions_import.v1'


def _canonical_chain(conn, session_id):
    # Same selector as SessionDB.get_compression_chain, on OUR transaction connection.
    from hermes_state_compression import _CHAIN_STEP_SQL
    _session(conn, session_id)
    chain = [session_id]
    for _ in range(100):
        child = conn.execute(_CHAIN_STEP_SQL, (chain[-1],)).fetchone()
        if child is None:
            return chain
        if child['id'] in chain:
            raise RuntimeStoreError('admission_conflict')
        chain.append(child['id'])
    raise RuntimeStoreError('admission_conflict')


def _import_legacy_row(conn, row, epoch, principal_id):
    for field in ('admission_id', 'target_session_id', 'root'):
        _text(row[field])
    lineage = json.loads(row['lineage'])
    if not isinstance(lineage, list) or row['target_session_id'] not in lineage:
        raise RuntimeStoreError('invalid_params')
    payload = json.loads(row['payload'])
    encoded = _json(payload)
    intent = payload.get('intent', 'queue')
    intent = 'redirect' if intent == 'interrupt' else intent
    if intent not in ('queue', 'steer', 'redirect') or row['status'] not in ('queued', 'started', 'unknown', 'terminal'):
        raise RuntimeStoreError('invalid_params')
    chain = _canonical_chain(conn, row['target_session_id'])
    target = chain[-1]
    status = 'unknown' if row['status'] == 'started' else row['status']
    generation = row['generation']
    if generation is None and status == 'unknown':
        generation = _session(conn, target)['runtime_generation'] + 1
    if generation is not None and (type(generation) is not int or generation < 0):
        raise RuntimeStoreError('invalid_params')
    digest = admission_fingerprint(canonical_target=target, payload={'input': payload, 'intent': intent})
    conn.execute("""INSERT INTO session_admissions(admission_id,request_id,principal_id,
        target_session_id,lineage_json,payload_json,payload_digest,intent,status,outcome,owner_epoch,generation)
        VALUES(?,?,?,?,?,?,?,?,?,?,?,?)""", (row['admission_id'], row['admission_id'], principal_id,
        target, json.dumps(chain), encoded, digest, intent, status, row['outcome'], epoch, generation))
    if generation is not None:
        conn.execute('UPDATE sessions SET runtime_generation=MAX(runtime_generation,?) WHERE id=?', (generation, target))


def import_legacy_session_admissions(db, *, epoch: int, source_path, principal_id: str,
                                     writers_drained: bool) -> int:
    """Import a frozen legacy snapshot; original file remains rollback evidence.

    The caller proves the old writers are drained before invoking this function.
    Fingerprinting uses SQL snapshot data, never a raw open/close on a live inode.
    """
    from contextlib import closing
    from pathlib import Path
    import hashlib
    import sqlite3
    from hermes_cli.sqlite_safe_read import connect_tracked
    if writers_drained is not True:
        raise RuntimeStoreError('invalid_params')
    _text(principal_id)
    source_path = Path(source_path).resolve(strict=True)
    with closing(connect_tracked(source_path.as_uri() + '?mode=ro', uri=True)) as source:
        source.row_factory = sqlite3.Row
        source.execute('PRAGMA query_only=ON')
        source.execute('BEGIN')
        rows = [dict(r) for r in source.execute('SELECT * FROM admissions ORDER BY seq')]
        executions = []
        if source.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='executions'").fetchone():
            executions = [dict(r) for r in source.execute('SELECT * FROM executions ORDER BY root')]
        fingerprint = hashlib.sha256(_json({'rows': rows, 'executions': executions}).encode('utf-8')).hexdigest()
        marker = _json({'source': str(source_path), 'fingerprint': fingerprint, 'imported_id_count': len(rows), 'principal_id': principal_id})
        def write(conn):
            _epoch(conn, epoch)
            old = conn.execute('SELECT value FROM state_meta WHERE key=?', (_IMPORT_KEY,)).fetchone()
            if old is not None:
                if old[0] != marker:
                    raise RuntimeStoreError('admission_conflict')
                return 0
            for execution in executions:
                generation = execution['generation']
                if type(generation) is not int or generation < 0:
                    raise RuntimeStoreError('invalid_params')
                target = _canonical_chain(conn, _text(execution['root']))[-1]
                conn.execute('UPDATE sessions SET runtime_generation=MAX(runtime_generation,?) WHERE id=?', (generation, target))
            for row in rows:
                _import_legacy_row(conn, row, epoch, principal_id)
            conn.execute('INSERT INTO state_meta(key,value) VALUES(?,?)', (_IMPORT_KEY, marker))
            return len(rows)
        return db._execute_write(write)


def resolve_unknown_session_input(db, *, epoch: int, admission_id: str, generation: int,
                                  _terminal_write=None, _captured=None) -> dict:
    """Explicit operator acknowledgement; resolves uncertainty, never requeues it.

    ``_terminal_write(conn, row)`` is the owner's same-transaction effect (the discarded turn's
    transcript boundary): it must not commit, may run again on SQLite retry, and raising rolls
    the whole resolution back, so the FIFO can never advance past an unclosed lost turn.
    ``_captured=(outcome, stored_result)`` is the exact result this owner captured for the turn
    before its settlement write failed; it commits with the resolution (only for an ``unknown``
    row stamped by this same owner epoch), so the finished answer is not thrown away."""
    from hermes_state_terminal import RESULT_PREFIX
    def write(conn):
        _epoch(conn, epoch)
        row = _admission(conn, admission_id)
        if (type(generation) is int and row['generation'] == generation and row['status'] == 'terminal'
                and (row['outcome'] == 'interrupted' or conn.execute(
                    'SELECT 1 FROM state_meta WHERE key=?', (RESULT_PREFIX + admission_id,)).fetchone())):
            return _row(row)
        if row['status'] == 'started' and row['owner_epoch'] == epoch:
            # A ``started`` row stamped by THIS epoch may still be a turn in flight. The turn lease
            # is the proof: while one is live the row is not retirable, and the refusal names it.
            # With no live lease the turn died inside this generation, and the row is a fossil.
            lease = _live_turn_lease(db, conn, row['target_session_id'])
            if lease is not None:
                raise RuntimeStoreError('admission_running', field='lease', detail=lease)
        elif row['status'] not in ('unknown', 'started'):
            raise RuntimeStoreError('stale_generation')
        # A ``started`` row from ANOTHER epoch is owned by a process generation that no longer
        # exists: it can never settle, so an operator acknowledgement retires it like an ``unknown``.
        if type(generation) is not int or row['generation'] != generation:
            raise RuntimeStoreError('stale_generation')
        outcome = 'interrupted'
        if _captured is not None and row['owner_epoch'] == epoch:
            outcome, stored = _captured
            if outcome not in ('completed', 'interrupted', 'failed'):
                raise RuntimeStoreError('invalid_params')
            from hermes_state_terminal import compact_result, store_result, stored_result_json, trim_result_cache
            store_result(conn, admission_id, stored_result_json(compact_result(
                stored, user_message=json.loads(row['payload_json']).get('text'))))
            trim_result_cache(conn, seed=False, max_evictions=200)
        if _terminal_write is not None:
            _terminal_write(conn, row)
        _retire_admission_workers(conn, row, row['owner_epoch'])
        conn.execute("UPDATE session_admissions SET status='terminal',outcome=? WHERE admission_id=?",
                     (outcome, admission_id))
        conn.execute('UPDATE sessions SET runtime_revision=runtime_revision+1 WHERE id=?', (row['target_session_id'],))
        return _row(_admission(conn, admission_id))
    return db._execute_write(write)


def _worker_public(row):
    result = dict(row)
    result.pop('adoption_digest')
    return result


def _worker_assignment(conn, execution_id, session_id, generation):
    row = conn.execute('SELECT * FROM worker_executions WHERE execution_id=?', (execution_id,)).fetchone()
    if row is None:
        raise RuntimeStoreError('not_found')
    if row['session_id'] != session_id:
        raise RuntimeStoreError('permission_denied')
    if (type(generation) is not int or row['generation'] != generation
            or _session(conn, session_id)['runtime_generation'] != generation):
        raise RuntimeStoreError('stale_generation')
    return row


def _linked_worker_admission(conn, session_id, generation, owner_epoch, statuses):
    placeholders = ','.join('?' for _ in statuses)
    rows = conn.execute(f"""SELECT * FROM session_admissions
        WHERE generation=? AND owner_epoch=? AND status IN ({placeholders})
          AND (target_session_id=? OR EXISTS (
              SELECT 1 FROM json_each(session_admissions.lineage_json) WHERE value=?
          )) ORDER BY seq""",
        (generation, owner_epoch, *statuses, session_id, session_id)).fetchall()
    if len(rows) > 1:
        raise RuntimeStoreError('admission_conflict')
    return rows[0] if rows else None


def _secret_digest(secret):
    import hashlib
    _text(secret)
    return hashlib.sha256(secret.encode('utf-8')).hexdigest()


def register_worker_execution(db, *, epoch: int, execution_id: str, session_id: str,
                              generation: int, kind: str, adoption_secret: str, require_idle: bool = False) -> dict:
    for value in (execution_id, session_id):
        _text(value)
    if kind not in ('cron', 'child', 'compute', 'kanban'):
        raise RuntimeStoreError('invalid_params')
    digest = _secret_digest(adoption_secret)
    def write(conn):
        _epoch(conn, epoch)
        session = _session(conn, session_id)
        if type(generation) is not int or session['runtime_generation'] != generation:
            raise RuntimeStoreError('stale_generation')
        old = conn.execute('SELECT * FROM worker_executions WHERE execution_id=?', (execution_id,)).fetchone()
        if old is not None:
            if (old['session_id'], old['generation'], old['kind'], old['owner_epoch'], old['adoption_digest']) != (session_id, generation, kind, epoch, digest):
                raise RuntimeStoreError('admission_conflict')
            return _worker_public(old)
        from hermes_state_runtime_workers import runtime_lineage, worker_states
        targets = runtime_lineage(conn, session_id)
        if require_idle and any(conn.execute("SELECT 1 FROM session_admissions WHERE target_session_id=? AND status IN ('queued','started','unknown')", (sid,)).fetchone() for sid in targets):
            raise RuntimeStoreError('stale_generation')
        if worker_states(conn, session_id):
            raise RuntimeStoreError('stale_generation')
        if any(conn.execute("SELECT 1 FROM session_admissions WHERE target_session_id=? AND status='unknown'", (sid,)).fetchone() for sid in targets):
            raise RuntimeStoreError('unknown_execution')
        conn.execute("""INSERT INTO worker_executions(execution_id,session_id,kind,owner_epoch,generation,status,adoption_digest)
            VALUES(?,?,?,?,?,'registered',?)""", (execution_id, session_id, kind, epoch, generation, digest))
        return _worker_public(_worker_assignment(conn, execution_id, session_id, generation))
    return db._execute_write(write)


def adopt_worker_execution(db, *, epoch: int, execution_id: str, session_id: str,
                           generation: int, adoption_secret: str) -> dict:
    """Authority first verifies the original producer claim and live worker proof."""
    import hmac
    digest = _secret_digest(adoption_secret)
    def write(conn):
        _epoch(conn, epoch)
        row = _worker_assignment(conn, execution_id, session_id, generation)
        if row['status'] == 'terminal':
            raise RuntimeStoreError('stale_generation')
        if not hmac.compare_digest(row['adoption_digest'], digest):
            raise RuntimeStoreError('permission_denied')
        # An admission-reserved worker reports to the reserving owner over that owner's pipes and
        # dies with them, so only its same-epoch handshake adopts it. A late handshake reaching a
        # restarted owner would re-arm the recovered `unknown` admission as `started` with nobody
        # left to settle it (and Discard refuses `started`); refuse it so recovery's verdict stands.
        if execution_id.startswith('admission-worker:') and row['owner_epoch'] != epoch:
            raise RuntimeStoreError('stale_epoch')
        linked = _linked_worker_admission(
            conn, session_id, generation, row['owner_epoch'], ('started', 'unknown'))
        if linked is not None:
            changed = conn.execute("""UPDATE session_admissions SET owner_epoch=?,status='started'
                WHERE admission_id=? AND generation=? AND owner_epoch=?
                AND status IN ('started','unknown')""",
                (epoch, linked['admission_id'], generation, row['owner_epoch']))
            if changed.rowcount != 1:
                raise RuntimeStoreError('stale_generation')
        changed = conn.execute(
            "UPDATE worker_executions SET owner_epoch=?,status='running' WHERE execution_id=?",
            (epoch, execution_id))
        if changed.rowcount != 1:
            raise RuntimeStoreError('stale_generation')
        return _worker_public(_worker_assignment(conn, execution_id, session_id, generation))
    return db._execute_write(write)


_MESSAGE_FIELDS = frozenset({
    'role', 'content', 'tool_name', 'tool_calls', 'tool_call_id', 'token_count',
    'finish_reason', 'reasoning', 'reasoning_content', 'reasoning_details',
    'codex_reasoning_items', 'codex_message_items', 'platform_message_id', 'message_id',
    'observed', 'effect_disposition', '_compressed_summary', 'timestamp', 'api_content',
    'display_kind', 'display_metadata', '_row_id', '_canonical_content', DB_ROW_SNAPSHOT, CANONICAL_ROW, DATA_USE,
    # Main's durable message identity (message_uid / merge witness / tool-call uids) and the alternation
    # repair's row counts ride every persisted dict; the owner's insert and coverage read them.
}) | PERSISTENCE_ONLY_MESSAGE_FIELDS | {ABSORBED_ROW_IDS}
# Compaction handoffs (archive/publish) also carry the summary's user-turn flag. This is the closed
# boundary the owner validates AND the projection the worker facade applies to live dicts first.
HANDOFF_MESSAGE_FIELDS = _MESSAGE_FIELDS | {'_compressed_summary_has_user_turn'}
# Row state the owner's insert and transcript repair stamp on each message (main mutates the caller's
# dict in place; a worker gets it back as an annotation). None = absent, so a stale adoption is cleared.
# The owner-minted identity rides too: a worker dict without it re-mints a new uid on every later
# archive/rotation copy, so the logical message changes identity across generations.
_ROW_ANNOTATION_KEYS = ('_row_id', 'timestamp', DB_ROW_SNAPSHOT, CANONICAL_ROW,
                        MESSAGE_UID, TOOL_CALL_UIDS, TOOL_CALL_UID)


def row_annotations(messages):
    return [{key: msg.get(key) for key in _ROW_ANNOTATION_KEYS} for msg in messages]


def _worker_append(db, conn, session_id, payload):
    if set(payload) - {'messages', 'turn_lease_holder'} or 'messages' not in payload:
        raise RuntimeStoreError('invalid_params')
    messages = payload['messages']
    if not isinstance(messages, list) or len(messages) > 1000:
        raise RuntimeStoreError('invalid_params')
    for msg in messages:
        if (not isinstance(msg, dict) or set(msg) - _MESSAGE_FIELDS
                or msg.get('role') not in ('user', 'assistant', 'system', 'tool')):
            raise RuntimeStoreError('invalid_params')
        # Existing row annotations can adopt only rows in THIS transcript.
        if '_row_id' in msg and not conn.execute(
                'SELECT 1 FROM messages WHERE id=? AND session_id=?',
                (msg['_row_id'], session_id)).fetchone():
            raise RuntimeStoreError('permission_denied')
    holder = payload.get('turn_lease_holder')
    if holder is not None:
        _text(holder)
    count = db._append_messages_in_transaction(conn, session_id, messages, turn_lease_holder=holder)
    return {'count': count, 'annotations': row_annotations(messages)}


def _worker_turn(db, conn, session_id, payload, operation):
    import time
    from hermes_state_compression import _claim_lease_row
    from hermes_state import _compression_lock_holder_process_is_dead
    allowed = {'holder'} if operation == 'turn.release' else {'holder', 'ttl_seconds'}
    if set(payload) != allowed:
        raise RuntimeStoreError('invalid_params')
    holder = _text(payload['holder'])
    ttl = payload.get('ttl_seconds', 300)
    if type(ttl) not in (float, int) or not 0.1 <= ttl <= 3600:
        raise RuntimeStoreError('invalid_params')
    key = db._session_turn_lease_key_on_conn(conn, session_id)
    now = time.time()
    if operation == 'turn.acquire':
        value = _claim_lease_row(conn, 'session_turn_leases', 'conversation_id', key,
            holder, now, now + ttl,
            lambda h, e: float(e) <= now or _compression_lock_holder_process_is_dead(h))[0]
    elif operation == 'turn.renew':
        value = conn.execute('UPDATE session_turn_leases SET expires_at=? WHERE conversation_id=? AND holder=?',
                             (now + ttl, key, holder)).rowcount > 0
    else:
        conn.execute('DELETE FROM session_turn_leases WHERE conversation_id=? AND holder=?', (key, holder))
        value = None
    return {'value': value}


def _worker_usage(db, conn, session_id, payload, *, auxiliary=False):
    from hermes_state_usage import _MODEL_USAGE_FIELDS, _TOKEN_COUNTERS
    source = None
    if not auxiliary:
        # ``source`` is the worker platform (turn_usage._agent_session_source). A Desktop
        # managed worker passes ``gui``; created_surface maps that to ``desktop``. The row
        # is usually stamped at admission. A compression child can still be NULL (or an
        # auxiliary-usage ``unknown``), and this worker never create_session's it, so fill
        # only an unset column, as the creator upsert does.
        raw = payload.get('source')
        source = raw if isinstance(raw, str) else None
        payload = {k: v for k, v in payload.items() if k != 'source'}
    allowed = (_MODEL_USAGE_FIELDS - {'billing_mode', 'actual_cost_usd', 'cost_status', 'cost_source'} | {'task'}) if auxiliary else (_MODEL_USAGE_FIELDS | {'pricing_version', 'absolute', 'task', 'prompt_cache_clock'})
    if set(payload) - allowed:
        raise RuntimeStoreError('invalid_params')
    for key, value in payload.items():
        if key in (*_TOKEN_COUNTERS, 'api_call_count'):
            valid = type(value) is int and 0 <= value <= 2**53
        elif key in ('estimated_cost_usd', 'actual_cost_usd'):
            valid = value is None or (type(value) in (int, float) and 0 <= value <= 1e12)
        elif key == 'absolute':
            valid = type(value) is bool
        else:
            valid = value is None or (isinstance(value, str) and len(value) <= 4096)
        if not valid:
            raise RuntimeStoreError('invalid_params')
    if auxiliary:
        if not payload.get('task'):
            raise RuntimeStoreError('invalid_params')
        db._record_model_usage(conn, session_id, **({'api_call_count': 1} | payload))
    else:
        if payload.get('prompt_cache_clock') is not None:
            from hermes_state_worker_context import stamp_cache_generation
            payload = dict(payload, prompt_cache_clock=stamp_cache_generation(conn, session_id,
                                                                              payload['prompt_cache_clock']))
        db._update_token_counts_in_transaction(conn, session_id, **payload)
        # The managed worker's platform is the policy label (gui), not the in-process
        # agent surface (desktop). Stamp the same created_surface the insert uses.
        from gateway.session_policy import created_surface
        from hermes_state_compression import _UNSET_CREATED_SQL, stamp_compression_ancestors
        surfaced = created_surface(source)
        if surfaced:
            conn.execute(
                "UPDATE sessions SET created_source=? WHERE id=? AND "
                + _UNSET_CREATED_SQL.format(col="created_source"),
                (surfaced, session_id))
            stamp_compression_ancestors(conn, session_id)
    return {'value': None}


def _worker_finish(db, conn, session_id, payload):
    if payload:
        raise RuntimeStoreError('invalid_params')
    return {'status': 'terminal'}


def mutate_worker_execution(db, *, epoch, execution_id, session_id, generation,
                            sequence, operation, payload):
    """One closed durable mutation and receipt; never call a self-committing API here."""
    from hermes_state_worker_context import (worker_context, worker_prompt, worker_row_role, worker_sidecars,
                                             worker_tail_role, worker_tool_names)
    from hermes_state_worker_compression import WORKER_COMPRESSION_HANDLERS
    from hermes_state_worker_lifecycle import WORKER_LIFECYCLE_HANDLERS
    handlers = {
        **WORKER_LIFECYCLE_HANDLERS,
        **WORKER_COMPRESSION_HANDLERS,
        'session.context': worker_context,
        'session.prompt': worker_prompt,
        'session.sidecars': worker_sidecars,
        'session.tools': worker_tool_names,
        'session.tail_role': worker_tail_role,
        'session.row_role': worker_row_role,
        'transcript.append': _worker_append,
        'execution.finish': _worker_finish,
        'usage.main': _worker_usage,
        'usage.auxiliary': lambda db, conn, sid, p: _worker_usage(db, conn, sid, p, auxiliary=True),
        **{name: (lambda db, conn, sid, p, op=name: _worker_turn(db, conn, sid, p, op))
           for name in ('turn.acquire', 'turn.renew', 'turn.release')},
    }
    return apply_worker_receipt(db, epoch=epoch, execution_id=execution_id, session_id=session_id,
                                generation=generation, sequence=sequence, operation=operation,
                                payload=payload, handlers=handlers)


def apply_worker_receipt(db, *, epoch, execution_id, session_id, generation, sequence,
                         operation, payload, handlers):
    """The one worker receipt transaction every ``worker.persist`` family shares.

    An exact (execution, sequence, digest) retry returns the stored result; otherwise the
    epoch, assignment, live status and next sequence are fenced, ``handlers[operation]`` runs on
    the transaction connection (it must not commit), and its result is stored as the receipt.
    ``execution.finish`` is the only operation that makes the execution terminal.
    """
    from hermes_state_worker_compression import worker_receipt_assignment
    if type(sequence) is not int or sequence < 1 or not isinstance(operation, str) or operation not in handlers:
        raise RuntimeStoreError('invalid_params')
    encoded = _json(payload)
    if len(encoded.encode('utf-8', errors='surrogatepass')) > 4 * 1024 * 1024:
        raise RuntimeStoreError('invalid_params')
    digest = admission_fingerprint(canonical_target=session_id,
                                  payload={'operation': operation, 'payload': json.loads(encoded)})
    def write(conn):
        _epoch(conn, epoch)
        row = worker_receipt_assignment(conn, execution_id, session_id, generation, sequence, digest)
        if row['owner_epoch'] != epoch:
            raise RuntimeStoreError('stale_epoch')
        old = conn.execute('SELECT * FROM worker_receipts WHERE execution_id=? AND sequence=?',
                           (execution_id, sequence)).fetchone()
        if old is not None:
            if old['payload_digest'] != digest:
                raise RuntimeStoreError('admission_conflict')
            from hermes_state_runtime_workers import retired_receipt
            if retired_receipt(old['result_json']):
                raise RuntimeStoreError('stale_generation')  # a terminal execution's read copy
            return json.loads(old['result_json'])
        if row['status'] not in ('registered', 'running'):
            raise RuntimeStoreError('stale_generation')
        if sequence != row['last_sequence'] + 1:
            raise RuntimeStoreError('invalid_params')
        # Each SQLite retry gets fresh rows; rolled-back annotations must not escape.
        changes = conn.total_changes
        result = handlers[operation](db, conn, session_id, json.loads(encoded))
        # The CAS fence moves only when the handler changed durable state (or the execution
        # closes): a read-only receipt (context, history, lineage, lifecycle) must not make a
        # client's mutation built on the pre-read revision fail revision_conflict.
        changed = conn.total_changes != changes or operation == 'execution.finish'
        conn.execute('INSERT INTO worker_receipts(execution_id,sequence,payload_digest,result_json) VALUES(?,?,?,?)',
                     (execution_id, sequence, digest, json.dumps(result, ensure_ascii=True, allow_nan=False)))
        conn.execute("UPDATE worker_executions SET last_sequence=?,status=? WHERE execution_id=?",
                     (sequence, 'terminal' if operation == 'execution.finish' else 'running', execution_id))
        if changed:
            conn.execute('UPDATE sessions SET runtime_revision=runtime_revision+1 WHERE id=?', (session_id,))
        if operation == 'execution.finish':
            from hermes_state_runtime_workers import compact_terminal_receipts
            compact_terminal_receipts(conn, execution_id)
        return result
    return db._execute_write(write, patience_s=db._TRANSCRIPT_WRITE_PATIENCE_S)
