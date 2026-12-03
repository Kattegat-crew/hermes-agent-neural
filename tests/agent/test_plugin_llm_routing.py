from types import SimpleNamespace
import asyncio

import pytest

from agent.plugin_llm import PluginLlm, PluginLlmTrustError, _TrustPolicy
from agent.turn_route_binding import (
    TurnRouteBindingError,
    TurnRouteContext,
    bind_turn_route,
    current_turn_route,
)
from hermes_cli.route_policy import Route


def _response(text="triage result"):
    return SimpleNamespace(
        choices=[SimpleNamespace(message=SimpleNamespace(content=text))],
        usage=SimpleNamespace(prompt_tokens=3, completion_tokens=2),
    )


def _policy(monkeypatch):
    monkeypatch.setattr("agent.plugin_llm._resolve_task_ownership", lambda _: (frozenset(), frozenset({"cognitive_triage"})))
    return _TrustPolicy(plugin_id="pre-lector-cognitivo", allow_task_override=True)


def _route(dispatch):
    return TurnRouteContext(
        route=Route("custom:primary", "primary-model", "https://api.example.test/v1", "openai", "pool-primary"),
        epoch="1:7",
        dispatch=dispatch,
    )


def test_cognitive_triage_uses_host_bound_route_and_returns_plugin_result(monkeypatch):
    calls = []

    def dispatch(**kwargs):
        calls.append(kwargs)
        return "custom:primary", "primary-model", _response()

    llm = PluginLlm(plugin_id="pre-lector-cognitivo", policy_loader=lambda _: _policy(monkeypatch))
    route = _route(dispatch)
    with bind_turn_route(route):
        result = llm.complete([{"role": "user", "content": "private input"}], task="cognitive_triage")

    assert result.text == "triage result"
    assert result.provider == "custom:primary"
    assert result.model == "primary-model"
    assert len(calls) == 1
    assert calls[0]["model"] == "primary-model"
    assert calls[0]["messages"][0]["content"] == "private input"
    assert calls[0]["route_metadata"] == {
        "provider": "custom:primary",
        "model": "primary-model",
        "base_url": "https://api.example.test/v1",
        "protocol": "openai",
        "epoch": "1:7",
        "account_pool_id": "pool-primary",
    }
    assert current_turn_route() is None


def test_cognitive_triage_fails_closed_without_bound_route(monkeypatch):
    llm = PluginLlm(plugin_id="pre-lector-cognitivo", policy_loader=lambda _: _policy(monkeypatch))

    with pytest.raises(TurnRouteBindingError, match="turn_route_unavailable"):
        llm.complete([{"role": "user", "content": "input"}], task="cognitive_triage")


def test_cognitive_triage_rejects_plugin_route_overrides_even_when_trusted(monkeypatch):
    monkeypatch.setattr("agent.plugin_llm._resolve_task_ownership", lambda _: (frozenset(), frozenset({"cognitive_triage"})))
    called = []
    llm = PluginLlm(
        plugin_id="pre-lector-cognitivo",
        policy_loader=lambda _: _TrustPolicy(
            plugin_id="pre-lector-cognitivo",
            allow_task_override=True,
            allow_provider_override=True,
            allow_model_override=True,
            allowed_providers=frozenset({"custom:primary"}),
            allowed_models=frozenset({"primary-model"}),
        ),
    )
    route = _route(lambda **kwargs: called.append(kwargs))

    with bind_turn_route(route), pytest.raises(PluginLlmTrustError, match="route override"):
        llm.complete(
            [{"role": "user", "content": "input"}],
            provider="custom:primary",
            task="cognitive_triage",
        )

    assert called == []


def test_cognitive_triage_rejects_agent_override_even_when_trusted(monkeypatch):
    monkeypatch.setattr("agent.plugin_llm._resolve_task_ownership", lambda _: (frozenset(), frozenset({"cognitive_triage"})))
    llm = PluginLlm(
        plugin_id="pre-lector-cognitivo",
        policy_loader=lambda _: _TrustPolicy(
            plugin_id="pre-lector-cognitivo", allow_task_override=True, allow_agent_id_override=True,
        ),
    )

    with bind_turn_route(_route(lambda **kwargs: pytest.fail("route dispatch must not run"))), pytest.raises(
        PluginLlmTrustError, match="route override"
    ):
        llm.complete([{"role": "user", "content": "input"}], agent_id="other", task="cognitive_triage")


def test_route_scope_is_restored_after_dispatch_exception(monkeypatch):
    route = _route(lambda **kwargs: (_ for _ in ()).throw(RuntimeError("synthetic failure")))
    llm = PluginLlm(plugin_id="pre-lector-cognitivo", policy_loader=lambda _: _policy(monkeypatch))

    with pytest.raises(RuntimeError, match="synthetic failure"):
        with bind_turn_route(route):
            llm.complete([{"role": "user", "content": "input"}], task="cognitive_triage")

    assert current_turn_route() is None


