"""Account-level refusals a provider profile hook classifies (the official google plugin's
``classify_api_error``: the Google AI Ultra monthly-allowance 429 and the 402/403
plan-not-eligible refusal) arrive as ``retryable=False, should_fallback=False``, so a depleted
seat ended the turn instead of using its configured fallback chain.

The fallback chain is the operator's recovery ACROSS providers and the built-in pipeline already
marks its own billing/rate-limit verdicts fallback-bearing, so the classifier keeps the hook's
non-retryable / no-rotation detail and sets ``should_fallback=True`` for those account-level
refusals. A hook's opt-out on a deterministic failure (nothing another provider can fix) and the
ordinary retryable RPM 429 are untouched.
"""

import dataclasses
from unittest.mock import MagicMock, patch

import pytest

import providers
from agent.error_classifier import FailoverReason, classify_api_error
from run_agent import AIAgent

# Assembled at runtime so no credential-shaped literal sits in source (scanner guard).
_TEST_KEY = "test-" + "key-12345678"

_ALLOWANCE_MSG = (
    "You've reached your monthly Google AI Ultra allowance in third-party apps. "
    "Use a Gemini API key or wait for it to reset."
)


class _QuotaError(RuntimeError):
    status_code = 429


ALLOWANCE = {
    "reason": "rate_limit", "retryable": False, "should_rotate_credential": False,
    "should_fallback": False,
    "error_context": {"google_error_kind": "allowance_limit", "pool": "google_ai_ultra_monthly"},
}
PLAN_NOT_ELIGIBLE = {
    "reason": "billing", "retryable": False, "should_rotate_credential": False,
    "should_fallback": False, "error_context": {"google_error_kind": "not_entitled"},
}
MALFORMED_TOOL_ARGS = {"reason": "format_error", "retryable": False, "should_fallback": False}
ORDINARY_RPM = {"reason": "rate_limit", "retryable": True, "should_fallback": False}


def _hooked_profile(real, verdict):
    return dataclasses.replace(real("custom"), classify_api_error=lambda error, **_: verdict)


def _classify(verdict):
    real = providers.get_provider_profile
    hooked = _hooked_profile(real, verdict)
    with patch("providers.get_provider_profile", side_effect=lambda name, *a, **k: hooked):
        return classify_api_error(_QuotaError(_ALLOWANCE_MSG), provider="custom", model="gemini-4-neon")


def test_allowance_429_keeps_no_retry_no_rotation_and_requests_fallback():
    classified = _classify(ALLOWANCE)
    assert classified.reason == FailoverReason.rate_limit
    assert classified.retryable is False
    assert classified.should_rotate_credential is False
    assert classified.should_fallback is True
    # The hook's veto flag is what stopped the eager fallback: it must be gone now.
    assert not classified.error_context.get("hook_declines_fallback")
    assert classified.error_context.get("hook_declines_rotation") is True
    assert classified.error_context.get("google_error_kind") == "allowance_limit"


def test_plan_not_eligible_requests_fallback():
    classified = _classify(PLAN_NOT_ELIGIBLE)
    assert classified.reason == FailoverReason.billing
    assert classified.retryable is False
    assert classified.should_fallback is True
    assert not classified.error_context.get("hook_declines_fallback")


def test_hook_opt_out_still_vetoes_deterministic_failures():
    classified = _classify(MALFORMED_TOOL_ARGS)
    assert classified.reason == FailoverReason.format_error
    assert classified.should_fallback is False
    assert classified.error_context.get("hook_declines_fallback") is True


def test_ordinary_retryable_rate_limit_is_not_promoted():
    classified = _classify(ORDINARY_RPM)
    assert classified.reason == FailoverReason.rate_limit
    assert classified.retryable is True
    assert classified.should_fallback is False


def _make_agent():
    with (
        patch("tools.schemas.get_tool_definitions", return_value=[]),
        patch("tools.schemas.check_toolset_requirements", return_value={}),
        patch("agent.process_bootstrap.OpenAI"),
        patch("agent.context_compressor.get_model_context_length", return_value=200_000),
    ):
        agent = AIAgent(
            api_key=_TEST_KEY, base_url="https://my-llm.example.com/v1", provider="custom",
            quiet_mode=True, skip_context_files=True, skip_memory=True,
            fallback_model={"provider": "custom", "model": "deepseek-flash", "base_url": "https://paid.example.com/v1"},
        )
        agent.client = MagicMock()
        return agent


@pytest.mark.parametrize("verdict, falls_back", [
    (ALLOWANCE, True),
    (PLAN_NOT_ELIGIBLE, True),
    (MALFORMED_TOOL_ARGS, False),
])
def test_turn_walks_the_fallback_chain_on_an_account_refusal(verdict, falls_back):
    agent = _make_agent()
    real = providers.get_provider_profile
    hooked = _hooked_profile(real, verdict)
    with (
        patch("providers.get_provider_profile",
              side_effect=lambda name, *a, **k: hooked if name == "custom" else real(name, *a, **k)),
        patch.object(agent, "_interruptible_api_call", side_effect=_QuotaError(_ALLOWANCE_MSG)),
        patch.object(agent, "_try_activate_fallback", return_value=False) as activate,
        patch.object(agent, "_persist_session"),
        patch.object(agent, "_save_trajectory"),
        patch.object(agent, "_cleanup_task_resources"),
    ):
        result = agent.run_conversation("hello")
    assert activate.called is falls_back
    assert result.get("completed") is not True
