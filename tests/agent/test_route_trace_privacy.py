"""C05 — content-free route observability (design §6 of ``agent-channel-model-routing``).

Privacy contract for ``agent.route_trace``: every route-decision event carries exactly the
allowlisted non-secret metadata (opaque turn correlation, profile/channel, request kind, route
epoch, provider/model, sanitized endpoint, protocol, stream flag, outcome/candidate/retry, pool
decision). Prompt/message/history/response text, credentials, user identifiers, raw provider
errors, and pool IDs must never reach the event — unknown kwargs fail closed in the builder,
endpoints lose userinfo/query/fragment, and outcome/pool-decision are closed vocabularies.
Synthetic fakes only; no network and no real credentials.
"""

from __future__ import annotations

import json
import logging
import re
from types import SimpleNamespace

import pytest

from agent.error_classifier import ClassifiedError, FailoverReason
from agent.plugin_llm import PluginLlm, _TrustPolicy
from agent.route_trace import (
    EVENT_KEYS,
    RouteTrace,
    build_route_trace,
    emit_route_trace,
    trace_route_attempt,
    trace_route_selected,
)
from agent.turn_route_binding import TurnRouteContext, bind_turn_route
from hermes_cli.route_policy import Route

TRACE_LOGGER = "hermes.route_trace"

# Sentinels that must never appear anywhere in the emitted log stream.
SENTINELS = (
    "SENTINEL-PROMPT-TEXT",
    "SENTINEL-RESPONSE-TEXT",
    "SENTINEL-API-KEY-9f3a",
    "SENTINEL-ERROR-BODY",
    "SENTINEL-USER-ID-77",
)


@pytest.fixture
def trace_caplog(caplog):
    caplog.set_level(logging.INFO, logger=TRACE_LOGGER)
    return caplog


def _events(caplog) -> list[dict]:
    records = [r for r in caplog.records if r.name == TRACE_LOGGER]
    return [json.loads(r.getMessage()) for r in records]


def _route(pool: str | None = "pool-primary") -> Route:
    return Route("custom:primary", "primary-model", "https://api.example.test/v1", "openai", pool)


def _context(**overrides) -> TurnRouteContext:
    fields = dict(route=_route(), epoch="1:7", profile_id="ragnar", channel_id="discord:123")
    fields.update(overrides)
    return TurnRouteContext(**fields)


# ── builder allowlist and fail-closed inputs ────────────────────────────

def test_event_serializes_exactly_the_allowlisted_keys(trace_caplog):
    event = build_route_trace(
        turn_id="0" * 32, profile_id="ragnar", channel_id="discord:123", request_kind="main",
        route_epoch="1:7", provider="custom:primary", model="primary-model",
        endpoint="https://api.example.test/v1", protocol="chat_completions", stream=True,
        outcome="selected", candidate_index=1, retry_count=2, pool_decision="eligible",
    )
    emit_route_trace(event)
    events = _events(trace_caplog)
    assert len(events) == 1
    assert set(events[0]) == set(EVENT_KEYS)
    assert len(EVENT_KEYS) == 14
    assert set(EVENT_KEYS) == {
        "turn_id", "profile_id", "channel_id", "request_kind", "route_epoch", "provider",
        "model", "endpoint", "protocol", "stream", "outcome", "candidate_index", "retry_count",
        "pool_decision",
    }


def test_builder_rejects_unknown_kwargs_fail_closed():
    for forbidden in ("message", "messages", "prompt", "history", "response", "api_key",
                      "token", "error", "user_id", "account_pool_id"):
        with pytest.raises(TypeError):
            build_route_trace(request_kind="main", outcome="selected", **{forbidden: "x"})


def test_emit_accepts_only_built_events():
    for impostor in ({"turn_id": "x"}, "not-an-event", None):
        with pytest.raises(TypeError):
            emit_route_trace(impostor)


def test_event_repr_is_redacted():
    event = build_route_trace(request_kind="main", outcome="selected", provider="custom:primary",
                              model="primary-model")
    assert "primary-model" not in repr(event)
    assert "custom:primary" not in repr(event)
    assert "redacted" in repr(event)