def test_gateway_turn_scope_uses_only_the_exact_primary_client(monkeypatch):
    from gateway.run_turn_runner import _turn_route_binding

    wire_calls = []

    class Completions:
        def create(self, **kwargs):
            wire_calls.append(kwargs)
            return _response("host response")

    client = SimpleNamespace(
        base_url="https://api.example.test/v1/",
        chat=SimpleNamespace(completions=Completions()),
    )
    agent = SimpleNamespace(
        provider="custom:primary",
        model="primary-model",
        base_url="https://api.example.test/v1",
        api_mode="chat_completions",
        _credential_pool="pool-primary",
        _ensure_primary_openai_client=lambda *, reason: client,
    )
    route = _route(lambda **kwargs: None)
    turn_route = {"route_context": route, "runtime": {"credential_pool": "pool-primary"}}
    llm = PluginLlm(plugin_id="pre-lector-cognitivo", policy_loader=lambda _: _policy(monkeypatch))

    with _turn_route_binding(turn_route, agent):
        result = llm.complete([{"role": "user", "content": "private input"}], task="cognitive_triage")

    assert result.text == "host response"
    assert wire_calls == [{
        "model": "primary-model",
        "messages": [{"role": "user", "content": "private input"}],
        "stream": False,
    }]
    assert current_turn_route() is None


def test_pre_llm_call_hook_uses_gateway_bound_host_route(monkeypatch):
    from agent.turn_context import _collect_pre_llm_call_context
    from gateway.run_turn_runner import _turn_route_binding

    monkeypatch.setattr("agent.plugin_llm._resolve_task_ownership", lambda _: (frozenset(), frozenset({"cognitive_triage"})))
    wire_calls = []

    class Completions:
        def create(self, **kwargs):
            wire_calls.append(kwargs)
            return _response("authorized route")

    client = SimpleNamespace(
        base_url="https://api.example.test/v1",
        chat=SimpleNamespace(completions=Completions()),
    )
    agent = SimpleNamespace(
        _persist_disabled=False, session_id="s1", model="primary-model", platform="discord",
        _parent_session_id=None, _user_id=None, provider="custom:primary",
        base_url="https://api.example.test/v1", api_mode="chat_completions", _credential_pool="pool-primary",
        _ensure_primary_openai_client=lambda *, reason: client,
    )
    route = _route(lambda **kwargs: None)
    turn_route = {"route_context": route, "runtime": {"credential_pool": "pool-primary"}}
    llm = PluginLlm(plugin_id="pre-lector-cognitivo", policy_loader=lambda _: _TrustPolicy(
        plugin_id="pre-lector-cognitivo", allow_task_override=True,
    ))

    def invoke(hook_name, **kwargs):
        assert hook_name == "pre_llm_call"
        result = llm.complete([{"role": "user", "content": kwargs["user_message"]}], task="cognitive_triage")
        return [{"context": result.text}]

    monkeypatch.setattr("hermes_cli.lifecycle.invoke_hook", invoke)
    with _turn_route_binding(turn_route, agent):
        context = _collect_pre_llm_call_context(
            agent, effective_task_id="task", turn_id="turn", original_user_message="triage input",
            messages=[{"role": "user", "content": "triage input"}], conversation_history=None,
        )

    assert context == "authorized route"
    assert wire_calls[0]["model"] == "primary-model"
    assert wire_calls[0]["stream"] is False
    assert current_turn_route() is None


def test_gateway_turn_scope_refuses_pool_mismatch_without_dispatch(monkeypatch):
    from gateway.run_turn_runner import _turn_route_binding

    called = []
    client = SimpleNamespace(
        base_url="https://api.example.test/v1",
        chat=SimpleNamespace(completions=SimpleNamespace(create=lambda **kwargs: called.append(kwargs))),
    )
    agent = SimpleNamespace(
        provider="custom:primary", model="primary-model", base_url="https://api.example.test/v1",
        api_mode="chat_completions", _credential_pool="pool-other",
        _ensure_primary_openai_client=lambda *, reason: client,
    )
    route = _route(lambda **kwargs: None)
    turn_route = {"route_context": route, "runtime": {"credential_pool": "pool-primary"}}
    llm = PluginLlm(plugin_id="pre-lector-cognitivo", policy_loader=lambda _: _policy(monkeypatch))

    with _turn_route_binding(turn_route, agent), pytest.raises(TurnRouteBindingError, match="runtime_mismatch"):
        llm.complete([{"role": "user", "content": "input"}], task="cognitive_triage")

    assert called == []
    assert current_turn_route() is None


def test_async_route_bindings_are_isolated_between_concurrent_turns(monkeypatch):
    import agent.plugin_llm as plugin_llm

    monkeypatch.setattr(plugin_llm, "_resolve_task_ownership", lambda _: (frozenset(), frozenset({"cognitive_triage"})))
    seen = []

    def make_llm(provider):
        route = TurnRouteContext(
            route=Route(provider, f"{provider}-model", "https://api.example.test/v1", "openai", "pool-primary"),
            epoch="1:7",
            dispatch=lambda **kwargs: (provider, f"{provider}-model", _response(provider)),
        )
        return route, PluginLlm(
            plugin_id="pre-lector-cognitivo",
            policy_loader=lambda _: _TrustPolicy(plugin_id="pre-lector-cognitivo", allow_task_override=True),
        )

    async def invoke(provider):
        route, llm = make_llm(provider)
        with bind_turn_route(route):
            result = await llm.acomplete([{"role": "user", "content": provider}], task="cognitive_triage")
        seen.append((provider, result.provider, result.text, current_turn_route()))

    async def run_both():
        await asyncio.gather(invoke("provider-a"), invoke("provider-b"))

    asyncio.run(run_both())
    assert sorted(seen) == sorted([
        ("provider-a", "provider-a", "provider-a", None),
        ("provider-b", "provider-b", "provider-b", None),
    ])
