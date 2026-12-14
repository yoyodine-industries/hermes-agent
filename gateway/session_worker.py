"""Execution-scoped worker operations on the ordinary authenticated authority.

Only explicit local compute registrations are enabled here. A delegated child is reserved by
the owner on its parent's receipt stream (gateway/session_worker_child.py), never registered.

Every durable step below runs on the session-store's OWN bounded executor
(``gateway.session_executor``), which is the same path the owner's own store writes take — one
implementation for owner and secondaries. The JSON-RPC reply is built from this coroutine's return
value and from nothing else, so the receipt a worker waits for is answered only after the write's
transaction commits; a full queue or a passed deadline comes back as a NAMED refusal carrying the
queue depth and the wait.
"""
import hmac
import os

from persistence.authority.vocabulary import admission_fingerprint
from gateway.session_executor import SessionStoreRefused, run_session_write
from gateway.session_store_bridge import (
    adopt_worker_execution, mutate_worker_execution, register_worker_execution,
)
from persistence.core.errors import AuthorityRefusal as RuntimeStoreError
from persistence.sqlite.authority._runtime import _secret_digest

_SCOPE = {'profile_id', 'session_id', 'execution_id', 'generation', 'pid', 'birth', 'secret'}


async def _durable_write(fn, *args, task, **kwargs):
    """Run one durable worker write on the session-store executor, naming a refusal for the wire.

    ``RuntimeStoreError`` is the wire vocabulary (``reason``/``field``/``detail``/``retry_after``),
    so the executor's own refusal is translated HERE rather than leaking a gateway-internal type
    into the RPC layer — the worker then sees ``session_store_saturated`` or
    ``session_store_deadline`` with the queue depth and wait, not a bare "owner busy".
    """
    try:
        return await run_session_write(fn, *args, task=task, **kwargs)
    except SessionStoreRefused as exc:
        # A queue refusal reserved nothing (retryable at once); a deadline may still commit, so it
        # is reported as not-retryable-in-place: the worker re-asks it idempotently, and the
        # receipt transaction dedupes that replay on (execution, sequence, digest).
        raise RuntimeStoreError(
            exc.code,
            field='session_store_executor',
            detail=(f'queue_depth={exc.queue_depth} wait_ms={exc.wait_ms:.0f} '
                    f'workers={exc.workers} task={exc.task}'),
            retry_after=0.05 if exc.retryable else None,
        ) from None



def _claim(connection, ref, params):
    import psutil
    authority = connection.authority
    if params.get('profile_id') != authority.profile_id or connection.actor.profile_id != authority.profile_id:
        raise RuntimeStoreError('profile_mismatch')
    if not connection.actor.capabilities:
        raise RuntimeStoreError('permission_denied')
    pid, birth = params.get('pid'), params.get('birth')
    secret = params.get('secret')
    if (type(pid) is not int or pid <= 0 or pid == os.getpid()
            or type(birth) not in (int, float) or not isinstance(secret, str) or not 16 <= len(secret) <= 256):
        raise RuntimeStoreError('invalid_params')
    try:
        process = psutil.Process(pid)
        from hermes_cli.process_identity import worker_birth
        if (worker_birth(process) != birth or not process.is_running()
                or process.status() == psutil.STATUS_ZOMBIE
                or process.username() != psutil.Process().username()):
            raise RuntimeStoreError('permission_denied')
    except psutil.Error as exc:
        raise RuntimeStoreError('worker_not_live') from exc
    # Reuse the durable adoption digest as the producer claim. Changing any
    # assignment, principal, profile, PID birth or secret cannot adopt it.
    from hermes_state_worker_compression import worker_claim_origin
    origin = worker_claim_origin(authority.db, params)
    return admission_fingerprint(canonical_target=origin, payload={
        key: params[key] for key in _SCOPE} | {'session_id': origin, 'principal': connection.actor.subject})


def _verify(connection, ref, params, claim):
    from hermes_state_worker_compression import worker_retry_target
    authority = connection.authority
    target = worker_retry_target(authority.db, params)
    with authority.db._read_ctx() as conn:
        row = conn.execute('SELECT * FROM worker_executions WHERE execution_id=?',
                           (params['execution_id'],)).fetchone()
        if row is None:
            raise RuntimeStoreError('not_found')
        if row['session_id'] != target:
            raise RuntimeStoreError('permission_denied')
        if type(params['generation']) is not int or row['generation'] != params['generation']:
            raise RuntimeStoreError('stale_generation')
        if not hmac.compare_digest(row['adoption_digest'], _secret_digest(claim)):
            raise RuntimeStoreError('permission_denied')


async def worker_request(connection, ref, params, *, operation):
    from gateway.session_authorities import require_serving
    require_serving(connection.authority)  # adopt/persist would write with the released epoch
    if operation == "persist" and isinstance(params.get("operation"), str) and params["operation"].startswith("delegation."):
        from gateway.session_worker_delegation import worker_delegation_request
        return await worker_delegation_request(connection, ref, params)
    if operation == "persist" and params.get("operation") == "child.reserve":
        from gateway.session_worker_child import worker_child_request
        return await worker_child_request(connection, ref, params)
    extra = {'register': {'kind'}, 'adopt': set(), 'persist': {'epoch', 'sequence', 'operation', 'payload'}}[operation]
    if set(params) != _SCOPE | extra:
        raise RuntimeStoreError('invalid_params')
    claim = _claim(connection, ref, params)
    authority = connection.authority
    if operation == 'register':
        authority._require_admission_open()
    scope = {key: params[key] for key in ('execution_id', 'session_id', 'generation')}
    if operation == 'register':
        # Only a worker-adoption ticket (what a launched worker carries): an interactive client
        # must not park a 'registered' row that nothing reaps (the FIFO would pause until restart).
        authority.authorize(connection.actor, ref, 'worker:adopt')
        if params['kind'] != 'compute':
            raise RuntimeStoreError('unsupported_producer')
        return await _durable_write(register_worker_execution, authority.db, task='worker.register',
            epoch=authority.epoch, **scope, kind='compute', adoption_secret=claim, require_idle=True)
    if 'worker:adopt' not in connection.actor.capabilities:
        raise RuntimeStoreError('permission_denied')
    _verify(connection, ref, params, claim)
    if operation == 'adopt':
        return await _durable_write(adopt_worker_execution, authority.db, task='worker.adopt',
                                   epoch=authority.epoch, **scope, adoption_secret=claim)
    result = await _durable_write(mutate_worker_execution, authority.db,
                                 task=f"worker.persist.{params['operation']}",
                                 epoch=params['epoch'], **scope, sequence=params['sequence'],
                                 operation=params['operation'], payload=params['payload'])
    if params['operation'] == 'execution.finish':
        # Queued input parked behind this worker; nothing else would restart its FIFO.
        authority.wake_after_worker(params['session_id'])
    return result
