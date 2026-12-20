"""A finite one-shot pass that is lost settles itself, and the settle says so once.

Measured 2026-11-21 on the live host: every ``unknown`` admission (16 rows across 5 stores) was a
seat-diddler pass admitted as ``{"finite": true, "text": ...}`` under the person's own principal,
with no ``unattended`` key. ``is_unattended`` therefore answered "attended" for the whole
population, so the release edge that exists for exactly this class skipped every row and each
session's FIFO stayed paused until an operator noticed. The marker that is always present is
``finite``; requiring a caller to remember a second flag made the edge unreachable.

The cases below pin the class (and its boundary: a person's ordinary turn still pauses), and pin
the settle's receipt - the resolution id the census prints, which makes a double-run visible as
the SAME id rather than a second decision.

Real ``SessionStore`` SQLite through the persistence interface; no store monkeypatching.
"""
import json
import sqlite3

import pytest

from gateway.config import GatewayConfig
from gateway.session import SessionStore
from gateway.session_unattended_unknown import (is_unattended, settle_recovered_unattended)
from persistence.conversation.sessions import NewSession
from persistence.core.errors import AuthorityRefusal
from persistence_assembly import store_location

PERSON = 'uid:502'


def _store(tmp_path, monkeypatch):
    monkeypatch.setenv('HERMES_HOME', str(tmp_path))
    store = SessionStore(tmp_path / 'sessions', GatewayConfig())
    persistence = store.persistence
    assert persistence is not None
    persistence.sessions.create(NewSession(session_id='s', source='gateway'))
    return persistence


def _admit(persistence, epoch, *, finite, text='pass'):
    payload = {'text': text}
    if finite:
        payload['finite'] = True
    row, _created = persistence.admissions.admit(
        epoch=epoch, principal_id=PERSON, session_id='s',
        request_id='req-%s' % text, payload=payload)
    return row


def _lose_across_restart(persistence, epoch, admission_id):
    """The shape a lost turn leaves across an owner restart: claimed, then the next owner epoch
    fences it ``unknown`` through the real boot recovery before any FIFO is scheduled."""
    persistence.admissions.claim(epoch=epoch, session_id='s')
    rotated = persistence.runtime.begin_epoch(instance_id='owner-2')
    assert persistence.admissions.recover(epoch=rotated) == 1
    assert persistence.admissions.get(admission_id=admission_id).status == 'unknown'
    return rotated


def _resolution(persistence, admission_id):
    with sqlite3.connect(store_location(persistence.scope)) as conn:
        row = conn.execute('SELECT value FROM state_meta WHERE key=?',
                           ('session_input.resolution.v1.%s' % admission_id,)).fetchone()
    return row[0] if row else None


def test_a_finite_pass_is_unattended_even_without_the_second_flag():
    assert is_unattended({'principal_id': PERSON, 'payload': {'finite': True, 'text': 'x'}}) is True


def test_a_persons_ordinary_turn_is_still_attended():
    """The boundary: widening must not auto-interrupt a message somebody is waiting on."""
    assert is_unattended({'principal_id': PERSON, 'payload': {'text': 'x'}}) is False
    assert is_unattended({'principal_id': PERSON, 'payload': {'finite': False, 'text': 'x'}}) is False


def test_the_release_edge_settles_a_lost_finite_pass_and_records_one_resolution(tmp_path, monkeypatch):
    persistence = _store(tmp_path, monkeypatch)
    epoch = persistence.runtime.begin_epoch(instance_id='owner-1')
    row = _admit(persistence, epoch, finite=True)
    rotated = _lose_across_restart(persistence, epoch, row.admission_id)

    assert settle_recovered_unattended(persistence, rotated) == 1
    settled = persistence.admissions.get(admission_id=row.admission_id)
    assert (settled.status, settled.outcome) == ('terminal', 'interrupted')
    receipt = _resolution(persistence, row.admission_id)
    record = json.loads(receipt)
    assert record['edge'] == 'boot' and record['seq'] == row.seq and record['resolution_id']
    # idempotent: nothing left to settle, and the receipt is ONE id, not a second decision
    assert settle_recovered_unattended(persistence, rotated) == 0
    assert _resolution(persistence, row.admission_id) == receipt


def test_a_lost_persons_turn_still_pauses_the_claim_and_the_refusal_names_the_row(tmp_path, monkeypatch):
    persistence = _store(tmp_path, monkeypatch)
    epoch = persistence.runtime.begin_epoch(instance_id='owner-1')
    row = _admit(persistence, epoch, finite=False, text='mine')
    rotated = _lose_across_restart(persistence, epoch, row.admission_id)

    assert settle_recovered_unattended(persistence, rotated) == 0  # a person's row is not ours to settle
    with pytest.raises(AuthorityRefusal) as caught:
        persistence.admissions.claim(epoch=rotated, session_id='s')
    assert caught.value.reason == 'unknown_execution'
    assert caught.value.field == 'admission_id'
    assert row.admission_id in caught.value.detail
    assert 'seq=%d cleared_by=none' % row.seq in caught.value.detail
