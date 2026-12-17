"""Bind a provider route onto a live agent in place, and put the primary route back.

``bind_route_entry`` is the fallback chain's swap (client, pool, compressor, reasoning,
extra_body) shared with per-turn routes such as the voice-chat model; ``reinstall_primary_runtime``
is the inverse that ``restore_primary_runtime`` runs once its gates pass.
"""

from __future__ import annotations

import logging
from typing import Any, Dict, NamedTuple, Optional, Tuple

from utils import base_url_host_matches

logger = logging.getLogger(__name__)

_UNSET = object()


def _positive_int(raw: Any) -> Optional[int]:
    """Positive int parser that rejects booleans and mock objects."""
    if isinstance(raw, bool) or raw is None:
        return None
    if not isinstance(raw, (int, float, str)):
        return None
    try:
        val = int(raw)
    except (TypeError, ValueError):
        return None
    return val if val > 0 else None


def _resolve_fallback_max_tokens_cap(
    agent: Any, entry: dict[str, Any], provider: str, model: str, base_url: str,
) -> tuple[Optional[int], Optional[int]]:
    """Return ``(entry_cap, route_cap)`` for a fallback route.

    ``entry_cap`` is the explicit cap on ``entry`` itself (``max_tokens`` / ``max_output_tokens``).
    ``route_cap`` is the tightest positive cap across ``entry``, custom-provider config, and
    catalog capabilities (``models_dev``, offline/cache only).
    """
    entry_caps = [
        c for key in ("max_tokens", "max_output_tokens")
        if (c := _positive_int(entry.get(key))) is not None
    ]
    entry_cap = min(entry_caps) if entry_caps else None

    candidates: list[int] = []
    if entry_cap is not None:
        candidates.append(entry_cap)

    try:
        from hermes_cli.config_providers import get_custom_provider_max_output_tokens
        raw_cp = getattr(agent, "_custom_providers", None)
        cp = raw_cp if isinstance(raw_cp, list) else None
        custom_cap = _positive_int(
            get_custom_provider_max_output_tokens(model=model, base_url=base_url, custom_providers=cp)
        )
        if custom_cap is not None:
            candidates.append(custom_cap)
    except Exception:  # health: allow BLE001 -- cap lookup must never abort a fallback swap
        logger.debug("Could not resolve custom provider output cap for %s/%s", provider, model, exc_info=True)

    try:
        from agent.models_dev import get_model_capabilities
        caps = get_model_capabilities(provider, model, allow_network=False)
        model_cap = _positive_int(getattr(caps, "max_output_tokens", None)) if caps is not None else None
        if model_cap is not None:
            candidates.append(model_cap)
    except Exception:  # health: allow BLE001 -- cap lookup must never abort a fallback swap
        logger.debug("Could not resolve models_dev output cap for %s/%s", provider, model, exc_info=True)

    return entry_cap, (min(candidates) if candidates else None)


def _apply_fallback_max_tokens(
    agent: Any, entry: dict[str, Any], provider: str, model: str, base_url: str,
) -> None:
    """Preserve primary ``max_tokens`` across swaps and clamp to the fallback route's lower cap."""
    agent_dict = getattr(agent, "__dict__", None)
    saved = agent_dict.get("_primary_max_tokens", _UNSET) if isinstance(agent_dict, dict) else _UNSET
    if saved is _UNSET:
        rt = getattr(agent, "_primary_runtime", None)
        if isinstance(rt, dict) and "max_tokens" in rt:
            baseline: Optional[int] = _positive_int(rt.get("max_tokens"))
        else:
            baseline = _positive_int(getattr(agent, "max_tokens", None))
        agent._primary_max_tokens = baseline
    else:
        baseline = _positive_int(saved)

    entry_cap, route_cap = _resolve_fallback_max_tokens_cap(agent, entry, provider, model, base_url)
    if baseline is not None:
        clamped = min(baseline, route_cap) if route_cap is not None else baseline
        agent.max_tokens = clamped
    elif entry_cap is not None:
        agent.max_tokens = entry_cap
    else:
        agent.max_tokens = None


class RouteEntryClient(NamedTuple):
    """What the fallback swap builds for an entry. ``client`` is None when the provider has no
    usable client; ``model`` is normalized for the provider (a MoA entry keeps its preset name)."""

    client: Any
    model: str
    api_mode_explicit: bool
    api_mode: str
    pool_choice: Any = None  # hermes_cli.runtime_provider.PoolChoice: the pool entry whose key the client carries


