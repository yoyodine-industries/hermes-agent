"""The deferred state.db scan must honour the deadline knob, not a dead config token.

Residual of the closed-unmerged upstream PR NousResearch/hermes-agent#135550: ``gateway/run.py``
bridges ``gateway_state_db_integrity_deadline_s`` from config.yaml into
``HERMES_STATE_DB_INTEGRITY_DEADLINE_S``, but nothing read it, so the deferred post-connect scan
always ran with the hardcoded ``STATE_DB_INTEGRITY_DEADLINE_S`` and an operator who set the knob
got no effect.

The knob may shorten or lengthen the bound, never remove it: empty, unparsable, non-positive and
non-finite values all fall back to the hardcoded default.
"""
from __future__ import annotations

import pytest

from gateway import run_bootstrap
from gateway.lifecycle_ledger import STATE_DB_INTEGRITY_DEADLINE_S

_ENV = "HERMES_STATE_DB_INTEGRITY_DEADLINE_S"


def test_unset_uses_the_hardcoded_default(monkeypatch):
    monkeypatch.delenv(_ENV, raising=False)
    assert STATE_DB_INTEGRITY_DEADLINE_S == 1800.0
    assert run_bootstrap._state_db_integrity_deadline_s() == 1800.0


def test_bridged_value_is_honoured(monkeypatch):
    monkeypatch.setenv(_ENV, "60")
    assert run_bootstrap._state_db_integrity_deadline_s() == 60.0


@pytest.mark.parametrize("raw", ["0", "-5", "junk", "", "   ", "nan", "inf", "-inf"])
def test_unusable_values_keep_the_bound(monkeypatch, raw):
    monkeypatch.setenv(_ENV, raw)
    assert run_bootstrap._state_db_integrity_deadline_s() == STATE_DB_INTEGRITY_DEADLINE_S


def test_deferred_start_passes_the_configured_deadline(monkeypatch):
    """The reader must actually reach ``run_deferred_integrity_check``, not just exist."""
    captured: dict = {}

    class _FakeThread:
        def start(self) -> None:
            captured["started"] = True

    def _fake_spawn(fn, args=(), kwargs=None, name=None):
        captured.update(fn=fn, args=args, kwargs=kwargs, name=name)
        return _FakeThread()

    import agent.memory_provider as memory_provider

    monkeypatch.setattr(memory_provider, "spawn_context_thread", _fake_spawn)
    monkeypatch.setenv(_ENV, "120")

    evidence = {"unclean_exit": True}
    run_bootstrap._start_deferred_state_db_integrity_check(evidence)

    assert captured["started"] is True
    assert captured["args"] == (evidence,)
    assert captured["kwargs"] == {"deadline_s": 120.0}
    assert captured["name"] == "state-db-integrity-check"
