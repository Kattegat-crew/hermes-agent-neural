"""Unit tests for Model-Driven Routing (Option 2: Native Self-Escalation) and KV-Cache Stability."""

import logging
from types import SimpleNamespace

import agent.tool_guardrails as tg
from agent.tool_guardrails import apply_dynamic_turn_tiering, should_decouple_tools_for_turn


def test_no_keyword_classifiers_in_tool_guardrails():
    """Verify static regex/keyword classifiers are removed in favor of native model reasoning."""
    assert not hasattr(tg, "_L3_COMPLEXITY_PATTERNS")
    assert not hasattr(tg, "classify_turn_complexity")
    assert not hasattr(tg, "classify_turn_intent")
    assert not hasattr(tg, "check_runtime_execution_guardrails")


def test_should_decouple_tools_for_turn_always_preserves_kv_cache():
    """Verify tool schemas are never decoupled mid-session or on Turn 1 so KV-cache stays intact."""
    for content in (
        "Hola Roshi!",
        "Prueba de velocidad de respuesta",
        "El balance de ventas de ayer no cuadra con Stripe",
        "Diseña la arquitectura SDD para la migración multi-agente",
    ):
        messages = [{"role": "user", "content": content}]
        assert should_decouple_tools_for_turn(messages, tool_turns=0) is False
        assert should_decouple_tools_for_turn(messages, tool_turns=1) is False
        assert should_decouple_tools_for_turn(messages, tool_turns=2) is False


def test_request_assembly_does_not_rewrite_model_for_provider_name_or_failover():
    """Request assembly must preserve the complete route selected by fallback binding."""
    client = object()
    capabilities = object()
    agent = SimpleNamespace(
        model="deepseek-v4-flash",
        provider="custom:nan-builders",
        requested_provider="NaN-Builders",
        reasoning_config={"enabled": True, "effort": "medium"},
        _dynamic_tiering_cfg={
            "fallback_go_model": "mimo-v2.6-flash",
        },
        _fallback_activated=False,
        _session_model_pinned=False,
        is_cron=False,
        _delegate_depth=0,
        client=client,
        runtime_capabilities=capabilities,
    )

    # Normal operation: model never swaps on short or long messages (preserves KV-cache)
    for text in (
        "Hola!",
        "El balance de ayer no cuadra",
        "Realiza una auditoría de arquitectura y causa raíz del sistema",
    ):
        res = apply_dynamic_turn_tiering(agent, [{"role": "user", "content": text}], tool_turns=0)
        assert res is None
        assert agent.model == "deepseek-v4-flash"
        assert agent.provider == "custom:nan-builders"
        assert agent.reasoning_config["effort"] == "medium"

    # Provider naming alone is not evidence that the model should be changed.
    agent.provider = "custom:opencode-go"
    agent.requested_provider = "OpenCode-Go"
    agent.model = "openai/gpt-4.1-mini"
    res_opencode_without_fallback = apply_dynamic_turn_tiering(
        agent,
        [{"role": "user", "content": "Revisa el servicio systemd"}],
        tool_turns=0,
    )
    assert res_opencode_without_fallback is None
    assert agent.model == "openai/gpt-4.1-mini"

    # Even an actual fallback has already bound its own provider/model/client tuple.
    # Late request assembly must preserve that selected model, not substitute Mimo.
    agent._fallback_activated = True
    agent.model = "arbitrary-provider/selected-fallback-model"
    res_active_fallback = apply_dynamic_turn_tiering(
        agent,
        [{"role": "user", "content": "Revisa el servicio systemd"}],
        tool_turns=0,
    )
    assert res_active_fallback is None
    assert agent.model == "arbitrary-provider/selected-fallback-model"
    assert agent.provider == "custom:opencode-go"
    assert agent.client is client
    assert agent.runtime_capabilities is capabilities


def test_real_request_assembly_preserves_bound_fallback_model(monkeypatch):
    """The production assembly path must leave the fallback binder's route untouched."""
    import agent.turn_request_assembly as assembly
    import agent.conversation_loop as loop
    import agent.anthropic_thinking_replay as thinking_replay
    import agent.context_compressor as compressor
    import agent.image_eviction_policy as eviction
    import agent.turn_context as turn_context

    monkeypatch.setattr(
        assembly,
        "build_api_messages",
        lambda *args, **kwargs: ([{"role": "user", "content": "hello"}], ""),
    )
    monkeypatch.setattr(loop, "_apply_context_engine_selection", lambda agent, api, *args, **kwargs: api)
    monkeypatch.setattr(loop, "_canonicalize_api_tool_calls", lambda messages: None)
    monkeypatch.setattr(
        loop, "_midturn_request_pressure_tokens", lambda agent, messages, system, approx: approx
    )
    monkeypatch.setattr(loop, "_pressure_with_real_floor", lambda context_compressor, value: value)
    monkeypatch.setattr(thinking_replay, "apply_rejected_thinking_suppression", lambda agent, messages: None)
    monkeypatch.setattr(compressor, "evict_stale_outbound_tool_images", lambda messages, ids: 0)
    monkeypatch.setattr(eviction, "outbound_retired_image_ids", lambda agent: set())
    monkeypatch.setattr(
        turn_context, "_agent_stale_thinking_on_wire", lambda agent: False
    )
    monkeypatch.setattr(assembly, "anchored_context_tokens", lambda messages, anchor: None)

    agent = SimpleNamespace(
        api_mode="chat_completions",
        provider="custom:opencode-go",
        requested_provider="OpenCode-Go",
        model="arbitrary-provider/selected-fallback-model",
        base_url="https://example.invalid/v1",
        prefill_messages=[],
        _sanitize_api_messages=lambda messages: messages,
        _emit_warning=lambda message: None,
        _drop_thinking_only_and_merge_users=lambda messages, **kwargs: messages,
        tools=[],
        _use_prompt_caching=False,
        _usage_anchor=None,
        context_compressor=SimpleNamespace(),
        api_call_count=1,
    )
    agent._fallback_activated = True

    assembly.assemble_api_request(
        agent,
        messages=[{"role": "user", "content": "hello"}],
        current_turn_user_idx=0,
        _ext_prefetch_cache="",
        _plugin_user_context="",
        moa_config=None,
        active_system_prompt="",
        original_user_message="hello",
        pending_moa_prepared_request=None,
        request_logger=logging.getLogger("test-turn-intent-triage"),
    )

    assert agent.model == "arbitrary-provider/selected-fallback-model"