# ── sanitization ─────────────────────────────────────────────────────────

def test_endpoint_keeps_only_scheme_host_port_path(trace_caplog):
    event = build_route_trace(
        request_kind="main", outcome="selected",
        endpoint="https://user:SENTINEL-API-KEY-9f3a@API.Example.TEST:8443/v1/chat"
                 "?api_key=SENTINEL-API-KEY-9f3a&u=1#fragment",
    )
    emit_route_trace(event)
    events = _events(trace_caplog)
    assert events[0]["endpoint"] == "https://api.example.test:8443/v1/chat"
    assert "SENTINEL-API-KEY-9f3a" not in json.dumps(events[0])


@pytest.mark.parametrize("malformed", [
    "not a url at all SENTINEL-PROMPT-TEXT",
    "ht!tp://exa mple",
    "https://[bad",
    "",
    None,
    12345,
])
def test_malformed_endpoints_are_dropped_without_echo(malformed):
    event = build_route_trace(request_kind="main", outcome="selected", endpoint=malformed)
    assert event.endpoint == ""


def test_identifiers_are_normalized_and_capped():
    event = build_route_trace(
        request_kind="main", outcome="selected",
        profile_id="  ragnar  ", channel_id="has space SENTINEL-PROMPT-TEXT",
        provider="x" * 500, protocol="chat_completions",
    )
    assert event.profile_id == "ragnar"
    assert event.channel_id == ""          # whitespace-bearing text is not an identifier
    assert len(event.provider) == 64       # length-capped, never echoed whole
    assert event.protocol == "chat_completions"


def test_turn_id_is_opaque_and_never_a_supplied_session_id():
    context = _context()
    assert re.fullmatch(r"[0-9a-f]{32}", context.turn_id)
    assert context.turn_id != "discord:session:77"

    # A session-shaped (or any non-opaque) correlation value is replaced, never serialized.
    leaked = build_route_trace(turn_id="discord:session:77", request_kind="main", outcome="selected")
    assert re.fullmatch(r"[0-9a-f]{32}", leaked.turn_id)
    assert leaked.turn_id != "discord:session:77"

    first = build_route_trace(request_kind="main", outcome="selected")
    second = build_route_trace(request_kind="main", outcome="selected")
    assert first.turn_id != second.turn_id  # fresh per event when not supplied


def test_outcome_and_pool_decision_are_closed_vocabularies():
    assert build_route_trace(request_kind="main", outcome="definitive_budget").outcome \
        == "definitive_budget"
    assert build_route_trace(request_kind="main", outcome="SENTINEL-ERROR-BODY").outcome == "unknown"
    assert build_route_trace(request_kind="main", outcome="selected",
                             pool_decision="excluded").pool_decision == "excluded"
    # A pool ID is never a decision value: it collapses to the neutral member.
    assert build_route_trace(request_kind="main", outcome="selected",
                             pool_decision="pool-primary").pool_decision == "not_evaluated"


def test_request_kind_is_closed():
    assert build_route_trace(request_kind="aux", outcome="selected").request_kind == "aux"
    assert build_route_trace(request_kind="MAIN", outcome="selected").request_kind == "main"
    with pytest.raises(ValueError):
        build_route_trace(request_kind="background", outcome="selected")


def test_counts_are_nonnegative_ints_or_none():
    event = build_route_trace(request_kind="main", outcome="selected",
                              candidate_index=2, retry_count=True)
    assert event.candidate_index == 2
    assert event.retry_count is None
    assert build_route_trace(request_kind="main", outcome="selected", candidate_index=-3,
                             retry_count="2").candidate_index is None


# ── turn context identity (opaque correlation, redaction, constructors) ──