def resolve_route_entry_client(entry: dict[str, Any], provider: str, model: str, *,
                               raw_codex: bool = True) -> RouteEntryClient:
    """The client :func:`bind_route_entry` binds for ``entry``, shared with ``hermes fallback check
    --live`` so a readiness probe talks to exactly what the swap would. ``raw_codex=False`` returns
    the chat-completions adapter for Codex/Responses providers. A registry API-key provider's key
    comes from its credential pool the way a direct pick takes it; the pool is not touched until the
    caller commits ``pool_choice``."""
    from agent.auxiliary_client import resolve_provider_client
    from agent.chat_completion_helpers import _fallback_api_mode_hint
    from hermes_cli.fallback_config import resolve_entry_api_key
    from hermes_cli.runtime_provider import PoolChoice
    # Pass the entry's base_url/api_key so custom endpoints (Ollama Cloud) resolve instead
    # of falling through to OpenRouter defaults.
    base_url_hint = (entry.get("base_url") or "").strip() or None
    api_key_hint = resolve_entry_api_key(entry)
    api_mode_explicit, api_mode = _fallback_api_mode_hint(entry, provider, base_url_hint)
    # Ollama Cloud: OLLAMA_API_KEY from env when the entry has no key. Host match, not
    # substring — GHSA-76xc-57q6-vm5m.
    if base_url_hint and base_url_host_matches(base_url_hint, "ollama.com") and not api_key_hint:
        from agent.secret_scope import get_secret
        api_key_hint = get_secret("OLLAMA_API_KEY") or None
    choice = PoolChoice(model) if provider != "moa" else None  # MoA keys stay with the preset's own resolution
    client, _resolved_model = resolve_provider_client(
        provider, model=model, raw_codex=raw_codex, explicit_base_url=base_url_hint, explicit_api_key=api_key_hint,
        api_mode=api_mode, pool_choice=choice)
    if client is not None and provider != "moa":
        try:
            from hermes_cli.model_normalize import normalize_model_for_provider
            model = normalize_model_for_provider(model, provider)
        except Exception as norm_err:  # health: allow BLE001 -- a bad catalog entry keeps the raw id
            logger.warning("Could not normalize fallback model %r for provider %r: %s", model, provider, norm_err)
    return RouteEntryClient(client, model, api_mode_explicit, api_mode, choice if client is not None else None)


def bind_route_entry(agent: Any, entry: dict[str, Any], provider: str, model: str, *,
                     commit_pool_choice: bool = True) -> Optional[tuple[str, str]]:
    """Swap ``agent`` onto ``entry`` (a fallback-chain-shaped dict). Returns ``(old_model,
    old_provider)``, or None when the provider has no usable client. Sets ``_fallback_activated``
    so the next turn's ``restore_primary_runtime`` reverts it; raises on a failed swap.
    ``commit_pool_choice=False`` leaves the pool's pick uncounted in ``agent._route_pool_choice``
    for a caller that may still refuse the route (it calls ``.commit()`` once it keeps it)."""
    from agent.chat_completion_helpers import (
        _fallback_api_mode_resolved, _rebind_fallback_credential_pool,
        _reresolve_fallback_reasoning_config, _rescope_fallback_extra_body, _update_fallback_context_compressor,
    )
    # raw_codex=True: the main agent needs direct responses.stream() access for Codex providers.
    route = resolve_route_entry_client(entry, provider, model)
    client, model, api_mode_explicit, api_mode = route.client, route.model, route.api_mode_explicit, route.api_mode
    if client is None:
        return None
    if provider == "moa":
        # A MoA entry means the preset itself, exactly like ``provider: moa`` in config. The client
        # is the preset's aggregator and only proves the preset resolves; bind the facade with the
        # same pins every other MoA build site uses (#112525, #112623).
        base_url, api_mode = "moa://local", "chat_completions"
    else:
        base_url = str(client.base_url)
        from hermes_cli.providers import is_actual_route
        if is_actual_route(provider, base_url):
            api_mode = "chat_completions"
        elif not api_mode_explicit and api_mode == "chat_completions":
            api_mode = _fallback_api_mode_resolved(agent, provider, model, base_url)

    from agent.route_verdicts import reset_route_verdicts, save_primary_route_verdicts
    save_primary_route_verdicts(agent)  # before the swap: stamped with the endpoint that earned them
    old_model, old_provider, old_base_url = agent.model, agent.provider, agent.base_url
    # Remember an explicitly configured key so the pre-request Anthropic refresh does not replace it.
    from hermes_cli.fallback_config import resolve_entry_api_key
    agent._explicit_route_api_key = resolve_entry_api_key(entry) or None
    agent._explicit_route_entry = entry  # its key_env is re-read on refresh, so a rotated key follows
    # Clear the per-config context_length override so the new model's own context window is
    # resolved instead of the previous model's stale value (#22387).
    agent._config_context_length = None
    agent.model, agent.provider, agent.requested_provider = model, provider, provider
    agent.base_url, agent.api_mode = base_url, api_mode
    # reasoning_content echo opt-in travels with the active provider; restore_primary_runtime reverts it.
    agent._reasoning_echo_flag = bool(entry.get("reasoning_echo", False))
    if hasattr(agent, "_transport_cache"):
        agent._transport_cache.clear()
    reset_route_verdicts(agent)
    agent._fallback_activated = True

    choice = agent._route_pool_choice = route.pool_choice
    _rebind_fallback_credential_pool(agent, provider, model, choice.pool if choice is not None else None)
    if provider == "moa":
        from agent.moa_loop import bind_moa_runtime
        bind_moa_runtime(agent, model)
    else:
        from agent.client_lifecycle import _swap_fallback_clients
        _swap_fallback_clients(agent, client, provider, model, base_url, api_mode)

    from agent.agent_runtime_helpers import sync_credential_pool_entry_id
    sync_credential_pool_entry_id(agent)

    agent._use_prompt_caching, agent._use_native_cache_layout = agent._anthropic_prompt_cache_policy(
        provider=provider, base_url=base_url, api_mode=api_mode, model=model)
    agent._ensure_lmstudio_runtime_loaded()  # LM Studio: preload before probing context length
    _apply_fallback_max_tokens(agent, entry, provider, model, base_url)
    _update_fallback_context_compressor(agent)
    _reresolve_fallback_reasoning_config(agent)
    _rescope_fallback_extra_body(agent, old_model, old_provider, old_base_url)
    if commit_pool_choice and choice is not None:
        choice.commit()
    return old_model, old_provider


