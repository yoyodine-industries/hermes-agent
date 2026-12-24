"""yoyodine override (overrides/live): an over-window preflight pass that failed TRANSIENTLY
(truncated / timed-out / empty summary) is a DEFER, not proof of incompressibility.

``_fail_closed_on_insufficient_progress`` checked ``compression_blocked_transiently(agent)``,
which is only published when a pass is SKIPPED by the cooldown guard. A pass that RAN and
armed the summary-failure cooldown itself (context_compressor._generate_summary records the
cooldown on truncation/timeout/empty-content failures) left the marker unset, so the turn
ended with the non-retryable "could not bring this session under the model's context window"
error and the provider call was never sent — instead of deferring to the provider the way the
cooldown-blocked path does. The override re-reads the automatic compression gate after the
pass returns and defers when a transient guard is active.
"""

from unittest.mock import MagicMock, patch

import pytest

from agent.turn_context import PreflightCompressionTimedOut, _fail_closed_on_insufficient_progress
from agent.turn_context_compaction import CompactionOutcome, _run_preflight_passes


class _CoolingCompressor:
    """A compressor whose last pass failed transiently and armed the summary-failure cooldown."""

    protect_first_n = 3
    protect_last_n = 3
    threshold_tokens = 65_536
    context_length = 131_072
    summary_target_ratio = 0.5

    def should_compress(self, tokens):
        return tokens >= self.threshold_tokens

    def _automatic_compression_blocked(self, ignore_cooldown=False):
        return not ignore_cooldown

    def _compression_block_reason(self, ignore_cooldown=False):
        return "cooldown:summary_truncated" if not ignore_cooldown else None


def _agent(context_length=131_072, compressor=None):
    compressor = compressor or _CoolingCompressor()
    compressor.context_length = context_length
    agent = MagicMock()
    agent.context_compressor = compressor
    agent.session_id = "s1"
    agent.model = "m"
    agent._compression_blocked_transient = None
    return agent


def test_over_window_fail_closed_defers_when_the_pass_armed_a_transient_cooldown():
    agent = _agent()
    _fail_closed_on_insufficient_progress(agent, 356_113)  # must not raise
    assert agent._compression_blocked_transient == "cooldown:summary_truncated"


def test_over_window_fail_closed_still_raises_without_a_transient_guard():
    class _DeadCompressor:
        context_length = 131_072

        def _automatic_compression_blocked(self, ignore_cooldown=False):
            return False

    agent = _agent(compressor=_DeadCompressor())
    with pytest.raises(PreflightCompressionTimedOut, match="Start a new session with /new"):
        _fail_closed_on_insufficient_progress(agent, 356_113)


def test_preflight_pass_that_arms_cooldown_lets_the_request_through():
    agent = _agent()
    agent.max_compression_attempts = 3
    agent._emit_status = MagicMock()
    agent._compress_context = lambda msgs, system, **kw: (msgs, system)
    out = CompactionOutcome(
        messages=[{"role": "user", "content": "hi"}], active_system_prompt="sys",
        conversation_history=None, current_turn_user_idx=0,
    )
    with patch("agent.turn_context._preflight_request_tokens", return_value=356_113), patch(
        "agent.turn_context_compaction.automatic_compaction_status_message", return_value=""
    ):
        _run_preflight_passes(agent, out, agent.context_compressor, 356_113, "sys", "t")
    assert out.blocked is True
    assert agent._compression_blocked_transient == "cooldown:summary_truncated"