def test_turn_route_context_keeps_identity_and_redacts():
    context = _context(adapter_id="discord")
    assert context.profile_id == "ragnar"
    assert context.adapter_id == "discord"
    assert context.channel_id == "discord:123"
    assert "discord:123" not in repr(context)
    assert "redacted" in repr(context)

    # Legacy positional construction keeps working; identity fields default empty.
    legacy = TurnRouteContext(_route(), "1:7")
    assert legacy.profile_id == "" and legacy.channel_id == ""
    assert re.fullmatch(r"[0-9a-f]{32}", legacy.turn_id)

    # with_dispatch preserves the per-turn identity (same opaque turn_id, profile, channel).
    bound = context.with_dispatch(lambda **kwargs: None)
    assert bound.turn_id == context.turn_id
    assert (bound.profile_id, bound.channel_id) == ("ragnar", "discord:123")


# ── emission points: exactly one parseable record each ──────────────────

def test_main_selection_emits_exactly_one_record(trace_caplog):
    from gateway.run_turn_runner import _turn_route_binding

    agent = SimpleNamespace(_disable_streaming=False)
    context = _context(adapter_id="discord")
    turn_route = {"route_context": context, "runtime": {"credential_pool": "pool-primary"}}

    with _turn_route_binding(turn_route, agent):
        pass

    events = _events(trace_caplog)
    assert len(events) == 1
    event = events[0]
    assert event["request_kind"] == "main"
    assert event["outcome"] == "selected"
    assert event["stream"] is True
    assert event["turn_id"] == context.turn_id
    assert event["turn_id"] != "discord:session:77"
    assert event["profile_id"] == "ragnar"
    assert event["channel_id"] == "discord:123"
    assert event["route_epoch"] == "1:7"
    assert event["provider"] == "custom:primary"
    assert event["model"] == "primary-model"
    assert event["endpoint"] == "https://api.example.test/v1"
    assert event["pool_decision"] == "not_evaluated"


def test_unbound_turn_emits_nothing(trace_caplog):
    from gateway.run_turn_runner import _turn_route_binding

    with _turn_route_binding({"route_context": None, "runtime": {}}, SimpleNamespace()):
        pass
    assert _events(trace_caplog) == []


def test_aux_selection_emits_exactly_one_record(trace_caplog, monkeypatch):
    monkeypatch.setattr("agent.plugin_llm._resolve_task_ownership",
                        lambda _: (frozenset(), frozenset({"cognitive_triage"})))
    context = _context(dispatch=lambda **kwargs: ("custom:primary", "primary-model", _response()))
    llm = PluginLlm(plugin_id="pre-lector-cognitivo",
                    policy_loader=lambda _: _TrustPolicy(plugin_id="pre-lector-cognitivo",
                                                         allow_task_override=True))

    with bind_turn_route(context):
        llm.complete([{"role": "user", "content": "SENTINEL-PROMPT-TEXT"}], task="cognitive_triage")

    events = _events(trace_caplog)
    assert len(events) == 1
    assert events[0]["request_kind"] == "aux"
    assert events[0]["stream"] is False
    assert events[0]["outcome"] == "selected"
    assert events[0]["turn_id"] == context.turn_id


def _response(text="triage result"):
    return SimpleNamespace(
        choices=[SimpleNamespace(message=SimpleNamespace(content=text))],
        usage=SimpleNamespace(prompt_tokens=3, completion_tokens=2),
    )


def _classified(reason=FailoverReason.billing, status=402) -> ClassifiedError:
    return ClassifiedError(
        reason=reason, status_code=status, provider="custom:primary", model="primary-model",
        message="SENTINEL-ERROR-BODY raw provider payload",
        error_context={"quota_exhausted": True},
    )


def _drive_route_classified_error(agent, classified):
    from unittest.mock import MagicMock

    from agent.turn_recovery import route_classified_error
    from agent.turn_retry_state import TurnRetryState

    agent = MagicMock() if agent is None else agent
    agent._fallback_chain = []
    agent._fallback_index = 0
    return route_classified_error(
        agent, RuntimeError("SENTINEL-ERROR-BODY"), classified, TurnRetryState(),
        error_msg="SENTINEL-ERROR-BODY", error_context={}, recovered_with_pool=False,
        base_url="https://api.example.test/v1", model="primary-model",
        messages=[{"role": "user", "content": "SENTINEL-PROMPT-TEXT"}], api_messages=[],
        system_message="SENTINEL-PROMPT-TEXT", active_system_prompt=None, conversation_history=None,
        retry_count=2, max_retries=3, compression_attempts=0, max_compression_attempts=1,
        api_call_count=1, effective_task_id="task-SENTINEL-USER-ID-77",
    )


