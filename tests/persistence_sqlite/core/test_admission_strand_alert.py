"""A latched admission must NAME itself in every refusal and ACT when it strands a FIFO.

Clause 3: every ``unknown_execution`` refusal names the row it refuses on and the edge that
clears it, so a sender can tell an owed turn from a stale-epoch latch.

Clause 8: a queued row behind an ``unknown`` head can never be claimed, and nothing in the
claim path reports it. The strand census counts it, and the alert files exactly one
idempotency-keyed card per latch (a re-observed latch returns the same row; a cleared latch
files nothing).
"""
import pytest
from hermes_state import SessionDB
import hermes_state_runtime as rt
from hermes_state_mutation_retirement import delete_in_transaction


def _latched(tmp_path):
    """A store where ``head`` is ``unknown`` in the CURRENT epoch and ``behind`` is queued."""
    db = SessionDB(tmp_path / 'state.db')
    db.create_session('s', source='api_server')
    epoch = rt.begin_runtime_epoch(db, instance_id='boot')
    head = rt.admit_session_input(db, epoch=epoch, principal_id='human', session_id='s',
                                  request_id='dead', payload={'text': 'dead turn'})
    behind = rt.admit_session_input(db, epoch=epoch, principal_id='human', session_id='s',
                                    request_id='behind', payload={'text': 'stranded'})
    claimed = rt.claim_session_input(db, epoch=epoch, session_id='s')
    assert claimed['admission_id'] == head['admission_id']
    # The turn's owner failed to settle it: the row stays unknown at the current epoch.
    db._execute_write(lambda conn: conn.execute(
        "UPDATE session_admissions SET status='unknown',outcome=NULL WHERE admission_id=?",
        (head['admission_id'],)))
    return db, epoch, head, behind


def test_every_unknown_execution_refusal_names_the_row_and_the_clearing_edge(tmp_path):
    db, epoch, head, _ = _latched(tmp_path)
    try:
        # The claim path: seq named, and the edges that clear it.
        with pytest.raises(rt.RuntimeStoreError) as exc:
            rt.claim_session_input(db, epoch=epoch, session_id='s')
        assert exc.value.reason == 'unknown_execution'
        assert f"seq={head['seq']}" in (exc.value.detail or '')
        assert 'cleared_by=settle_session_input|epoch_sweep' in (exc.value.detail or '')

        # The mutation guards and retirement: the same named detail, never a bare reason.
        with pytest.raises(rt.RuntimeStoreError) as exc:
            db._execute_write(lambda conn: delete_in_transaction(db, conn, 's', {}))
        assert exc.value.reason == 'unknown_execution'
        assert f"seq={head['seq']}" in (exc.value.detail or '')
        assert 'cleared_by=' in (exc.value.detail or '')
    finally:
        db.close()


def test_strand_census_counts_the_latch_and_the_alert_files_one_keyed_card(tmp_path):
    db, epoch, head, behind = _latched(tmp_path)
    try:
        census = rt.admission_strand_census(db)
        assert census['epoch'] == epoch
        assert census['read_at'], 'a count with no instant cannot be re-measured'
        assert census['latched_targets'] == 1 and census['stranded'] == 1
        assert [r['seq'] for r in census['targets']['s']['unknown']] == [head['seq']]
        assert [r['seq'] for r in census['targets']['s']['queued']] == [behind['seq']]

        keys, cards = [], {}

        def create(**kw):
            keys.append(kw['idempotency_key'])
            return cards.setdefault(kw['idempotency_key'], f"card-{len(cards) + 1}")

        first = rt.admission_strand_alert(db, create=create, board='platform', assignee='platform-stl')
        assert first['filed'] is True and first['card_id'] == 'card-1'
        assert str(head['seq']) in keys[0] and 's' in keys[0]
        assert 'read_at' in first['body'] and f"`s` | {head['seq']}" in first['body']
        # Re-observed latch: SAME key, so the board returns the same row instead of a second one.
        second = rt.admission_strand_alert(db, create=create)
        assert keys[0] == keys[1] and second['card_id'] == first['card_id'] and len(cards) == 1

        # Cleared latch: nothing to file.
        live = rt.get_session_admission(db, admission_id=head['admission_id'])
        rt.resolve_unknown_session_input(db, epoch=epoch, admission_id=head['admission_id'],
                                         generation=live['generation'])
        cleared = rt.admission_strand_alert(db, create=create)
        assert cleared['card_id'] is None and cleared['stranded'] == 0
        assert len(keys) == 2
    finally:
        db.close()


def test_the_strand_alert_never_raises_on_the_board_account(tmp_path):
    db, epoch, head, _ = _latched(tmp_path)
    try:
        def create(**kw):
            raise RuntimeError('board unreachable')

        lines = []
        result = rt.admission_strand_alert(db, create=create, log_fn=lambda *a, **k: lines.append((a, k)))
        assert result['card_id'] is None and result['stranded'] == 1
        assert result['error'] and 'board unreachable' in result['error']
        assert lines, 'the evaluation must leave one log line either way'
    finally:
        db.close()


def test_a_store_with_no_epoch_or_admission_table_is_an_empty_census(tmp_path):
    db, epoch, head, behind = _latched(tmp_path)
    try:
        # The pre-epoch store shape: the runtime never booted here.
        db._execute_write(lambda conn: conn.execute('DROP TABLE runtime_epoch'))
        census = rt.admission_strand_census(db)
        assert census['epoch'] is None, 'no epoch is a fact about the store, not a crash'
        assert census['read_at']
        assert census['latched_targets'] == 1 and census['stranded'] == 1
        assert [r['seq'] for r in census['targets']['s']['queued']] == [behind['seq']]
        assert rt.admission_strand_key(census).startswith('admission-strand:None:')

        # A store that has not even the admission table is an empty census, not a failure.
        db._execute_write(lambda conn: conn.execute('DROP TABLE session_admissions'))
        empty = rt.admission_strand_census(db)
        assert (empty['latched_targets'], empty['stranded'], empty['targets']) == (0, 0, {})
    finally:
        db.close()
