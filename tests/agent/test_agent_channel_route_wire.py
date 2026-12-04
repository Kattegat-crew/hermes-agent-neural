"""C06 — core request-wire conformance for agent/channel model routing.

One fake-transport harness (no network, no real credentials, synthetic ``*.example.invalid``
endpoints and ``pool-*`` labels only) that captures the exact
``client.chat.completions.create(**kwargs)`` the production seams put on the wire — main and
auxiliary, stream and non-stream, cold and warm — and cross-checks them against the C01–C05
contracts: catalog resolution (:mod:`agent.route_resolution`), runtime/credential binding
(:func:`gateway.run_turn_prepare.apply_route_policy_to_runtime` and the injected-policy turn
entry), the host dispatcher (:func:`gateway.run_turn_runner._turn_route_binding`), the Pre-Lector
aux path (:meth:`agent.plugin_llm.PluginLlm.complete`), the eligibility planner/store
(:mod:`agent.route_failover`), and the content-free trace (:mod:`agent.route_trace`).

Bounded main-loop scope (per the C06 task): the full ``run_conversation`` loop needs a complete
``AIAgent`` with tools/session state, so the main wire is driven through the real per-request
seams the loop uses — :func:`agent.turn_api_call.perform_api_call` (the streaming decision) on
top of :func:`agent.chat_completion_helpers.interruptible_api_call` /
``interruptible_streaming_api_call`` — asserting the runtime/client identity, the bound model,
the stream flag, and the matching C05 trace event. The profile-wide matrix remains Fleet F08.
"""

from __future__ import annotations

import json
import logging
import socket
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from agent.error_classifier import ClassifiedError, FailoverReason
from agent.plugin_llm import PluginLlm, _TrustPolicy
from agent.route_failover import (
    PoolExclusionStore,
    RetryAction,
    classify_route_outcome,
    plan_retry,
    policy_bound_candidate_excluded,
    record_definitive_budget_exclusion,
)
from agent.route_resolution import (
    RouteSelectionError,
    create_route_selection,
    resolve_effective_route,
)
from agent.route_trace import EVENT_KEYS, TRACE_LOGGER_NAME
from agent.turn_route_binding import (
    TurnRouteBindingError,
    TurnRouteContext,
    bind_turn_route,
    current_turn_route,
)
from gateway.run_turn_prepare import (
    GatewayTurnPrepareMixin,
    apply_route_policy_to_runtime,
)
from gateway.run_turn_runner import _turn_route_binding
from gateway.session_state import SessionState
from hermes_cli.route_policy import Route, RouteCatalog

# ── synthetic identity vocabulary (never a real host, pool, or credential) ──

PROVIDER = "custom:wire"
MODEL = "wire-route-model"
ENDPOINT = "https://api.wire.example.invalid/v1"
POOL = "pool-wire"
ALT_PROVIDER = "custom:wire-alt"
ALT_MODEL = "wire-alt-model"
ALT_ENDPOINT = "https://api.alt.example.invalid/v1"
ALT_POOL = "pool-alt"

LEGACY_PROVIDER = "custom:legacy"
LEGACY_ENDPOINT = "https://api.legacy.example.invalid/v1"
LEGACY_POOL = "pool-legacy"

# Sentinels that must never appear on a wire capture or in a trace event.
SENTINEL_KEY = "SENTINEL-API-KEY-9f3a"
SENTINEL_RESPONSE = "SENTINEL-RESPONSE-BODY"
SENTINEL_USER_ID = "SENTINEL-USER-ID-77"
SENTINEL_ERROR = "SENTINEL-RAW-PROVIDER-ERROR"
# The only content payload the wire is allowed to carry.
PROMPT_SENTINEL = "SENTINEL-PROMPT-TEXT"

SYSTEM_MESSAGES = [
    {"role": "system", "content": "Stable cached system prompt."},
    {"role": "user", "content": f"{PROMPT_SENTINEL} what is the triage verdict?"},
]


def _route(provider=PROVIDER, model=MODEL, endpoint=ENDPOINT, pool=POOL, protocol="openai"):
    return Route(provider, model, endpoint, protocol, pool)


def _policy(epoch=7):
    routes = {
        "fleet": _route(model="fleet-model"),
        "profile": _route(model="profile-model"),
        "channel": _route(model=MODEL),
        "selected": _route(model="selected-model"),
        "alt": _route(provider=ALT_PROVIDER, model=ALT_MODEL, endpoint=ALT_ENDPOINT, pool=ALT_POOL),
    }
    return SimpleNamespace(
        schema_version=1,
        policy_epoch=epoch,
        mode="compatibility",
        failover_enabled=True,
        catalog=RouteCatalog(routes, permitted_alternatives={"channel": ("alt",)}),
        account_pools=(POOL, ALT_POOL),
        fleet_default="fleet",
        profiles={"ragnar": "profile"},
        channels={"ragnar": {"discord": {"42": "channel"}}},
        permitted_alternatives={},
        auxiliary_default="inherit_primary",
        auxiliary_exceptions={},
    )


def _chat_response(text=SENTINEL_RESPONSE):
    return SimpleNamespace(
        choices=[SimpleNamespace(
            message=SimpleNamespace(content=text, tool_calls=None), finish_reason="stop")],
        usage=SimpleNamespace(prompt_tokens=3, completion_tokens=2),
        model=MODEL,
    )