@pytest.fixture
def home(tmp_path, monkeypatch):
    hermes_home = tmp_path / ".hermes"
    hermes_home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(hermes_home))
    return hermes_home


def test_outcome_attempt_emits_exactly_one_record(trace_caplog, home):
    context = _context()
    with bind_turn_route(context):
        _drive_route_classified_error(None, _classified())

    events = _events(trace_caplog)
    assert len(events) == 1
    event = events[0]
    assert event["request_kind"] == "main"
    assert event["outcome"] == "definitive_budget"
    assert event["retry_count"] == 2
    assert event["candidate_index"] == 0
    assert event["pool_decision"] == "excluded"
    assert event["turn_id"] == context.turn_id


def test_outcome_attempt_is_silent_on_the_legacy_path(trace_caplog, home):
    _drive_route_classified_error(None, _classified())
    assert _events(trace_caplog) == []


def test_no_sentinel_reaches_any_emission_point(trace_caplog, home, monkeypatch):
    monkeypatch.setattr("agent.plugin_llm._resolve_task_ownership",
                        lambda _: (frozenset(), frozenset({"cognitive_triage"})))
    from gateway.run_turn_runner import _turn_route_binding

    context = _context(dispatch=lambda **kwargs: ("custom:primary", "primary-model", _response()))
    turn_route = {"route_context": context, "runtime": {"credential_pool": "pool-primary"}}
    client = SimpleNamespace(
        base_url="https://api.example.test/v1",
        chat=SimpleNamespace(completions=SimpleNamespace(create=lambda **kwargs: _response())),
    )
    agent = SimpleNamespace(
        _disable_streaming=True, provider="custom:primary", model="primary-model",
        base_url="https://api.example.test/v1", api_mode="chat_completions",
        _credential_pool="pool-primary", _ensure_primary_openai_client=lambda *, reason: client,
    )
    llm = PluginLlm(plugin_id="pre-lector-cognitivo",
                    policy_loader=lambda _: _TrustPolicy(plugin_id="pre-lector-cognitivo",
                                                         allow_task_override=True))

    with _turn_route_binding(turn_route, agent):
        llm.complete([{"role": "user", "content": "SENTINEL-PROMPT-TEXT"}], task="cognitive_triage")
        _drive_route_classified_error(None, _classified())

    events = _events(trace_caplog)
    assert len(events) == 3
    assert {e["request_kind"] for e in events} == {"main", "aux"}
    assert [e["outcome"] for e in events] == ["selected", "selected", "definitive_budget"]
    assert events[0]["stream"] is False  # agent._disable_streaming=True
    assert all(e["turn_id"] == context.turn_id for e in events)
    stream = "\n".join(r.getMessage() for r in trace_caplog.records if r.name == TRACE_LOGGER)
    for sentinel in SENTINELS:
        assert sentinel not in stream


def test_helpers_emit_single_line_json_objects(trace_caplog):
    trace_route_selected(_context(), request_kind="aux", stream=False)
    with bind_turn_route(_context()):
        trace_route_attempt(_classified(), agent=SimpleNamespace(_fallback_index=None,
                                                                 _disable_streaming=False),
                            retry_count=0, pool_recorded=False)
    records = [r for r in trace_caplog.records if r.name == TRACE_LOGGER]
    assert len(records) == 2
    for record in records:
        assert "\n" not in record.getMessage()
        assert isinstance(json.loads(record.getMessage()), dict)


def test_route_trace_is_frozen():
    event = build_route_trace(request_kind="main", outcome="selected")
    assert isinstance(event, RouteTrace)
    with pytest.raises(Exception):
        event.outcome = "unknown"
