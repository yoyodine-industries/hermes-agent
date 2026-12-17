"""Tests for fallback max_tokens clamping in route_binding.py and primary restore (t-885aae8c73).

Verifies:
- bind_route_entry() preserves the primary max_tokens baseline across single and multi-hop swaps.
- Clamps agent.max_tokens when the fallback entry, custom provider config, or resolved model
  capability cap (models_dev) is lower than primary max_tokens.
- Never inflates agent.max_tokens when the fallback cap is higher than primary max_tokens.
- reinstall_runtime_snapshot() / restore_primary_runtime() restores the saved primary max_tokens
  (both for snapshots carrying "max_tokens" and legacy snapshots predating the key).
- Syncs clamped/restored max_tokens into context_compressor.update_model().
"""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from agent.models_dev import ModelCapabilities
from agent.primary_runtime_snapshot import _build_primary_runtime_snapshot, _snapshot_primary_runtime
from agent.route_binding import RouteEntryClient, bind_route_entry, reinstall_runtime_snapshot


def _make_agent(max_tokens: int | None = 65536, custom_providers=None):
    agent = MagicMock()
    agent.model = "gemini-4-neon"
    agent.provider = "google-ai-ultra"
    agent.requested_provider = "google-ai-ultra"
    agent.base_url = "https://generativelanguage.googleapis.com/v1beta/openai"
    agent.api_mode = "chat_completions"
    agent.api_key = "primary-key"
    agent.max_tokens = max_tokens
    agent.request_overrides = {}
    agent.runtime_capabilities = {}
    agent.reasoning_config = {"enabled": True, "effort": "medium"}
    agent._reasoning_echo_flag = False
    agent._client_kwargs = {"base_url": agent.base_url, "api_key": "primary-key"}
    agent._use_prompt_caching = False
    agent._use_native_cache_layout = False
    agent._cache_disabled = False
    agent._compression_feasibility_checked = False
    agent._fallback_activated = False
    agent._fallback_index = 0
    agent._fallback_chain = []
    agent._fallback_model = None
    agent._transport_cache = {}
    agent._config_context_length = None
    agent._rate_limited_until = 0
    agent._custom_providers = list(custom_providers or [])
    agent._anthropic_prompt_cache_policy = MagicMock(return_value=(False, False))
    agent._create_openai_client = MagicMock(return_value=MagicMock())
    agent._ensure_lmstudio_runtime_loaded = MagicMock()
    cc = MagicMock()
    cc.model = agent.model
    cc.base_url = agent.base_url
    cc.api_key = agent.api_key
    cc.provider = agent.provider
    cc.api_mode = agent.api_mode
    cc.context_length = 262144
    cc.threshold_tokens = 176947
    cc.max_tokens = max_tokens
    agent.context_compressor = cc
    _snapshot_primary_runtime(agent)
    return agent


def _bind(agent, entry, provider, model, *, base_url="http://127.0.0.1:7777/v1",
          caps: ModelCapabilities | None = None):
    fake_client = SimpleNamespace(base_url=base_url, api_key="fb-key")
    route = RouteEntryClient(fake_client, model, True, "chat_completions", None)
    with (
        patch("agent.route_binding.resolve_route_entry_client", return_value=route),
        patch("agent.models_dev.get_model_capabilities", return_value=caps),
        patch("agent.chat_completion_helpers._rebind_fallback_credential_pool"),
        patch("agent.chat_completion_helpers._reresolve_fallback_reasoning_config"),
        patch("agent.chat_completion_helpers._rescope_fallback_extra_body"),
        patch("agent.client_lifecycle._swap_fallback_clients"),
        patch("agent.agent_runtime_helpers.sync_credential_pool_entry_id"),
        patch("agent.model_metadata.get_model_context_length", return_value=131072),
    ):
        return bind_route_entry(agent, entry, provider, model)


