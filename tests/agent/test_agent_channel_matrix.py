"""F08 — complete offline A1–A7 cross-repository matrix (core side).

Paired with the fleet evidence file
``.specs/agent-channel-model-routing/f08-matrix.md`` and the plugin matrix
``plugins/pre-lector-cognitivo/tests/test_agent_channel_matrix.py``.

This file is an *integration matrix*, not a re-run of the C01–C06 unit suites: it walks a
synthetic 14-profile / multi-channel table through the real core seams — catalog resolution
(:mod:`agent.route_resolution`), per-turn binding (:mod:`agent.turn_route_binding` +
:func:`gateway.run_turn_runner._turn_route_binding`), the eligibility planner/store
(:mod:`agent.route_failover`), the Pre-Lector aux dispatch (:class:`agent.plugin_llm.PluginLlm`),
and the content-free trace (:mod:`agent.route_trace`) — with instrumented fakes only.

Invariants honoured here:
* Every endpoint is ``*.example.invalid`` and every pool is a ``pool-*`` label; no live fleet
  config, provider host, credential, customer, or user data is imported.
* The 40 explicit cron/job pins are immutable inputs owned by F07; this matrix never edits,
  proposes, or applies a route edit to any pin — it only asserts the resolution contract for
  synthetic profile routes.
* The single observed Ragnar Discord turn from the audit is *limited* evidence and is not
  reproduced or treated as A1–A7 proof here; cold/warm fresh turns are verified independently.

The Pre-Lector-owned A7 facets (four triage outcomes, the 9,800-char ceiling and its explicit
override, ``SessionInjectionLedger`` dedup/compaction, SDD workspace gate and ``pre_tool_call``
guardrails, stable injection order) live in the plugin matrix file, not here, so nothing is
duplicated across the two repositories.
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
    RouteOutcomeKind,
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
from agent.turn_route_binding import TurnRouteContext, bind_turn_route, current_turn_route
from gateway.run_turn_runner import _turn_route_binding
from hermes_cli.route_policy import Route, RouteCatalog

# ── synthetic identity vocabulary (never a real host, pool, or credential) ──

NAN_PROVIDER = "custom:nan-builders"
NAN_ENDPOINT = "https://api.nan-builders.example.invalid/v1"
NAN_POOL = "pool-nan"

BACKUP_PROVIDER = "custom:backup"
BACKUP_ENDPOINT = "https://api.backup.example.invalid/v1"
BACKUP_POOL = "pool-backup"

FLEET_PROVIDER = "custom:fleet"
FLEET_ENDPOINT = "https://api.fleet.example.invalid/v1"
FLEET_POOL = "pool-fleet"

# The 14 served profiles from the 2026-12-03 audit (root ``default`` is Ragnar). ``nancy`` is
# deliberately absent from the route table: the audit found no explicit primary/plugin/fallback
# route for it, so it must resolve to a typed failure, never an invented route.
ALL_PROFILES = (
    "default", "nancy", "bragi", "brokkr", "comms", "freyja", "heimdall",
    "hermodr", "njord", "roshi", "sindri", "ullr", "vigia", "vili",
)

# profile -> synthetic primary model label (mirrors the audit's per-agent NaN selections).
PROFILE_PRIMARY_MODEL = {
    "default": "deepseek-v4-flash",   # Ragnar — operator NaN preference
    "roshi": "deepseek-v4-flash",     # Roshi — same NaN preference
    "brokkr": "deepseek-v4-flash",
    "heimdall": "deepseek-v4-flash",
    "comms": "glm5.3-flash",
    "freyja": "glm5.3-flash",
    "hermodr": "glm5.3-flash",
    "vigia": "glm5.3-flash",
    "bragi": "mimo-v2.6-flash",
    "njord": "qwen-3.8-flash",
    "sindri": "qwen-3.8-flash",       # unrelated profile retaining its existing NaN model
    "ullr": "qwen-3.8-flash",
    "vili": "qwen-3.8-flash",
}

CHANNELS = ("discord", "telegram", "whatsapp", "desktop", "api", "cron")

# Sentinels that must never reach a wire capture or a trace event.
SENTINEL_KEY = "SENTINEL-API-KEY-9f3a"
SENTINEL_RESPONSE = "SENTINEL-RESPONSE-BODY"
SENTINEL_USER_ID = "SENTINEL-USER-ID-77"
SENTINEL_ERROR = "SENTINEL-RAW-PROVIDER-ERROR"
PROMPT_SENTINEL = "SENTINEL-PROMPT-TEXT"

SYSTEM_MESSAGES = [
    {"role": "system", "content": "Stable cached system prompt."},
    {"role": "user", "content": f"{PROMPT_SENTINEL} classify this turn"},
]


def _nan_route(model: str, pool: str = NAN_POOL) -> Route:
    return Route(NAN_PROVIDER, model, NAN_ENDPOINT, "openai", pool)


def _catalog() -> RouteCatalog:
    routes = {
        "fleet-default": Route(FLEET_PROVIDER, "fleet-default-model", FLEET_ENDPOINT, "openai", FLEET_POOL),
        "backup": Route(BACKUP_PROVIDER, "backup-model", BACKUP_ENDPOINT, "openai", BACKUP_POOL),
        "channel-ragnar-discord": _nan_route("deepseek-v4-flash-channel"),
        "session-choice": _nan_route("deepseek-v4-flash-session"),
    }
    for profile, model in PROFILE_PRIMARY_MODEL.items():
        routes[f"route-{profile}"] = _nan_route(model)
    return RouteCatalog(routes)


def _policy(*, epoch: int = 7, fleet_default: str | None = None,
            channels: dict | None = None) -> SimpleNamespace:
    """A synthetic parsed F02 ``RoutePolicy``.

    ``fleet_default`` is ``None`` by default to model the operator truth that no global route is
    authorized: an unset profile (``nancy``) then fails closed instead of silently inheriting a
    fleet route. The precedence ladder test passes an explicit fleet default.
    """
    return SimpleNamespace(
        schema_version=1,
        policy_epoch=epoch,
        mode="compatibility",
        failover_enabled=True,
        catalog=_catalog(),
        account_pools=(NAN_POOL, BACKUP_POOL, FLEET_POOL),
        fleet_default=fleet_default,
        profiles={p: f"route-{p}" for p in PROFILE_PRIMARY_MODEL},
        channels=channels or {},
        permitted_alternatives={},
        auxiliary_default="inherit_primary",
        auxiliary_exceptions={},
    )


# ── fake transport harness (mirrors the C06 wire conformance seams) ─────────

class _RecordingCompletions:
    def __init__(self, model):
        self.model = model
        self.calls = []

    def create(self, **kwargs):
        self.calls.append(kwargs)
        if kwargs.get("stream"):
            return _stream_chunks(self.model)
        return _chat_response(self.model)


def _chat_response(model):
    return SimpleNamespace(
        choices=[SimpleNamespace(message=SimpleNamespace(content=SENTINEL_RESPONSE, tool_calls=None),
                                 finish_reason="stop")],
        usage=SimpleNamespace(prompt_tokens=3, completion_tokens=2),
        model=model,
    )


def _stream_chunks(model, text="streamed answer"):
    halves = [text[: len(text) // 2], text[len(text) // 2:]]
    for part in halves:
        yield SimpleNamespace(
            choices=[SimpleNamespace(delta=SimpleNamespace(
                content=part, tool_calls=None, reasoning_content=None, reasoning=None,
                refusal=None), finish_reason=None)],
            model=model, id=None, usage=None)
    yield SimpleNamespace(
        choices=[SimpleNamespace(delta=SimpleNamespace(
            content="", tool_calls=None, reasoning_content=None, reasoning=None, refusal=None),
            finish_reason="stop")],
        model=model, id=None, usage=None)


def _fake_client(route: Route):
    recorder = _RecordingCompletions(route.model)
    return SimpleNamespace(base_url=route.base_url, chat=SimpleNamespace(completions=recorder)), recorder


def _main_agent(client, route: Route, *, disable_streaming: bool):
    import agent.chat_completion_helpers as cch

    agent = MagicMock()
    agent.api_mode = "chat_completions"
    agent.provider = route.provider
    agent.model = route.model
    agent.base_url = route.base_url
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
    agent._credential_pool = route.account_pool_id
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


def _turn_for(route: Route, *, disable_streaming=False, epoch="7", profile_id="default",
              adapter_id="discord", channel_id="chan-1"):
    """A fully synthetic bound turn: context + fake client + matching agent + turn-route dict."""
    context = TurnRouteContext(route, epoch, profile_id=profile_id, adapter_id=adapter_id,
                               channel_id=channel_id)
    client, recorder = _fake_client(route)
    agent = _main_agent(client, route, disable_streaming=disable_streaming)
    turn_route = {
        "model": route.model,
        "runtime": {
            "api_key": SENTINEL_KEY, "base_url": route.base_url, "provider": route.provider,
            "requested_provider": route.provider, "api_mode": "chat_completions",
            "credential_pool": route.account_pool_id,
        },
        "route_context": context,
    }
    return context, client, recorder, agent, turn_route


def _classified(reason=FailoverReason.billing, status=402, context=None) -> ClassifiedError:
    return ClassifiedError(
        reason=reason, status_code=status, provider=NAN_PROVIDER, model="deepseek-v4-flash",
        message=SENTINEL_ERROR, error_context=dict(context or {}),
    )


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


@pytest.fixture(autouse=True)
def _triage_task_owned(monkeypatch):
    monkeypatch.setattr("agent.plugin_llm._resolve_task_ownership",
                        lambda _: (frozenset(), frozenset({"cognitive_triage"})))


def _trace_events(caplog):
    return [json.loads(r.getMessage()) for r in caplog.records if r.name == TRACE_LOGGER_NAME]


# ── A2/A7: the 14-profile route table resolves to the operator preference ───

@pytest.mark.parametrize("profile", sorted(PROFILE_PRIMARY_MODEL))
def test_every_declared_profile_resolves_its_synthetic_nan_primary(profile):
    effective = resolve_effective_route(_policy(), profile_id=profile,
                                        adapter_id="telegram", channel_id="t-1")
    assert effective.route_ref == f"route-{profile}"
    assert effective.route.model == PROFILE_PRIMARY_MODEL[profile]
    assert effective.route.provider == NAN_PROVIDER
    assert effective.route.base_url == NAN_ENDPOINT  # A1: the standard NaN endpoint
    assert effective.route.account_pool_id == NAN_POOL


def test_ragnar_and_roshi_share_the_deepseek_v4_flash_preference():
    policy = _policy()
    ragnar = resolve_effective_route(policy, profile_id="default", adapter_id="telegram", channel_id="t-1")
    roshi = resolve_effective_route(policy, profile_id="roshi", adapter_id="telegram", channel_id="t-2")
    assert ragnar.route.model == roshi.route.model == "deepseek-v4-flash"


def test_unrelated_profile_retains_its_existing_nan_model():
    sindri = resolve_effective_route(_policy(), profile_id="sindri", adapter_id="telegram", channel_id="t-1")
    assert sindri.route.model == "qwen-3.8-flash"


def test_nancy_resolves_to_a_typed_failure_not_an_invented_route():
    with pytest.raises(RouteSelectionError, match="missing_effective_route"):
        resolve_effective_route(_policy(), profile_id="nancy", adapter_id="discord", channel_id="d-1")
    # A different, unrelated profile is never silently substituted for the unset one.
    assert resolve_effective_route(
        _policy(), profile_id="vili", adapter_id="discord", channel_id="d-1").route_ref == "route-vili"


# ── A3: channels, precedence, cold/warm, stale-session invalidation ────────

@pytest.mark.parametrize("adapter", CHANNELS)
def test_every_enabled_adapter_channel_resolves_for_a_profile(adapter):
    effective = resolve_effective_route(_policy(), profile_id="default", adapter_id=adapter,
                                        channel_id=f"{adapter}-chan")
    # No channel override for the profile on any adapter: it inherits the profile route.
    assert effective.route_ref == "route-default"
    assert effective.source == "profile"


def test_channel_override_beats_profile_and_fleet():
    policy = _policy(fleet_default="fleet-default",
                     channels={"default": {"discord": {"42": "channel-ragnar-discord"}}})
    channel = resolve_effective_route(policy, profile_id="default", adapter_id="discord", channel_id="42")
    profile = resolve_effective_route(policy, profile_id="default", adapter_id="discord", channel_id="99")
    fleet = resolve_effective_route(policy, profile_id="unknown-agent", adapter_id="discord", channel_id="42")
    assert [r.route_ref for r in (channel, profile, fleet)] == [
        "channel-ragnar-discord", "route-default", "fleet-default"]
    assert [r.source for r in (channel, profile, fleet)] == ["channel", "profile", "fleet"]


def test_current_session_choice_beats_every_configured_level():
    policy = _policy(fleet_default="fleet-default",
                     channels={"default": {"discord": {"42": "channel-ragnar-discord"}}})
    selection = create_route_selection(
        policy, "session-choice", profile_id="default", adapter_id="discord", channel_id="42",
        conversation_session_id="conv-a", actor="user")
    session = resolve_effective_route(
        policy, profile_id="default", adapter_id="discord", channel_id="42",
        conversation_session_id="conv-a", selection=selection)
    assert session.route_ref == "session-choice" and session.source == "session"


def test_stale_session_choice_is_invalidated_and_never_pins():
    policy = _policy(fleet_default="fleet-default",
                     channels={"default": {"discord": {"42": "channel-ragnar-discord"}}})
    selection = create_route_selection(
        policy, "session-choice", profile_id="default", adapter_id="discord", channel_id="42",
        conversation_session_id="conv-a", actor="user")
    # Another conversation must not inherit this choice.
    other = resolve_effective_route(
        policy, profile_id="default", adapter_id="discord", channel_id="42",
        conversation_session_id="conv-b", selection=selection)
    assert other.route_ref == "channel-ragnar-discord"
    assert other.selection_invalidated is True
    # A policy epoch change invalidates the cached choice at the next turn.
    policy.policy_epoch = 8
    revised = resolve_effective_route(
        policy, profile_id="default", adapter_id="discord", channel_id="42",
        conversation_session_id="conv-a", selection=selection)
    assert revised.route_ref == "channel-ragnar-discord" and revised.selection_invalidated is True


def test_no_cross_profile_or_session_route_leak():
    policy = _policy(fleet_default="fleet-default")
    ragnar_selection = create_route_selection(
        policy, "session-choice", profile_id="default", adapter_id="discord", channel_id="42",
        conversation_session_id="conv-a", actor="user")
    roshi = resolve_effective_route(
        policy, profile_id="roshi", adapter_id="discord", channel_id="42",
        conversation_session_id="conv-a", selection=ragnar_selection)
    assert roshi.route_ref == "route-roshi"  # ragnar's choice never pins roshi


@pytest.mark.parametrize("profile", ["default", "roshi", "sindri"])
def test_cold_and_warm_resolution_are_identical_within_one_epoch(profile):
    policy = _policy()
    cold = resolve_effective_route(policy, profile_id=profile, adapter_id="telegram", channel_id="t-1")
    warm = resolve_effective_route(policy, profile_id=profile, adapter_id="telegram", channel_id="t-1")
    assert (cold.route_ref, cold.epoch, cold.fingerprint) == (warm.route_ref, warm.epoch, warm.fingerprint)


@pytest.mark.parametrize("profile", ["default", "roshi", "sindri"])
def test_epoch_change_yields_a_fresh_route_identity(profile):
    policy = _policy(epoch=7)
    first = resolve_effective_route(policy, profile_id=profile, adapter_id="telegram", channel_id="t-1")
    policy.policy_epoch = 8
    second = resolve_effective_route(policy, profile_id=profile, adapter_id="telegram", channel_id="t-1")
    assert (first.epoch, second.epoch) == ("7", "8")
    assert first.fingerprint != second.fingerprint
    assert first.route_ref == second.route_ref  # same operator route, new epoch identity


# ── A1: never infer an alternative/pool from provider/model labels ─────────

def test_unknown_alternative_is_never_guessed_from_a_nan_model_label():
    # A route whose model name looks like the primary but points at a different host stays a
    # distinct identity; resolution never collapses labels into one endpoint or pool.
    catalog = RouteCatalog({
        "a": _nan_route("deepseek-v4-flash"),
        "b": Route(NAN_PROVIDER, "deepseek-v4-flash", "https://api.other.example.invalid/v1",
                   "openai", "pool-other"),
    })
    assert catalog.resolve("a").base_url == NAN_ENDPOINT
    assert catalog.resolve("b").base_url != NAN_ENDPOINT
    assert catalog.resolve("a").account_pool_id != catalog.resolve("b").account_pool_id


def test_removed_effective_route_fails_closed_instead_of_guessing():
    policy = _policy()
    policy.catalog = RouteCatalog(
        {ref: route for ref, route in policy.catalog.routes.items() if ref != "route-default"})
    with pytest.raises(RouteSelectionError, match="invalid_route_policy_reference"):
        resolve_effective_route(policy, profile_id="default", adapter_id="telegram", channel_id="t-1")


# ── A4: the Pre-Lector task binds the exact turn primary, non-stream ───────

@pytest.mark.parametrize("profile", ["default", "roshi", "sindri"])
def test_aux_triage_uses_the_bound_primary_non_stream_with_no_override(profile):
    route = _nan_route(PROFILE_PRIMARY_MODEL[profile])
    context, _, recorder, agent, turn_route = _turn_for(route, profile_id=profile)
    messages = [dict(m) for m in SYSTEM_MESSAGES]
    snapshot = json.dumps(messages, sort_keys=True)

    with _turn_route_binding(turn_route, agent):
        result = _triage_llm().complete(messages, task="cognitive_triage")

    assert (result.provider, result.model) == (route.provider, route.model)
    assert len(recorder.calls) == 1
    call = recorder.calls[0]
    assert call["model"] == route.model
    assert call["stream"] is False
    assert call["messages"] == messages
    assert json.dumps(messages, sort_keys=True) == snapshot  # no prompt mutation
    assert "route_metadata" not in call  # host metadata never reaches the provider payload


def test_aux_never_resurrects_an_exhausted_route():
    # The bound turn route is authoritative for the auxiliary call even when a *different* pool
    # is exhaustively excluded: an auxiliary failure uses the plugin's local fallback, and the
    # bound route is not swapped for a stale/exhausted one.
    route = _nan_route("deepseek-v4-flash")
    context, _, recorder, agent, turn_route = _turn_for(route)
    PoolExclusionStore().record(BACKUP_POOL, "7")  # a different pool is exhausted

    with _turn_route_binding(turn_route, agent):
        _triage_llm().complete([dict(m) for m in SYSTEM_MESSAGES], task="cognitive_triage")

    assert recorder.calls[0]["model"] == route.model  # still the bound primary, not a backup
    with bind_turn_route(context):
        assert policy_bound_candidate_excluded(
            {"provider": BACKUP_PROVIDER, "model": "backup-model", "account_pool_id": BACKUP_POOL}) is True


# ── A5/A6: failover integration on the matrix routes (reuse C04 planner) ───

def test_plain_429_retries_once_then_only_permitted_alternative():
    failed = _nan_route("deepseek-v4-flash")
    outcome = classify_route_outcome(_classified(FailoverReason.rate_limit, 429))
    assert outcome.kind is RouteOutcomeKind.TRANSIENT_RATE_LIMIT
    alternatives = (("backup", Route(BACKUP_PROVIDER, "backup-model", BACKUP_ENDPOINT, "openai", BACKUP_POOL)),)
    first = plan_retry(outcome=outcome, failed_route=failed, failed_route_ref="route-default",
                       permitted_alternatives=alternatives, same_route_retries_used=0)
    second = plan_retry(outcome=outcome, failed_route=failed, failed_route_ref="route-default",
                        permitted_alternatives=alternatives, same_route_retries_used=1)
    assert first.action is RetryAction.RETRY_SAME_ROUTE
    assert second.action is RetryAction.SWITCH_ROUTE and second.route_ref == "backup"


def test_definitive_budget_excludes_same_pool_across_nan_labels():
    # Ragnar (deepseek) and Sindri (qwen) are different model labels on the SAME synthetic pool.
    # A definitive budget on Ragnar's pool must exclude Sindri's route too; only a different pool
    # is eligible. Pool identity is never inferred from the model/provider label.
    ragnar = _nan_route("deepseek-v4-flash")
    sindri = _nan_route("qwen-3.8-flash")
    backup = Route(BACKUP_PROVIDER, "backup-model", BACKUP_ENDPOINT, "openai", BACKUP_POOL)
    outcome = classify_route_outcome(_classified(FailoverReason.billing, 402))
    assert outcome.kind is RouteOutcomeKind.DEFINITIVE_BUDGET

    plan = plan_retry(outcome=outcome, failed_route=ragnar, failed_route_ref="route-default",
                      permitted_alternatives=(("route-sindri", sindri), ("backup", backup)))
    assert plan.action is RetryAction.SWITCH_ROUTE and plan.route_ref == "backup"
    assert plan.excluded_pool_ids == frozenset({NAN_POOL})


def test_no_false_failover_on_generic_errors():
    failed = _nan_route("deepseek-v4-flash")
    backup = Route(BACKUP_PROVIDER, "backup-model", BACKUP_ENDPOINT, "openai", BACKUP_POOL)
    for reason in (FailoverReason.auth, FailoverReason.timeout, FailoverReason.overloaded,
                   FailoverReason.unknown):
        plan = plan_retry(outcome=classify_route_outcome(_classified(reason, None)),
                          failed_route=failed, failed_route_ref="route-default",
                          permitted_alternatives=(("backup", backup),), same_route_retries_used=9)
        assert plan.action is RetryAction.TERMINAL, reason
        assert plan.reason_code == "outcome_not_failover_eligible", reason


def test_definitive_exclusion_survives_restart_and_fails_back_on_new_epoch(home):
    ragnar = _nan_route("deepseek-v4-flash")
    with bind_turn_route(TurnRouteContext(ragnar, "7", profile_id="default")):
        assert record_definitive_budget_exclusion(
            _classified(FailoverReason.rate_limit, 429, {"quota_exhausted": True})) is True
    # A brand-new store (process restart) rehydrates: restart alone never resurrects the pool.
    assert PoolExclusionStore().is_excluded(NAN_POOL, "7") is True
    # Bound to a different-pool route at epoch 7: the exhausted pool is skipped across labels.
    backup = Route(BACKUP_PROVIDER, "backup-model", BACKUP_ENDPOINT, "openai", BACKUP_POOL)
    with bind_turn_route(TurnRouteContext(backup, "7")):
        assert policy_bound_candidate_excluded(
            {"provider": "custom:mask", "model": "mask", "account_pool_id": NAN_POOL}) is True
    # A later authorized epoch clears the exhaustion rows; the pool is eligible again.
    assert PoolExclusionStore().excluded_pools("8") == frozenset()
    with bind_turn_route(TurnRouteContext(backup, "8")):
        assert policy_bound_candidate_excluded(
            {"provider": "custom:mask", "model": "mask", "account_pool_id": NAN_POOL}) is False


def test_disabled_failover_and_no_backup_and_started_stream_are_distinct_terminals():
    failed = _nan_route("deepseek-v4-flash")
    backup = Route(BACKUP_PROVIDER, "backup-model", BACKUP_ENDPOINT, "openai", BACKUP_POOL)
    transient = classify_route_outcome(_classified(FailoverReason.rate_limit, 429))
    disabled = plan_retry(outcome=transient, failed_route=failed, failed_route_ref="route-default",
                          permitted_alternatives=(("backup", backup),), same_route_retries_used=1,
                          failover_enabled=False)
    assert disabled.action is RetryAction.TERMINAL and disabled.reason_code == "failover_disabled"

    no_backup = plan_retry(outcome=classify_route_outcome(_classified(FailoverReason.billing, 402)),
                           failed_route=failed, failed_route_ref="route-default")
    assert no_backup.action is RetryAction.TERMINAL and no_backup.reason_code == "no_eligible_candidate"

    replay = plan_retry(outcome=classify_route_outcome(_classified(FailoverReason.billing, 402)),
                        failed_route=failed, failed_route_ref="route-default",
                        permitted_alternatives=(("backup", backup),), output_started=True)
    assert replay.action is RetryAction.TERMINAL and replay.reason_code == "stream_output_started"


def test_dual_list_conflict_is_rejected_at_the_catalog_identity_layer():
    # The core route-identity layer refuses a duplicate/conflicting fallback declaration instead
    # of silently merging competing authorities (the fleet-side fallback_providers/fallback_model
    # divergence is reconciled by scripts/agent_channel_route_compat.py, cited in the evidence).
    with pytest.raises(Exception) as dup:
        RouteCatalog({"a": _nan_route("m")}, permitted_alternatives={"a": ("a", "a")})
    assert getattr(dup.value, "code", "") == "duplicate_route_reference"
    with pytest.raises(Exception) as unknown:
        RouteCatalog({"a": _nan_route("m")}, permitted_alternatives={"a": ("ghost",)})
    assert getattr(unknown.value, "code", "") == "unknown_route_reference"


def test_recovery_walk_end_to_end_for_a_profile(home):
    # resolve → bind → definitive-budget exclusion → same-pool skip → switch to a different pool.
    policy = _policy()
    effective = resolve_effective_route(policy, profile_id="default", adapter_id="telegram", channel_id="t-1")
    backup = policy.catalog.resolve("backup")
    context, _, recorder, agent, turn_route = _turn_for(effective.route, profile_id="default")

    with _turn_route_binding(turn_route, agent):
        _issue_main(agent, {"model": effective.route.model,
                            "messages": [dict(m) for m in SYSTEM_MESSAGES], "tools": []})
        assert record_definitive_budget_exclusion(_classified(FailoverReason.billing, 402)) is True
        plan = plan_retry(
            outcome=classify_route_outcome(_classified(FailoverReason.billing, 402)),
            failed_route=effective.route, failed_route_ref=effective.route_ref,
            permitted_alternatives=(("route-sindri", _nan_route("qwen-3.8-flash")), ("backup", backup)),
            excluded_pool_ids=PoolExclusionStore().excluded_pools(effective.epoch))
    assert plan.action is RetryAction.SWITCH_ROUTE and plan.route_ref == "backup"
    assert recorder.calls[0]["model"] == "deepseek-v4-flash"


# ── A7: source-to-wire stream/non-stream, privacy, network isolation ──────

@pytest.mark.parametrize("disable_streaming,expected_stream", [(False, True), (True, None)],
                         ids=["stream", "non-stream"])
def test_main_wire_uses_bound_model_and_matching_stream_flag(disable_streaming, expected_stream):
    route = _nan_route("deepseek-v4-flash")
    _, _, recorder, agent, turn_route = _turn_for(route, disable_streaming=disable_streaming)
    with _turn_route_binding(turn_route, agent):
        _issue_main(agent, {"model": route.model, "messages": [dict(m) for m in SYSTEM_MESSAGES],
                            "tools": []})
    assert recorder.calls[0]["model"] == route.model
    assert recorder.calls[0].get("stream") == expected_stream


def test_main_and_aux_share_one_route_and_stream_shapes(monkeypatch, traces):
    route = _nan_route("deepseek-v4-flash")
    _, _, recorder, agent, turn_route = _turn_for(route)
    with _turn_route_binding(turn_route, agent):
        _issue_main(agent, {"model": route.model, "messages": [dict(m) for m in SYSTEM_MESSAGES],
                            "tools": []})
        _triage_llm().complete([dict(m) for m in SYSTEM_MESSAGES], task="cognitive_triage")
    assert [c["model"] for c in recorder.calls] == [route.model, route.model]
    assert recorder.calls[0].get("stream") is True   # agent streams
    assert recorder.calls[1]["stream"] is False      # Pre-Lector triage never streams
    assert current_turn_route() is None
    events = _trace_events(traces)
    assert [e["request_kind"] for e in events] == ["main", "aux"]
    assert len({e["turn_id"] for e in events}) == 1  # one opaque correlation per turn


def test_matrix_covers_at_least_two_agents_and_multiple_channels():
    policy = _policy(fleet_default="fleet-default",
                     channels={"default": {"discord": {"42": "channel-ragnar-discord"}}})
    agents = {"default", "roshi", "sindri"}
    models = set()
    for adapter in CHANNELS:
        for profile in agents:
            channel_id = "42" if (profile == "default" and adapter == "discord") else f"{adapter}-c"
            models.add(resolve_effective_route(
                policy, profile_id=profile, adapter_id=adapter, channel_id=channel_id).route.model)
    assert len(agents) >= 2
    assert "deepseek-v4-flash" in models and "qwen-3.8-flash" in models


def test_route_only_privacy_across_matrix_and_no_socket_opened(monkeypatch, traces, home):
    opened = []

    def _no_socket(*args, **kwargs):
        opened.append(args)
        raise AssertionError("F08 matrix must never open a real socket")

    monkeypatch.setattr(socket, "socket", _no_socket)
    monkeypatch.setattr(socket, "create_connection", _no_socket)

    policy = _policy()
    for profile in ("default", "roshi", "sindri"):
        effective = resolve_effective_route(policy, profile_id=profile, adapter_id="telegram",
                                           channel_id="t-1")
        _, _, recorder, agent, turn_route, = _turn_for(effective.route, profile_id=profile)
        with _turn_route_binding(turn_route, agent):
            _issue_main(agent, {"model": effective.route.model,
                                "messages": [dict(m) for m in SYSTEM_MESSAGES], "tools": []})
            _triage_llm().complete([dict(m) for m in SYSTEM_MESSAGES], task="cognitive_triage")
            record_definitive_budget_exclusion(_classified())

    assert opened == []  # network disabled for the whole matrix walk
    wire_dump = json.dumps([c for c in recorder.calls], sort_keys=True, default=str)
    trace_dump = "\n".join(r.getMessage() for r in traces.records if r.name == TRACE_LOGGER_NAME)
    for sentinel in (SENTINEL_KEY, SENTINEL_RESPONSE, SENTINEL_USER_ID, SENTINEL_ERROR):
        assert sentinel not in trace_dump
    # The bound route's own model label legitimately rides the wire payload; the credential,
    # the provider response body, the user id, and the raw error never do.
    assert SENTINEL_KEY not in wire_dump
    assert SENTINEL_USER_ID not in wire_dump
    for event in _trace_events(traces):
        assert set(event) == set(EVENT_KEYS)