def _stream_chunks(text="streamed answer"):
    halves = [text[: len(text) // 2], text[len(text) // 2:]] if len(text) > 2 else [text]
    for part in halves:
        yield SimpleNamespace(
            choices=[SimpleNamespace(delta=SimpleNamespace(
                content=part, tool_calls=None, reasoning_content=None, reasoning=None,
                refusal=None), finish_reason=None)],
            model=MODEL, id=None, usage=None)
    yield SimpleNamespace(
        choices=[SimpleNamespace(delta=SimpleNamespace(
            content="", tool_calls=None, reasoning_content=None, reasoning=None, refusal=None),
            finish_reason="stop")],
        model=MODEL, id=None, usage=None)


class _RecordingCompletions:
    """The fake transport: records every ``chat.completions.create(**kwargs)`` verbatim."""

    def __init__(self):
        self.calls = []

    def create(self, **kwargs):
        self.calls.append(kwargs)
        if kwargs.get("stream"):
            return _stream_chunks()
        return _chat_response()


def _fake_client(base_url=ENDPOINT):
    recorder = _RecordingCompletions()
    return SimpleNamespace(base_url=base_url, chat=SimpleNamespace(completions=recorder)), recorder


def _main_agent(client, *, disable_streaming, credential_pool=POOL, provider=PROVIDER,
                model=MODEL, base_url=ENDPOINT):
    """Agent surface wired exactly as the conversation loop reads it, so the real
    ``perform_api_call`` → ``interruptible_*_api_call`` path reaches the fake transport."""
    import agent.chat_completion_helpers as cch

    agent = MagicMock()
    agent.api_mode = "chat_completions"
    agent.provider = provider
    agent.model = model
    agent.base_url = base_url
    agent.session_id = SENTINEL_USER_ID
    agent.platform = "discord"
    agent.is_subagent = False
    agent._interrupt_requested = False
    agent._fallback_index = 0
    agent._pending_redirect = False
    agent._pending_redirect_lock = None
    agent._model_request_active = None
    agent._has_pending_redirect = lambda: False
    agent._has_stream_consumers = lambda: True
    agent._disable_streaming = disable_streaming
    agent._stream_options_unsupported = False
    agent.client = client
    agent._credential_pool = credential_pool
    agent._ensure_primary_openai_client = lambda *, reason: client
    agent._create_request_openai_client = lambda *, reason, api_kwargs=None: client
    agent._compute_non_stream_stale_timeout = lambda api_kwargs: 5.0
    agent._compute_stream_stale_timeout = lambda api_kwargs: 5.0
    agent._interruptible_api_call = lambda api_kwargs: cch.interruptible_api_call(agent, api_kwargs)
    agent._interruptible_streaming_api_call = (
        lambda api_kwargs, on_first_delta=None: cch.interruptible_streaming_api_call(
            agent, api_kwargs, on_first_delta=on_first_delta))
    return agent


def _issue_main(agent, api_kwargs):
    """Drive the real per-request seam (the loop's streaming decision + dispatch)."""
    from agent.turn_api_call import perform_api_call

    verdict = perform_api_call(
        agent, api_kwargs=api_kwargs, _original_api_kwargs=dict(api_kwargs),
        _llm_middleware_trace=[], _moa_prepared_request=None,
        _retry=SimpleNamespace(restart_with_redirected_messages=False), thinking_spinner=None,
        retry_count=0, api_call_count=1, api_request_id="req-1", effective_task_id="task-1",
        turn_id="turn-1", interrupted=False,
    )
    assert verdict.action == "fallthrough", verdict
    return verdict


def _triage_llm():
    return PluginLlm(plugin_id="pre-lector-cognitivo", policy_loader=lambda _: _TrustPolicy(
        plugin_id="pre-lector-cognitivo", allow_task_override=True))


def _turn_route(context, credential_pool):
    return {"route_context": context, "runtime": {"credential_pool": credential_pool}}


def _classified(reason=FailoverReason.billing, status=402, context=None) -> ClassifiedError:
    return ClassifiedError(
        reason=reason, status_code=status, provider=PROVIDER, model=MODEL,
        message=SENTINEL_ERROR, error_context=dict(context or {}),
    )


def test_selected_prelector_aux_route_uses_native_auxiliary_dispatch(monkeypatch):
    """A configured triage route must bypass the legacy main-route bridge."""
    import agent.auxiliary_client as auxiliary_client
    import agent.auxiliary_task_config as auxiliary_task_config

    selected = {"provider": ALT_PROVIDER, "model": ALT_MODEL, "base_url": ALT_ENDPOINT}
    monkeypatch.setattr(auxiliary_task_config, "_get_auxiliary_task_config", lambda task: selected)
    import agent.plugin_llm as plugin_llm
    monkeypatch.setattr(plugin_llm, "_resolve_task_ownership",
                        lambda _: (frozenset({"cognitive_triage"}), frozenset()))
    calls = []

    def fake_call_llm(**kwargs):
        calls.append(kwargs)
        kwargs["route_info"].update(provider=ALT_PROVIDER, model=ALT_MODEL)
        return SimpleNamespace(text='{"route":"DIRECT_REPLY"}')

    monkeypatch.setattr(auxiliary_client, "call_llm", fake_call_llm)
    primary_dispatches = []
    primary_context = TurnRouteContext(_route(model="main-model"), "main-epoch",
                                       dispatch=lambda **kwargs: primary_dispatches.append(kwargs))
    plugin = _triage_llm()
    result = None

    with bind_turn_route(primary_context):
        result = plugin.complete([{"role": "user", "content": PROMPT_SENTINEL}], task="cognitive_triage")

    assert result.provider == ALT_PROVIDER and result.model == ALT_MODEL
    assert len(calls) == 1
    assert calls[0]["task"] == "cognitive_triage"
    assert primary_dispatches == []


@pytest.fixture
def home(tmp_path, monkeypatch):
    hermes_home = tmp_path / ".hermes"
    hermes_home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(hermes_home))
    return hermes_home


@pytest.fixture
def traces(caplog):
    caplog.set_level(logging.INFO, logger=TRACE_LOGGER_NAME)
    return caplog


def _trace_events(caplog):
    return [json.loads(r.getMessage()) for r in caplog.records if r.name == TRACE_LOGGER_NAME]


# ── 1. cold/warm resolution ──────────────────────────────────────────────

def test_cold_and_warm_resolution_are_identical_and_stateless():
    policy = _policy()
    cold = resolve_effective_route(policy, profile_id="ragnar", adapter_id="discord", channel_id="42")
    warm = resolve_effective_route(policy, profile_id="ragnar", adapter_id="discord", channel_id="42")

    assert (cold.route_ref, cold.route, cold.epoch, cold.fingerprint, cold.source) == (
        warm.route_ref, warm.route, warm.epoch, warm.fingerprint, warm.source)
    assert cold.route.model == MODEL and cold.route.account_pool_id == POOL


def test_policy_epoch_change_and_removed_route_produce_fresh_typed_results():
    policy = _policy()
    selection = create_route_selection(
        policy, "selected", profile_id="ragnar", adapter_id="discord", channel_id="42",
        conversation_session_id="conversation-a", actor="user",
    )
    first = resolve_effective_route(
        policy, profile_id="ragnar", adapter_id="discord", channel_id="42",
        conversation_session_id="conversation-a", selection=selection,
    )
    assert first.source == "session" and first.route_ref == "selected"

    # An authorized policy revision invalidates the cached choice: fresh epoch, no stale route.
    policy.policy_epoch = 8
    revised = resolve_effective_route(
        policy, profile_id="ragnar", adapter_id="discord", channel_id="42",
        conversation_session_id="conversation-a", selection=selection,
    )
    assert revised.epoch == "8" and first.epoch == "7"
    assert revised.route_ref == "channel" and revised.selection_invalidated is True

    # A removed selection route is a typed invalidation, never a silent pin.
    policy.policy_epoch = 7
    policy.catalog = RouteCatalog({ref: route for ref, route in policy.catalog.routes.items()
                                   if ref != "selected"})
    removed = resolve_effective_route(
        policy, profile_id="ragnar", adapter_id="discord", channel_id="42",
        conversation_session_id="conversation-a", selection=selection,
    )
    assert removed.route_ref == "channel" and removed.selection_invalidated is True

    # A removed effective channel route fails closed with a typed code, never a guessed one.
    policy.catalog = RouteCatalog({ref: route for ref, route in policy.catalog.routes.items()
                                   if ref != "channel"})
    with pytest.raises(RouteSelectionError, match="invalid_route_policy_reference"):
        resolve_effective_route(
            policy, profile_id="ragnar", adapter_id="discord", channel_id="42",
            conversation_session_id="conversation-a",
        )


def test_resolution_precedence_and_session_scope_isolation():
    policy = _policy()
    selection = create_route_selection(
        policy, "selected", profile_id="ragnar", adapter_id="discord", channel_id="42",
        conversation_session_id="conversation-a", actor="user",
    )
    session = resolve_effective_route(
        policy, profile_id="ragnar", adapter_id="discord", channel_id="42",
        conversation_session_id="conversation-a", selection=selection)
    channel = resolve_effective_route(
        policy, profile_id="ragnar", adapter_id="discord", channel_id="42",
        conversation_session_id="conversation-b", selection=selection)
    profile = resolve_effective_route(policy, profile_id="ragnar", adapter_id="slack", channel_id="9")
    fleet = resolve_effective_route(policy, profile_id="roshi", adapter_id="discord", channel_id="42")

    assert [r.route_ref for r in (session, channel, profile, fleet)] == [
        "selected", "channel", "profile", "fleet"]
    assert [r.source for r in (session, channel, profile, fleet)] == [
        "session", "channel", "profile", "fleet"]
    assert channel.selection_invalidated is True  # another conversation's choice never pins


# ── 2. main runtime identity ─────────────────────────────────────────────

def test_runtime_binding_carries_the_exact_route_identity_tuple():
    effective = resolve_effective_route(
        _policy(), profile_id="ragnar", adapter_id="discord", channel_id="42")
    runtime = {"provider": PROVIDER, "base_url": ENDPOINT, "api_mode": "chat_completions",
               "api_key": SENTINEL_KEY, "credential_pool": POOL}

    model, bound = apply_route_policy_to_runtime("legacy-model", runtime, effective)

    assert model == MODEL
    assert (bound["provider"], bound["base_url"], bound["api_mode"], bound["credential_pool"]) == (
        effective.route.provider, effective.route.base_url,
        "chat_completions", effective.route.account_pool_id)


def test_different_provider_resolves_its_own_credentials_without_copying_the_current_key(monkeypatch):
    import gateway.run as gateway_run

    effective = resolve_effective_route(
        _policy(), profile_id="ragnar", adapter_id="discord", channel_id="42")
    target = {"provider": PROVIDER, "requested_provider": PROVIDER, "base_url": ENDPOINT,
              "api_mode": "chat_completions", "api_key": "wire-own-key", "credential_pool": POOL}
    seen = []

    def resolve(provider, *, target_model=None):
        seen.append((provider, target_model))
        return dict(target)

    monkeypatch.setattr(gateway_run, "_resolve_runtime_agent_kwargs_for_provider", resolve)
    model, bound = apply_route_policy_to_runtime(
        "legacy-model",
        {"provider": LEGACY_PROVIDER, "base_url": LEGACY_ENDPOINT, "api_mode": "chat_completions",
         "api_key": SENTINEL_KEY, "credential_pool": LEGACY_POOL},
        effective,
    )

    assert seen == [(PROVIDER, MODEL)]
    assert model == MODEL
    assert bound["api_key"] == "wire-own-key"
    assert SENTINEL_KEY not in json.dumps({k: str(v) for k, v in bound.items()})
    assert bound["credential_pool"] == POOL


def test_unattested_target_identity_and_unavailable_credentials_fail_closed(monkeypatch):
    import gateway.run as gateway_run

    effective = resolve_effective_route(
        _policy(), profile_id="ragnar", adapter_id="discord", channel_id="42")
    legacy = {"provider": LEGACY_PROVIDER, "base_url": LEGACY_ENDPOINT,
              "api_mode": "chat_completions", "api_key": SENTINEL_KEY, "credential_pool": LEGACY_POOL}

    def unavailable(provider, *, target_model=None):
        raise RuntimeError("synthetic credential store failure")

    monkeypatch.setattr(gateway_run, "_resolve_runtime_agent_kwargs_for_provider", unavailable)
    with pytest.raises(RouteSelectionError, match="route_target_credential_unavailable"):
        apply_route_policy_to_runtime("legacy-model", dict(legacy), effective)

    # A resolver that hands back a different endpoint than the route names is unattested:
    # the route must never ride another host's credentials.
    def mismatched(provider, *, target_model=None):
        return {"provider": PROVIDER, "base_url": "https://elsewhere.example.invalid/v1",
                "api_mode": "chat_completions", "api_key": "other-key", "credential_pool": POOL}

    monkeypatch.setattr(gateway_run, "_resolve_runtime_agent_kwargs_for_provider", mismatched)
    with pytest.raises(RouteSelectionError, match="route_target_identity_unattested"):
        apply_route_policy_to_runtime("legacy-model", dict(legacy), effective)

    # An unbound pool is refused even when provider/endpoint/protocol all matched.
    with pytest.raises(RouteSelectionError, match="route_account_pool_unbound"):
        apply_route_policy_to_runtime(
            "legacy-model", {"provider": PROVIDER, "base_url": ENDPOINT,
                             "api_mode": "chat_completions", "api_key": SENTINEL_KEY},
            effective)


class _WireRunner(GatewayTurnPrepareMixin):
    """Minimal gateway surface: the injected-policy turn entry reads exactly these."""

    def __init__(self, policy=None):
        self._agent_route_policy = policy
        self.config = None
        self._sessions = {"session-a": SessionState()}

    def _resolve_session_key_or_none(self, source, session_key):
        return session_key

    def _rehydrate_session_model_override(self, session_key):
        return None

    def _peek_session_state(self, session_key):
        return self._sessions.get(session_key)

    def _session_state(self, session_key):
        return self._sessions.setdefault(session_key, SessionState())


def _injected_policy_runner(monkeypatch, policy, *, target_runtime):
    import gateway.run as gateway_run
    import gateway.session_identity as session_identity
    import gateway.session_policy as session_policy

    monkeypatch.setattr(gateway_run, "_resolve_gateway_model", lambda config: "legacy-model")
    monkeypatch.setattr(gateway_run, "_resolve_runtime_agent_kwargs", lambda: {
        "provider": LEGACY_PROVIDER, "base_url": LEGACY_ENDPOINT, "api_mode": "chat_completions",
        "api_key": SENTINEL_KEY, "credential_pool": LEGACY_POOL,
    })
    monkeypatch.setattr(gateway_run, "_resolve_runtime_agent_kwargs_for_provider",
                        lambda provider, *, target_model=None: dict(target_runtime))
    monkeypatch.setattr(session_policy, "policy_for_source", lambda runner, source: None)
    monkeypatch.setattr(session_identity, "identity_of",
                        lambda source: SimpleNamespace(runtime_profile="ragnar"))
    return _WireRunner(policy)


def test_injected_policy_binds_target_identity_and_serves_the_wire(monkeypatch, traces):
    """Source-to-wire for the injected-policy entry: resolve → bind → dispatch on the fake client.

    ``_resolve_turn_agent_config``'s stale-context re-validation is exercised by the companion
    below; here the turn-route dict is assembled the way that method does so the wire conformance
    of the bound identity is verified end to end.
    """
    policy = _policy()
    monkeypatch.setattr("agent.plugin_llm._resolve_task_ownership",
                        lambda _: (frozenset(), frozenset({"cognitive_triage"})))
    runner = _injected_policy_runner(monkeypatch, policy, target_runtime={
        "provider": PROVIDER, "requested_provider": PROVIDER, "base_url": ENDPOINT,
        "api_mode": "chat_completions", "api_key": "wire-own-key", "credential_pool": POOL,
    })
    source = SimpleNamespace(profile="ragnar", platform="discord", chat_id="42")

    model, runtime = runner._resolve_session_agent_runtime(
        source=source, session_key="session-a", conversation_session_id="conversation-a")
    context = runtime.pop("_agent_route_context")
    assert context.metadata() == {
        "provider": PROVIDER, "model": MODEL, "base_url": ENDPOINT,
        "protocol": "openai", "epoch": "7", "account_pool_id": POOL}
    assert runtime["api_key"] == "wire-own-key"  # the legacy key never rode along
    turn_route = {
        "model": model,
        "runtime": {k: runtime.get(k) for k in (
            "api_key", "base_url", "provider", "requested_provider", "api_mode", "command",
            "args", "credential_pool", "max_tokens", "capabilities")},
        "route_context": context,
    }
    client, recorder = _fake_client(ENDPOINT)
    agent = _main_agent(client, disable_streaming=False, credential_pool=POOL)

    with _turn_route_binding(turn_route, agent):
        bound = current_turn_route()
        assert bound is not None
        _triage_llm().complete([dict(m) for m in SYSTEM_MESSAGES], task="cognitive_triage")
        _issue_main(agent, {"model": bound.route.model,
                            "messages": [dict(m) for m in SYSTEM_MESSAGES], "tools": []})

    assert turn_route["model"] == MODEL
    assert turn_route["runtime"]["base_url"] == ENDPOINT
    assert turn_route["runtime"]["api_mode"] == "chat_completions"
    assert turn_route["runtime"]["credential_pool"] == POOL
    assert [c["model"] for c in recorder.calls] == [MODEL, MODEL]
    assert recorder.calls[0]["stream"] is False
    main_selected = [e for e in _trace_events(traces) if e["request_kind"] == "main"][0]
    assert (main_selected["provider"], main_selected["model"], main_selected["endpoint"],
            main_selected["protocol"], main_selected["route_epoch"]) == (
        PROVIDER, MODEL, ENDPOINT, "openai", "7")


def test_gateway_turn_entry_lifts_bound_context_into_the_turn_route(monkeypatch):
    """The real per-turn entry must carry the bound context into ``_turn_route_binding``."""
    policy = _policy()
    runner = _injected_policy_runner(monkeypatch, policy, target_runtime={
        "provider": PROVIDER, "requested_provider": PROVIDER, "base_url": ENDPOINT,
        "api_mode": "chat_completions", "api_key": "wire-own-key", "credential_pool": POOL,
    })
    source = SimpleNamespace(profile="ragnar", platform="discord", chat_id="42")

    model, runtime = runner._resolve_session_agent_runtime(
        source=source, session_key="session-a", conversation_session_id="conversation-a")
    turn_route = runner._resolve_turn_agent_config("hello", model, runtime)

    assert turn_route["route_context"] is not None
    assert turn_route["route_context"].route.model == MODEL
    assert "_agent_route_context" not in turn_route["runtime"]


# ── 3. auxiliary wire ─────────────────────────────────────────────────────

def _bound_aux_turn(monkeypatch, *, context=None, credential_pool=POOL, agent_pool=None):
    monkeypatch.setattr("agent.plugin_llm._resolve_task_ownership",
                        lambda _: (frozenset(), frozenset({"cognitive_triage"})))
    client, recorder = _fake_client(ENDPOINT)
    route_context = context or TurnRouteContext(
        _route(), "7", profile_id="ragnar", adapter_id="discord", channel_id="42")
    agent = _main_agent(client, disable_streaming=False,
                        credential_pool=agent_pool if agent_pool is not None else credential_pool)
    turn_route = _turn_route(route_context, credential_pool)
    return client, recorder, agent, turn_route, route_context


def test_aux_triage_wire_is_bound_model_original_messages_non_stream(monkeypatch):
    _, recorder, agent, turn_route, context = _bound_aux_turn(monkeypatch)
    messages = [dict(m) for m in SYSTEM_MESSAGES]
    snapshot = json.dumps(messages, sort_keys=True)

    with _turn_route_binding(turn_route, agent):
        result = _triage_llm().complete(messages, task="cognitive_triage")

    assert (result.provider, result.model) == (PROVIDER, MODEL)
    assert len(recorder.calls) == 1
    call = recorder.calls[0]
    assert call["model"] == context.route.model
    assert call["messages"] == messages
    assert call["stream"] is False
    assert json.dumps(messages, sort_keys=True) == snapshot  # no prompt mutation
    assert "route_metadata" not in call  # host metadata never reaches the provider payload


def test_aux_wire_carries_no_route_identity_inside_the_messages(monkeypatch):
    _, recorder, agent, turn_route, context = _bound_aux_turn(monkeypatch)
    messages = [{"role": "system", "content": "System prompt."},
                {"role": "user", "content": "Plain user question."}]

    with _turn_route_binding(turn_route, agent):
        _triage_llm().complete(messages, task="cognitive_triage")

    wire_messages = json.dumps(recorder.calls[0]["messages"], sort_keys=True)
    for identity in (context.route.provider, context.route.model, context.route.base_url, POOL, "7"):
        assert identity not in wire_messages


def test_aux_fails_closed_when_the_bound_runtime_identity_drifts(monkeypatch):
    # A stale agent (different model) must never receive the route's dispatch.
    _, recorder, agent, turn_route, _ = _bound_aux_turn(monkeypatch, agent_pool=LEGACY_POOL)
    with _turn_route_binding(turn_route, agent), pytest.raises(TurnRouteBindingError,
                                                              match="runtime_mismatch"):
        _triage_llm().complete([dict(m) for m in SYSTEM_MESSAGES], task="cognitive_triage")
    assert recorder.calls == []


# ── 4. main stream / non-stream ───────────────────────────────────────────

@pytest.mark.parametrize("disable_streaming,expected_stream", [(False, True), (True, None)],
                         ids=["stream", "non-stream"])
def test_main_wire_uses_bound_model_primary_client_and_matching_stream_flag(
        disable_streaming, expected_stream, traces):
    context = TurnRouteContext(_route(), "7", profile_id="ragnar", adapter_id="discord",
                               channel_id="42")
    client, recorder = _fake_client(ENDPOINT)
    agent = _main_agent(client, disable_streaming=disable_streaming)
    turn_route = _turn_route(context, POOL)
    api_kwargs = {"model": context.route.model, "messages": [dict(m) for m in SYSTEM_MESSAGES],
                  "tools": []}

    with _turn_route_binding(turn_route, agent):
        _issue_main(agent, api_kwargs)

    assert len(recorder.calls) == 1
    call = recorder.calls[0]
    assert call["model"] == MODEL
    assert call.get("stream") == expected_stream
    assert call["messages"] == SYSTEM_MESSAGES  # byte-identical payload, same primary client
    events = _trace_events(traces)
    main_events = [e for e in events if e["request_kind"] == "main"]
    assert [e["stream"] for e in main_events] == [not disable_streaming]


def test_main_and_aux_share_the_same_immutable_route_and_client(monkeypatch, traces):
    _, recorder, agent, turn_route, context = _bound_aux_turn(monkeypatch)
    api_kwargs = {"model": context.route.model, "messages": [dict(m) for m in SYSTEM_MESSAGES],
                  "tools": []}

    with _turn_route_binding(turn_route, agent):
        _issue_main(agent, api_kwargs)
        _triage_llm().complete([dict(m) for m in SYSTEM_MESSAGES], task="cognitive_triage")

    assert [c["model"] for c in recorder.calls] == [MODEL, MODEL]
    assert recorder.calls[0].get("stream") is True   # agent streams
    assert recorder.calls[1]["stream"] is False      # Pre-Lector triage never streams
    assert current_turn_route() is None
    events = _trace_events(traces)
    assert [e["request_kind"] for e in events] == ["main", "aux"]
    assert len({e["turn_id"] for e in events}) == 1  # one opaque correlation per turn


# ── 5. isolation ──────────────────────────────────────────────────────────

def test_per_turn_bindings_are_isolated_and_restored(monkeypatch):
    monkeypatch.setattr("agent.plugin_llm._resolve_task_ownership",
                        lambda _: (frozenset(), frozenset({"cognitive_triage"})))
    client_a, recorder_a = _fake_client(ENDPOINT)
    client_b, recorder_b = _fake_client(ALT_ENDPOINT)
    context_a = TurnRouteContext(_route(), "7", profile_id="ragnar", channel_id="42")
    context_b = TurnRouteContext(_route(provider=ALT_PROVIDER, model=ALT_MODEL,
                                        endpoint=ALT_ENDPOINT, pool=ALT_POOL), "7",
                                 profile_id="roshi", channel_id="9")
    llm = _triage_llm()

    agent_a = _main_agent(client_a, disable_streaming=False)
    with _turn_route_binding(_turn_route(context_a, POOL), agent_a):
        assert current_turn_route().route.model == MODEL
        llm.complete([dict(m) for m in SYSTEM_MESSAGES], task="cognitive_triage")
    assert current_turn_route() is None

    agent_b = _main_agent(client_b, disable_streaming=False, provider=ALT_PROVIDER,
                          model=ALT_MODEL, base_url=ALT_ENDPOINT, credential_pool=ALT_POOL)
    with _turn_route_binding(_turn_route(context_b, ALT_POOL), agent_b):
        assert current_turn_route().route.model == ALT_MODEL
        llm.complete([dict(m) for m in SYSTEM_MESSAGES], task="cognitive_triage")
    assert current_turn_route() is None

    assert [c["model"] for c in recorder_a.calls] == [MODEL]
    assert [c["model"] for c in recorder_b.calls] == [ALT_MODEL]


def test_nested_bindings_restore_the_outer_route_scope():
    outer = TurnRouteContext(_route(), "7", profile_id="ragnar", channel_id="42")
    inner = TurnRouteContext(_route(model="inner-model"), "8", profile_id="roshi", channel_id="9")

    with bind_turn_route(outer):
        assert current_turn_route() is outer
        with bind_turn_route(inner):
            assert current_turn_route() is inner
            assert current_turn_route().profile_id == "roshi"
        assert current_turn_route() is outer
        assert current_turn_route().profile_id == "ragnar"
    assert current_turn_route() is None


def test_unbound_turn_restores_no_route_and_fails_closed(monkeypatch):
    monkeypatch.setattr("agent.plugin_llm._resolve_task_ownership",
                        lambda _: (frozenset(), frozenset({"cognitive_triage"})))
    assert current_turn_route() is None
    with pytest.raises(TurnRouteBindingError, match="turn_route_unavailable"):
        _triage_llm().complete([dict(m) for m in SYSTEM_MESSAGES], task="cognitive_triage")
    assert current_turn_route() is None


# ── 6. same-pool exclusion / failback / restart ──────────────────────────

def test_definitive_budget_excludes_exact_pool_skips_same_pool_and_survives_restart(home):
    context = TurnRouteContext(_route(), "7", profile_id="ragnar", channel_id="42")
    _, recorder = _fake_client(ENDPOINT)
    alt_client, alt_recorder = _fake_client(ALT_ENDPOINT)
    alt_agent = _main_agent(alt_client, disable_streaming=True, provider=ALT_PROVIDER,
                            model=ALT_MODEL, base_url=ALT_ENDPOINT, credential_pool=ALT_POOL)

    with bind_turn_route(context):
        assert record_definitive_budget_exclusion(
            _classified(FailoverReason.rate_limit, 429, {"quota_exhausted": True})) is True

    store = PoolExclusionStore()
    assert store.is_excluded(POOL, "7") is True
    # A brand-new store (process restart) rehydrates: restart alone never resurrects the pool.
    assert PoolExclusionStore().is_excluded(POOL, "7") is True

    # Same-pool alternatives are skipped regardless of provider/model labels; the known
    # different pool is the only eligible switch target.
    plan = plan_retry(
        outcome=classify_route_outcome(_classified(FailoverReason.billing, 402)),
        failed_route=_route(), failed_route_ref="channel",
        permitted_alternatives=(
            ("same-pool", _route(provider="custom:masking", model="masked-model", pool=POOL)),
            ("alt", _route(provider=ALT_PROVIDER, model=ALT_MODEL, endpoint=ALT_ENDPOINT,
                           pool=ALT_POOL)),
        ),
        excluded_pool_ids=store.excluded_pools("7"),
    )
    assert plan.action is RetryAction.SWITCH_ROUTE and plan.route_ref == "alt"

    with bind_turn_route(context):
        assert policy_bound_candidate_excluded(
            {"provider": "custom:masking", "model": "masked-model", "account_pool_id": POOL}) is True
        assert policy_bound_candidate_excluded(
            {"provider": ALT_PROVIDER, "model": ALT_MODEL, "account_pool_id": ALT_POOL}) is False

    # The excluded pool's client never sees another request; the failover target serves it.
    alt_context = TurnRouteContext(_route(provider=ALT_PROVIDER, model=ALT_MODEL,
                                          endpoint=ALT_ENDPOINT, pool=ALT_POOL), "7")
    with _turn_route_binding(_turn_route(alt_context, ALT_POOL), alt_agent):
        _issue_main(alt_agent, {"model": ALT_MODEL, "messages": [dict(m) for m in SYSTEM_MESSAGES],
                                "tools": []})
    assert recorder.calls == []
    assert [c["model"] for c in alt_recorder.calls] == [ALT_MODEL]


def test_epoch_failback_restores_eligibility(home):
    PoolExclusionStore().record(POOL, "7")
    exhausted = TurnRouteContext(_route(provider=ALT_PROVIDER, model=ALT_MODEL,
                                        endpoint=ALT_ENDPOINT, pool=ALT_POOL), "7")
    with bind_turn_route(exhausted):
        # Epoch 7: the definitively exhausted pool cannot bypass its own exclusion,
        # regardless of the candidate's provider/model labels.
        assert policy_bound_candidate_excluded(
            {"provider": "p", "model": "m", "account_pool_id": POOL}) is True
    # A later authorized epoch (operator policy revision) clears the exhaustion rows, so the
    # pool is eligible again — restart alone never did.
    failback = TurnRouteContext(_route(provider=ALT_PROVIDER, model=ALT_MODEL,
                                       endpoint=ALT_ENDPOINT, pool=ALT_POOL), "8")
    assert PoolExclusionStore().excluded_pools("8") == frozenset()
    with bind_turn_route(failback):
        assert policy_bound_candidate_excluded(
            {"provider": "p", "model": "m", "account_pool_id": POOL}) is False


def test_stream_output_never_replays(home):
    context = TurnRouteContext(_route(), "7")
    client, recorder = _fake_client(ENDPOINT)
    agent = _main_agent(client, disable_streaming=False)
    with _turn_route_binding(_turn_route(context, POOL), agent):
        _issue_main(agent, {"model": MODEL, "messages": [dict(m) for m in SYSTEM_MESSAGES],
                            "tools": []})
        assert recorder.calls[0]["stream"] is True
        plan = plan_retry(
            outcome=classify_route_outcome(_classified(FailoverReason.rate_limit, 429,
                                                       {"quota_exhausted": True})),
            failed_route=context.route, failed_route_ref="channel",
            permitted_alternatives=(("alt", _route(provider=ALT_PROVIDER, model=ALT_MODEL,
                                                   endpoint=ALT_ENDPOINT, pool=ALT_POOL)),),
            output_started=True,
        )
    assert plan.action is RetryAction.TERMINAL and plan.reason_code == "stream_output_started"
    assert len(recorder.calls) == 1  # partial output is never replayed on another route


# ── 7. bounded retries / timeouts / local fallback ───────────────────────

def test_plain_429_retries_once_then_only_permitted_alternatives():
    outcome = classify_route_outcome(_classified(FailoverReason.rate_limit, 429))
    alternatives = (("alt", _route(provider=ALT_PROVIDER, model=ALT_MODEL,
                                   endpoint=ALT_ENDPOINT, pool=ALT_POOL)),)
    first = plan_retry(outcome=outcome, failed_route=_route(), failed_route_ref="channel",
                       permitted_alternatives=alternatives, same_route_retries_used=0)
    second = plan_retry(outcome=outcome, failed_route=_route(), failed_route_ref="channel",
                        permitted_alternatives=alternatives, same_route_retries_used=1)
    third = plan_retry(outcome=outcome, failed_route=_route(), failed_route_ref="channel",
                       permitted_alternatives=alternatives, same_route_retries_used=1,
                       attempted_refs=("alt",))

    assert first.action is RetryAction.RETRY_SAME_ROUTE
    assert second.action is RetryAction.SWITCH_ROUTE and second.route_ref == "alt"
    # Each candidate at most once, no recursion: the plan terminates after the permitted set.
    assert third.action is RetryAction.TERMINAL and third.reason_code == "no_eligible_candidate"


@pytest.mark.parametrize("reason", [FailoverReason.timeout, FailoverReason.overloaded,
                                    FailoverReason.unknown],
                         ids=["timeout", "transport", "unknown"])
def test_timeout_transport_unknown_stay_terminal_unless_explicitly_permitted(reason):
    alternatives = (("alt", _route(provider=ALT_PROVIDER, model=ALT_MODEL,
                                   endpoint=ALT_ENDPOINT, pool=ALT_POOL)),)
    terminal = plan_retry(
        outcome=classify_route_outcome(_classified(reason, None)),
        failed_route=_route(), failed_route_ref="channel", permitted_alternatives=alternatives,
        same_route_retries_used=9,
    )
    assert terminal.action is RetryAction.TERMINAL
    assert terminal.reason_code == "outcome_not_failover_eligible"

    permitted = plan_retry(
        outcome=classify_route_outcome(_classified(reason, None)),
        failed_route=_route(), failed_route_ref="channel", permitted_alternatives=alternatives,
        same_route_retries_used=9,
        failover_permitted_kinds=frozenset({classify_route_outcome(
            _classified(reason, None)).kind}),
    )
    assert permitted.action is RetryAction.SWITCH_ROUTE


# ── 8. privacy ────────────────────────────────────────────────────────────

def test_wire_and_trace_carry_no_secrets_or_payloads(monkeypatch, traces, home):
    _, recorder, agent, turn_route, _ = _bound_aux_turn(monkeypatch)
    api_kwargs = {"model": MODEL, "messages": [dict(m) for m in SYSTEM_MESSAGES], "tools": []}

    with _turn_route_binding(turn_route, agent):
        _issue_main(agent, api_kwargs)
        _triage_llm().complete([dict(m) for m in SYSTEM_MESSAGES], task="cognitive_triage")
        record_definitive_budget_exclusion(_classified())

    wire_dump = json.dumps(recorder.calls, sort_keys=True, default=str)
    trace_dump = "\n".join(r.getMessage() for r in traces.records if r.name == TRACE_LOGGER_NAME)
    for sentinel in (SENTINEL_KEY, SENTINEL_RESPONSE, SENTINEL_USER_ID, SENTINEL_ERROR):
        assert sentinel not in wire_dump
        assert sentinel not in trace_dump
    # The request messages are the only content payload on the wire.
    for call in recorder.calls:
        assert set(call) <= {"model", "messages", "stream", "tools", "timeout", "stream_options"}
        assert PROMPT_SENTINEL in json.dumps(call["messages"])
    for event in _trace_events(traces):
        assert set(event) == set(EVENT_KEYS)


def test_conformance_harness_never_opens_a_real_socket(monkeypatch):
    def _no_socket(*args, **kwargs):
        raise AssertionError("C06 fake transport must not open sockets")

    monkeypatch.setattr(socket, "socket", _no_socket)
    monkeypatch.setattr("agent.plugin_llm._resolve_task_ownership",
                        lambda _: (frozenset(), frozenset({"cognitive_triage"})))
    client, recorder = _fake_client(ENDPOINT)
    context = TurnRouteContext(_route(), "7", profile_id="ragnar", channel_id="42")
    agent = _main_agent(client, disable_streaming=False)

    with _turn_route_binding(_turn_route(context, POOL), agent):
        _issue_main(agent, {"model": MODEL, "messages": [dict(m) for m in SYSTEM_MESSAGES],
                            "tools": []})
        _triage_llm().complete([dict(m) for m in SYSTEM_MESSAGES], task="cognitive_triage")

    assert len(recorder.calls) == 2


# ── 9. stable prompt prefix ──────────────────────────────────────────────

def test_prompt_prefix_is_byte_identical_cold_and_warm_and_route_free(monkeypatch):
    monkeypatch.setattr("agent.plugin_llm._resolve_task_ownership",
                        lambda _: (frozenset(), frozenset({"cognitive_triage"})))
    original = [dict(m) for m in SYSTEM_MESSAGES]
    expected = json.dumps(original, sort_keys=True)
    policy = _policy()

    # Cold turn: resolve → bind → wire. Warm turn: identical inputs → identical wire prefix.
    for _ in range(2):
        effective = resolve_effective_route(
            policy, profile_id="ragnar", adapter_id="discord", channel_id="42")
        context = TurnRouteContext(effective.route, effective.epoch, profile_id="ragnar",
                                   channel_id="42")
        client, recorder = _fake_client(ENDPOINT)
        agent = _main_agent(client, disable_streaming=False)
        with _turn_route_binding(_turn_route(context, POOL), agent):
            _issue_main(agent, {"model": MODEL, "messages": [dict(m) for m in original],
                                "tools": []})
            _triage_llm().complete([dict(m) for m in original], task="cognitive_triage")

        for call in recorder.calls:
            assert json.dumps(call["messages"], sort_keys=True) == expected
            assert original[0]["content"] not in call["model"]
        wire_messages = json.dumps(recorder.calls[0]["messages"], sort_keys=True)
        for identity in (effective.route.provider, effective.route.model,
                         effective.route.base_url, POOL):
            assert identity not in wire_messages