class TestRouteBindingMaxTokensClamp:
    def test_explicit_entry_max_tokens_clamps_and_restore_primary_recovers(self):
        from agent.agent_runtime_helpers import restore_primary_runtime

        agent = _make_agent(max_tokens=65536)
        assert agent._primary_runtime["max_tokens"] == 65536

        entry = {"provider": "custom:yoyodine", "model": "yaan-main", "max_tokens": 8192}
        _bind(agent, entry, "custom:yoyodine", "yaan-main")

        assert agent.max_tokens == 8192
        assert agent.context_compressor.update_model.call_args.kwargs.get("max_tokens") == 8192

        assert restore_primary_runtime(agent) is True
        assert agent.max_tokens == 65536
        assert agent.context_compressor.update_model.call_args.kwargs.get("max_tokens") == 65536

    def test_resolved_model_capability_cap_clamps_without_entry_override(self):
        from agent.agent_runtime_helpers import restore_primary_runtime

        agent = _make_agent(max_tokens=65536)
        caps = ModelCapabilities(
            supports_tools=True, supports_vision=False, supports_reasoning=True,
            context_window=131072, max_output_tokens=8192,
        )

        entry = {"provider": "deepseek", "model": "deepseek-flash"}
        _bind(agent, entry, "deepseek", "deepseek-flash",
              base_url="https://api.deepseek.com/v1", caps=caps)

        assert agent.max_tokens == 8192

        assert restore_primary_runtime(agent) is True
        assert agent.max_tokens == 65536

    def test_custom_provider_config_cap_clamps_and_restores(self):
        from agent.agent_runtime_helpers import restore_primary_runtime

        custom_providers = [{
            "name": "yoyodine",
            "base_url": "http://127.0.0.1:7777/v1",
            "models": {
                "yaan-main": {"context_length": 131072, "max_output_tokens": 8192},
            },
        }]
        agent = _make_agent(max_tokens=65536, custom_providers=custom_providers)

        entry = {"provider": "custom:yoyodine", "model": "yaan-main", "base_url": "http://127.0.0.1:7777/v1"}
        _bind(agent, entry, "custom:yoyodine", "yaan-main",
              base_url="http://127.0.0.1:7777/v1", caps=None)

        assert agent.max_tokens == 8192

        assert restore_primary_runtime(agent) is True
        assert agent.max_tokens == 65536

    def test_higher_fallback_cap_does_not_inflate_primary_max_tokens(self):
        agent = _make_agent(max_tokens=4096)
        caps = ModelCapabilities(
            supports_tools=True, supports_vision=False, supports_reasoning=False,
            context_window=262144, max_output_tokens=32768,
        )

        entry = {"provider": "deepseek", "model": "deepseek-flash", "max_tokens": 16384}
        _bind(agent, entry, "deepseek", "deepseek-flash",
              base_url="https://api.deepseek.com/v1", caps=caps)

        assert agent.max_tokens == 4096

    def test_multi_hop_fallback_clamps_against_primary_baseline_not_prior_hop(self):
        from agent.agent_runtime_helpers import restore_primary_runtime

        agent = _make_agent(max_tokens=65536)

        # Hop 1: tight cap (8192)
        _bind(agent, {"provider": "custom:yoyodine", "model": "yaan-main", "max_tokens": 8192},
              "custom:yoyodine", "yaan-main")
        assert agent.max_tokens == 8192

        # Hop 2: wider cap (32768) — must clamp against primary 65536, not Hop 1's 8192
        _bind(agent, {"provider": "deepseek", "model": "deepseek-flash", "max_tokens": 32768},
              "deepseek", "deepseek-flash", base_url="https://api.deepseek.com/v1")
        assert agent.max_tokens == 32768

        # Hop 3: no cap — returns to primary baseline 65536
        _bind(agent, {"provider": "gemini", "model": "gemini-4-hydrogen"},
              "gemini", "gemini-4-hydrogen",
              base_url="https://generativelanguage.googleapis.com/v1beta/openai", caps=None)
        assert agent.max_tokens == 65536

        assert restore_primary_runtime(agent) is True
        assert agent.max_tokens == 65536

    def test_legacy_snapshot_without_max_tokens_key_still_restores_primary_baseline(self):
        agent = _make_agent(max_tokens=65536)
        agent._primary_runtime.pop("max_tokens", None)

        _bind(agent, {"provider": "custom:yoyodine", "model": "yaan-main", "max_tokens": 8192},
              "custom:yoyodine", "yaan-main")
        assert agent.max_tokens == 8192

        reinstall_runtime_snapshot(agent, agent._primary_runtime)
        assert agent.max_tokens == 65536

    def test_primary_max_tokens_none_honours_explicit_entry_cap_and_restores_none(self):
        from agent.agent_runtime_helpers import restore_primary_runtime

        agent = _make_agent(max_tokens=None)
        assert agent._primary_runtime["max_tokens"] is None

        # Without explicit entry cap, stays None even when catalog has a cap.
        caps = ModelCapabilities(
            supports_tools=True, supports_vision=False, supports_reasoning=False,
            context_window=131072, max_output_tokens=8192,
        )
        _bind(agent, {"provider": "deepseek", "model": "deepseek-flash"},
              "deepseek", "deepseek-flash", base_url="https://api.deepseek.com/v1", caps=caps)
        assert agent.max_tokens is None

        # With explicit entry cap, applies entry cap and restores None on primary restore.
        _bind(agent, {"provider": "custom:yoyodine", "model": "yaan-main", "max_tokens": 8192},
              "custom:yoyodine", "yaan-main")
        assert agent.max_tokens == 8192

        assert restore_primary_runtime(agent) is True
        assert agent.max_tokens is None

    def test_build_primary_runtime_snapshot_captures_max_tokens(self):
        agent = _make_agent(max_tokens=30000)
        rt = _build_primary_runtime_snapshot(agent, "chat_completions")
        assert rt["max_tokens"] == 30000

        agent.max_tokens = 8192
        reinstall_runtime_snapshot(agent, rt)
        assert agent.max_tokens == 30000