def reinstall_runtime_snapshot(agent: Any, rt: dict[str, Any]) -> None:
    """Put ``agent`` on the runtime recorded in ``rt`` (a ``_primary_runtime``-shaped snapshot):
    identity, client, caching flags, compressor, reasoning and prompt identity. Credential pool
    and fallback bookkeeping are the caller's. Raises on failure."""
    from agent.agent_runtime_helpers import (
        _apply_primary_runtime_fields, _rebuild_primary_client, _restore_runtime_capabilities,
    )
    _apply_primary_runtime_fields(agent, rt)
    from agent.route_verdicts import reset_route_verdicts
    reset_route_verdicts(agent)
    _restore_runtime_capabilities(agent, rt)
    agent._use_prompt_caching = rt["use_prompt_caching"]
    # Default to native layout for snapshots predating the native-vs-proxy split.
    agent._use_native_cache_layout = rt.get(
        "use_native_cache_layout",
        agent.api_mode == "anthropic_messages" and agent.provider == "anthropic",
    )
    # An operator cache disable (_cache_disabled) must survive snapshot restoration.
    if getattr(agent, "_cache_disabled", False):
        agent._use_prompt_caching = False
        agent._use_native_cache_layout = False
    _rebuild_primary_client(agent, rt, reason="restore_primary")
    agent_dict = getattr(agent, "__dict__", None)
    saved_primary_max = (
        agent_dict.pop("_primary_max_tokens", _UNSET) if isinstance(agent_dict, dict) else _UNSET
    )
    if "max_tokens" in rt:
        agent.max_tokens = rt["max_tokens"]
    elif saved_primary_max is not _UNSET:
        agent.max_tokens = saved_primary_max
    restored_max = _positive_int(getattr(agent, "max_tokens", None))
    agent.context_compressor.update_model(
        model=rt["compressor_model"], context_length=rt["compressor_context_length"],
        base_url=rt["compressor_base_url"], api_key=rt["compressor_api_key"],
        provider=rt["compressor_provider"], api_mode=rt.get("compressor_api_mode", ""),
        max_tokens=restored_max,
    )
    # Same rule as fallback activation: refresh an existing verdict only; never-probed sessions stay lazy.
    if getattr(agent, "_compression_feasibility_checked", False) is True:
        from agent.conversation_compression_feasibility import revalidate_compression_feasibility
        revalidate_compression_feasibility(agent)
    # Older snapshots have no reasoning_config; keep the current value.
    saved_reasoning = rt.get("reasoning_config")
    if saved_reasoning is not None:
        agent.reasoning_config = dict(saved_reasoning)
    # Reset the stale-call circuit breaker: its streak measured the route being left.
    from agent.chat_completion_helpers import _reset_stale_streak, rewrite_prompt_model_identity
    _reset_stale_streak(agent)
    # Undo the identity rewrite so the prompt is byte-identical to the stored copy again
    # (prefix cache match).
    rewrite_prompt_model_identity(agent, rt["model"], rt["provider"])


def reinstall_primary_runtime(
    agent: Any, rt: dict[str, Any], primary_provider: str, primary_model: str, matches_primary,
    load_primary_pool, prefetched_pool=None, prefetched: bool = False,
) -> None:
    """Put ``agent`` back on its ``_primary_runtime`` snapshot ``rt`` and clear the fallback state."""
    from agent.agent_runtime_helpers import _rebind_primary_credential_pool
    reinstall_runtime_snapshot(agent, rt)
    _rebind_primary_credential_pool(
        agent, primary_provider, primary_model, matches_primary, load_primary_pool, prefetched_pool, prefetched
    )
    from agent.route_verdicts import restore_primary_route_verdicts
    restore_primary_route_verdicts(agent, rt)
    agent._explicit_route_api_key = agent._explicit_route_entry = None
    agent._fallback_activated = False
    agent._fallback_index = 0
    agent._rate_limit_backoff_count = 0
