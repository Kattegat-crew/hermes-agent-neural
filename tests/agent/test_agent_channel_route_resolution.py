from __future__ import annotations

from types import SimpleNamespace

import pytest

from agent.route_resolution import (
    RouteSelectionIntent,
    RouteSelection,
    RouteSelectionError,
    create_route_selection,
    policy_fingerprint,
    resolve_effective_route,
)
from gateway.run_turn_prepare import apply_route_policy_to_runtime
from gateway.run_turn_prepare import GatewayTurnPrepareMixin
from gateway.session_state import SessionState
from hermes_cli.route_policy import Route, RouteCatalog


def _policy():
    routes = {
        name: Route("provider", name, "https://api.example/v1", "openai", "pool-a")
        for name in ("fleet", "profile", "channel", "selected")
    }
    return SimpleNamespace(
        schema_version=1,
        policy_epoch=7,
        mode="compatibility",
        failover_enabled=False,
        catalog=RouteCatalog(routes),
        account_pools=("pool-a",),
        fleet_default="fleet",
        profiles={"ragnar": "profile", "roshi": "fleet"},
        channels={"ragnar": {"discord": {"42": "channel"}},
                  "roshi": {"discord": {"42": "fleet"}}},
        permitted_alternatives={},
        auxiliary_default="inherit_primary",
        auxiliary_exceptions={},
    )


def test_route_resolution_applies_session_channel_profile_then_fleet_precedence():
    policy = _policy()

    user_choice = resolve_effective_route(
        policy, profile_id="ragnar", adapter_id="discord", channel_id="42",
        conversation_session_id="session-a",
        selection=create_route_selection(
            policy, "selected", profile_id="ragnar", adapter_id="discord", channel_id="42",
            conversation_session_id="session-a", actor="user",
        ),
    )
    channel = resolve_effective_route(policy, profile_id="ragnar", adapter_id="discord", channel_id="42")
    profile = resolve_effective_route(policy, profile_id="ragnar", adapter_id="slack", channel_id="9")
    fleet = resolve_effective_route(policy, profile_id="unknown", adapter_id="slack", channel_id="9")

    assert (user_choice.route_ref, channel.route_ref, profile.route_ref, fleet.route_ref) == (
        "selected", "channel", "profile", "fleet"
    )
    assert channel.route.provider == "provider"
    assert channel.route.base_url == "https://api.example/v1"
    assert channel.route.protocol == "openai"
    assert channel.route.account_pool_id == "pool-a"
    assert channel.epoch == "7"
    authorized_staff = resolve_effective_route(
        policy, profile_id="ragnar", adapter_id="discord", channel_id="42",
        conversation_session_id="session-a",
        selection=create_route_selection(
            policy, "selected", profile_id="ragnar", adapter_id="discord", channel_id="42",
            conversation_session_id="session-a", actor="staff", authorized=True,
        ),
    )
    assert authorized_staff.source == "session"


def test_route_resolution_rejects_unauthorized_staff_and_stale_or_unknown_selection():
    policy = _policy()
    with pytest.raises(RouteSelectionError):
        create_route_selection(
            policy, "selected", profile_id="ragnar", adapter_id="discord", channel_id="42",
            conversation_session_id="session-a", actor="staff",
        )

    stale = resolve_effective_route(
        policy, profile_id="ragnar", adapter_id="discord", channel_id="42",
        conversation_session_id="session-a",
        selection=RouteSelection(
            "removed", actor="user", profile_id="ragnar", adapter_id="discord", channel_id="42",
            conversation_session_id="session-a", policy_revision="1:7", fingerprint="stale",
        ),
    )
    old_session = resolve_effective_route(
        policy, profile_id="ragnar", adapter_id="discord", channel_id="42",
        conversation_session_id="session-b",
        selection=create_route_selection(
            policy, "selected", profile_id="ragnar", adapter_id="discord", channel_id="42",
            conversation_session_id="session-a", actor="user",
        ),
    )
    assert stale.route_ref == "channel"
    assert stale.selection_invalidated is True
    assert old_session.route_ref == "channel"
    assert old_session.selection_invalidated is True


def test_route_resolution_is_recomputed_for_profile_and_policy_changes():
    policy = _policy()
    first = resolve_effective_route(policy, profile_id="ragnar", adapter_id="slack", channel_id="9")
    original_fingerprint = policy_fingerprint(
        policy, profile_id="ragnar", adapter_id="slack", channel_id="9", route_ref="profile"
    )
    policy.profiles = {"ragnar": "fleet", "roshi": "fleet"}
    changed = resolve_effective_route(policy, profile_id="ragnar", adapter_id="slack", channel_id="9")
    changed_fingerprint = policy_fingerprint(
        policy, profile_id="ragnar", adapter_id="slack", channel_id="9", route_ref="profile"
    )
    isolated = resolve_effective_route(policy, profile_id="roshi", adapter_id="discord", channel_id="42")

    assert first.route_ref == "profile"
    assert changed.route_ref == "fleet"
    assert isolated.route_ref == "fleet"
    assert original_fingerprint != changed_fingerprint


def test_same_epoch_pool_identity_change_invalidates_current_session_selection():
    policy = _policy()
    selection = create_route_selection(
        policy, "selected", profile_id="ragnar", adapter_id="discord", channel_id="42",
        conversation_session_id="conversation-a", actor="user",
    )
    policy.catalog = RouteCatalog({
        **dict(policy.catalog.routes),
        "selected": Route("provider", "selected", "https://api.example/v1", "openai", "pool-b"),
    })

    result = resolve_effective_route(
        policy, profile_id="ragnar", adapter_id="discord", channel_id="42",
        conversation_session_id="conversation-a", selection=selection,
    )

    assert result.route_ref == "channel"
    assert result.selection_invalidated is True


def test_untrusted_chat_provenance_cannot_create_a_route_selection():
    policy = _policy()
    with pytest.raises(RouteSelectionError, match="invalid_selection_actor"):
        create_route_selection(
            policy, RouteSelectionIntent(
                route_ref="selected", actor="chat", profile_id="ragnar", adapter_id="discord",
                channel_id="42", conversation_session_id="conversation-a", explicit_action=True,
            ),
        )

    with pytest.raises(RouteSelectionError, match="selection_not_explicit"):
        create_route_selection(
            policy, RouteSelectionIntent(
                route_ref="selected", actor="user", profile_id="ragnar", adapter_id="discord",
                channel_id="42", conversation_session_id="conversation-a", explicit_action=False,
            ),
        )


def test_gateway_route_policy_seam_changes_model_only_when_credential_tuple_matches():
    context = resolve_effective_route(
        _policy(), profile_id="ragnar", adapter_id="discord", channel_id="42"
    )
    runtime = {"provider": "provider", "base_url": "https://api.example/v1", "api_mode": "chat_completions",
               "api_key": "private", "credential_pool": "pool-a"}

    model, actual_runtime = apply_route_policy_to_runtime("legacy", runtime, context)

    assert model == "channel"
    assert actual_runtime is runtime
    assert actual_runtime["api_key"] == "private"


def test_gateway_route_policy_resolves_a_different_provider_without_reusing_current_key(monkeypatch):
    import gateway.run as gateway_run

    context = resolve_effective_route(
        _policy(), profile_id="ragnar", adapter_id="discord", channel_id="42"
    )
    target = {
        "provider": "provider", "requested_provider": "provider",
        "base_url": "https://api.example/v1", "api_mode": "chat_completions",
        "api_key": "target-secret", "credential_pool": "pool-a",
    }
    seen = []

    def resolve(provider, *, target_model=None):
        seen.append((provider, target_model))
        return dict(target)

    monkeypatch.setattr(gateway_run, "_resolve_runtime_agent_kwargs_for_provider", resolve)
    model, runtime = apply_route_policy_to_runtime(
        "legacy",
        {"provider": "legacy-provider", "base_url": "https://legacy.example/v1",
         "api_mode": "chat_completions", "api_key": "legacy-secret", "credential_pool": "pool-old"},
        context,
    )

    assert seen == [("provider", "channel")]
    assert model == "channel"
    assert runtime["api_key"] == "target-secret"
    assert runtime["credential_pool"] == "pool-a"


def test_gateway_route_context_is_nonsecret_and_does_not_change_runtime_identity(monkeypatch):
    import gateway.run as gateway_run
    import gateway.session_policy as session_policy
    import gateway.session_identity as session_identity

    monkeypatch.setattr(gateway_run, "_resolve_gateway_model", lambda config: "legacy")
    monkeypatch.setattr(gateway_run, "_resolve_runtime_agent_kwargs", lambda: {
        "provider": "provider", "base_url": "https://api.example/v1", "api_mode": "chat_completions",
        "api_key": "synthetic-secret", "credential_pool": "pool-a",
    })
    monkeypatch.setattr(session_policy, "policy_for_source", lambda runner, source: None)
    monkeypatch.setattr(session_identity, "identity_of", lambda source: SimpleNamespace(runtime_profile="ragnar"))
    source = SimpleNamespace(profile="ragnar", platform="discord", chat_id="42")
    model, runtime = _TurnRunner(_policy())._resolve_session_agent_runtime(
        source=source, session_key="session-a", conversation_session_id="conversation-a"
    )

    route_context = runtime.pop("_agent_route_context")
    assert model == "channel"
    assert runtime["api_key"] == "synthetic-secret"
    assert route_context.metadata() == {
        "provider": "provider", "model": "channel", "base_url": "https://api.example/v1",
        "protocol": "openai", "epoch": "7", "account_pool_id": "pool-a",
    }
    assert "synthetic-secret" not in repr(route_context)


def test_gateway_route_policy_fails_closed_instead_of_mixing_endpoint_and_credentials():
    context = resolve_effective_route(
        _policy(), profile_id="ragnar", adapter_id="discord", channel_id="42"
    )

    with pytest.raises(RouteSelectionError):
        apply_route_policy_to_runtime(
            "legacy", {"provider": "provider", "base_url": "https://other.example/v1",
                       "api_mode": "chat_completions", "api_key": "private"}, context,
        )


def test_gateway_route_policy_requires_trusted_runtime_pool_binding():
    context = resolve_effective_route(
        _policy(), profile_id="ragnar", adapter_id="discord", channel_id="42"
    )

    with pytest.raises(RouteSelectionError, match="route_account_pool_unbound"):
        apply_route_policy_to_runtime(
            "legacy", {"provider": "provider", "base_url": "https://api.example/v1",
                       "api_mode": "chat_completions", "api_key": "private"}, context,
        )


def test_gateway_route_policy_does_not_guess_pool_identity_from_credential_pool_object():
    context = resolve_effective_route(
        _policy(), profile_id="ragnar", adapter_id="discord", channel_id="42"
    )

    with pytest.raises(RouteSelectionError, match="route_account_pool_unbound"):
        apply_route_policy_to_runtime(
            "legacy", {"provider": "provider", "base_url": "https://api.example/v1",
                       "api_mode": "chat_completions", "api_key": "private",
                       "credential_pool": object()}, context,
        )


class _TurnRunner(GatewayTurnPrepareMixin):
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

    def _profile_name_for_source(self, source):
        return "default"


def test_gateway_turn_entry_uses_injected_route_policy_and_keeps_legacy_when_absent(monkeypatch):
    import gateway.run as gateway_run
    import gateway.session_policy as session_policy

    monkeypatch.setattr(gateway_run, "_resolve_gateway_model", lambda config: "legacy")
    monkeypatch.setattr(gateway_run, "_resolve_runtime_agent_kwargs", lambda: {
        "provider": "provider", "base_url": "https://api.example/v1", "api_mode": "chat_completions",
        "api_key": "private", "credential_pool": "pool-a",
    })
    monkeypatch.setattr(session_policy, "policy_for_source", lambda runner, source: None)
    import gateway.session_identity as session_identity
    monkeypatch.setattr(session_identity, "identity_of", lambda source: SimpleNamespace(runtime_profile="ragnar"))
    source = SimpleNamespace(profile="ragnar", platform="discord", chat_id="42")

    legacy_model, legacy_runtime = _TurnRunner()._resolve_session_agent_runtime(
        source=source, session_key="session-a", conversation_session_id="session-a"
    )
    routed_model, routed_runtime = _TurnRunner(_policy())._resolve_session_agent_runtime(
        source=source, session_key="session-a", conversation_session_id="session-a"
    )

    assert legacy_model == "legacy"
    assert legacy_runtime["base_url"] == "https://api.example/v1"
    assert routed_model == "channel"
    assert {k: v for k, v in routed_runtime.items() if k != "_agent_route_context"} == legacy_runtime

    selected_runner = _TurnRunner(_policy())
    selected_runner._sessions["session-a"].conversation.route_selection = create_route_selection(
        _policy(), "selected", profile_id="ragnar", adapter_id="discord", channel_id="42",
        conversation_session_id="session-a", actor="user",
    )
    selected_model, selected_runtime = selected_runner._resolve_session_agent_runtime(
        source=source, session_key="session-a", conversation_session_id="session-a"
    )
    assert selected_model == "selected"
    assert {k: v for k, v in selected_runtime.items() if k != "_agent_route_context"} == legacy_runtime


def test_turn_context_session_entry_id_not_route_key_authorizes_selection(monkeypatch):
    import gateway.run as gateway_run
    import gateway.session_policy as session_policy
    import gateway.session_identity as session_identity

    monkeypatch.setattr(gateway_run, "_resolve_gateway_model", lambda config: "legacy")
    monkeypatch.setattr(gateway_run, "_resolve_runtime_agent_kwargs", lambda: {
        "provider": "provider", "base_url": "https://api.example/v1", "api_mode": "chat_completions",
        "api_key": "private", "credential_pool": "pool-a",
    })
    monkeypatch.setattr(session_policy, "policy_for_source", lambda runner, source: None)
    monkeypatch.setattr(session_identity, "identity_of", lambda source: SimpleNamespace(runtime_profile="ragnar"))
    source = SimpleNamespace(profile="ragnar", platform="discord", chat_id="42")
    runner = _TurnRunner(_policy())
    runner._sessions = {"route-key": SessionState()}
    state = runner._peek_session_state("route-key")
    state.turn.ctx = SimpleNamespace(session_key="route-key", session_id="db-session-17", source=source)
    state.conversation.route_selection = create_route_selection(
        _policy(), "selected", profile_id="ragnar", adapter_id="discord", channel_id="42",
        conversation_session_id="db-session-17", actor="user",
    )

    model, _ = runner._resolve_session_agent_runtime(
        source=source, session_key="route-key", conversation_session_id=None,
    )

    assert model == "selected"


def test_gateway_turn_entry_resolves_launch_authority_once_when_policy_is_injected(monkeypatch):
    import gateway.run as gateway_run
    import gateway.session_policy as session_policy
    import gateway.session_identity as session_identity

    calls = []
    monkeypatch.setattr(gateway_run, "_resolve_gateway_model", lambda config: "legacy")
    monkeypatch.setattr(gateway_run, "_resolve_runtime_agent_kwargs", lambda: {
        "provider": "provider", "base_url": "https://api.example/v1", "api_mode": "chat_completions",
        "api_key": "private", "credential_pool": "pool-a",
    })
    monkeypatch.setattr(session_policy, "policy_for_source", lambda runner, source: calls.append(source) or None)
    monkeypatch.setattr(session_identity, "identity_of", lambda source: SimpleNamespace(runtime_profile="ragnar"))

    _TurnRunner(_policy())._resolve_session_agent_runtime(
        source=SimpleNamespace(profile="ragnar", platform="discord", chat_id="42"),
        session_key="session-a", conversation_session_id="conversation-a",
    )

    assert len(calls) == 1


def test_gateway_turn_entry_applies_policy_after_cached_session_route_early_return(monkeypatch):
    import gateway.run as gateway_run
    import gateway.session_policy as session_policy
    import gateway.session_identity as session_identity

    monkeypatch.setattr(gateway_run, "_resolve_gateway_model", lambda config: "legacy")
    monkeypatch.setattr(session_policy, "policy_for_source", lambda runner, source: None)
    monkeypatch.setattr(session_identity, "identity_of", lambda source: SimpleNamespace(runtime_profile="ragnar"))
    source = SimpleNamespace(profile="ignored-source-profile", platform="discord", chat_id="42")
    runner = _TurnRunner(_policy())
    runner._sessions["session-a"].conversation.model_override = {
        "model": "cached", "provider": "provider", "base_url": "https://api.example/v1",
        "api_mode": "chat_completions", "api_key": "private", "credential_pool": "pool-a",
    }

    model, runtime = runner._resolve_session_agent_runtime(
        source=source, session_key="session-a", conversation_session_id="conversation-88"
    )

    assert model == "channel"
    assert runtime["provider"] == "provider"
    assert runtime["api_key"] == "private"


def test_gateway_turn_entry_applies_policy_after_managed_oauth_resolution_early_return(monkeypatch):
    import gateway.run as gateway_run
    import gateway.session_policy as session_policy
    import gateway.session_identity as session_identity
    import gateway.run_turn_prepare as run_turn_prepare

    monkeypatch.setattr(gateway_run, "_resolve_gateway_model", lambda config: "legacy")
    monkeypatch.setattr(run_turn_prepare, "_session_override_uses_managed_oauth", lambda override: True)
    def resolve_oauth_runtime(override, managed_oauth):
        override.update(api_key="rotated-secret", credential_pool="pool-a")
        return {
            "provider": "provider", "base_url": "https://api.example/v1", "api_mode": "chat_completions",
            "api_key": "rotated-secret", "credential_pool": "pool-a",
        }
    monkeypatch.setattr(run_turn_prepare, "_resolve_session_override_runtime", resolve_oauth_runtime)
    monkeypatch.setattr(session_policy, "policy_for_source", lambda runner, source: None)
    monkeypatch.setattr(session_identity, "identity_of", lambda source: SimpleNamespace(runtime_profile="ragnar"))
    source = SimpleNamespace(profile="ragnar", platform="discord", chat_id="42")
    runner = _TurnRunner(_policy())
    runner._sessions["session-a"].conversation.model_override = {
        "model": "cached", "provider": "provider", "base_url": "https://api.example/v1",
        "api_mode": "chat_completions", "api_key": "old-secret", "credential_pool": "pool-a",
    }

    model, runtime = runner._resolve_session_agent_runtime(
        source=source, session_key="session-a", conversation_session_id="conversation-88"
    )

    assert model == "channel"
    assert runtime["api_key"] == "rotated-secret"
    assert runtime["credential_pool"] == "pool-a"


def test_gateway_turn_entry_requires_identity_and_explicit_conversation_id_for_session_choice(monkeypatch):
    import gateway.run as gateway_run
    import gateway.session_policy as session_policy
    import gateway.session_identity as session_identity

    monkeypatch.setattr(gateway_run, "_resolve_gateway_model", lambda config: "legacy")
    monkeypatch.setattr(gateway_run, "_resolve_runtime_agent_kwargs", lambda: {
        "provider": "provider", "base_url": "https://api.example/v1", "api_mode": "chat_completions",
        "api_key": "private", "credential_pool": "pool-a",
    })
    monkeypatch.setattr(session_policy, "policy_for_source", lambda runner, source: None)
    source = SimpleNamespace(profile="ragnar", platform="discord", chat_id="42")
    policy = _policy()
    runner = _TurnRunner(policy)
    runner._sessions["session-a"].conversation.route_selection = create_route_selection(
        policy, "selected", profile_id="ragnar", adapter_id="discord", channel_id="42",
        # Deliberately equals the route key: only an explicit conversation ID can authorize it.
        conversation_session_id="session-a", actor="user",
    )
    monkeypatch.setattr(session_identity, "identity_of", lambda source: SimpleNamespace(runtime_profile="ragnar"))

    # A channel/session key is not itself authority for a stale current-session selection.
    model, _runtime = runner._resolve_session_agent_runtime(source=source, session_key="session-a")
    assert model == "channel"
    assert runner._sessions["session-a"].conversation.route_selection is None

    monkeypatch.setattr(session_identity, "identity_of", lambda source: None)
    with pytest.raises(RouteSelectionError, match="routing_identity_unavailable"):
        runner._resolve_session_agent_runtime(
            source=source, session_key="session-a", conversation_session_id="conversation-88"
        )


def test_gateway_turn_entry_uses_only_the_active_turn_context_session_id(monkeypatch):
    import gateway.run as gateway_run
    import gateway.session_policy as session_policy
    import gateway.session_identity as session_identity

    monkeypatch.setattr(gateway_run, "_resolve_gateway_model", lambda config: "legacy")
    monkeypatch.setattr(gateway_run, "_resolve_runtime_agent_kwargs", lambda: {
        "provider": "provider", "base_url": "https://api.example/v1", "api_mode": "chat_completions",
        "api_key": "private", "credential_pool": "pool-a",
    })
    monkeypatch.setattr(session_policy, "policy_for_source", lambda runner, source: None)
    monkeypatch.setattr(session_identity, "identity_of", lambda source: SimpleNamespace(runtime_profile="ragnar"))
    source = SimpleNamespace(profile="ragnar", platform="discord", chat_id="42")
    policy = _policy()
    runner = _TurnRunner(policy)
    runner._sessions["session-a"].conversation.route_selection = create_route_selection(
        policy, "selected", profile_id="ragnar", adapter_id="discord", channel_id="42",
        conversation_session_id="conversation-88", actor="user",
    )
    runner._sessions["session-a"].turn.ctx = SimpleNamespace(
        session_key="session-a", session_id="conversation-88", source=source,
    )

    model, _runtime = runner._resolve_session_agent_runtime(source=source, session_key="session-a")

    assert model == "selected"


def test_gateway_turn_entry_uses_routing_identity_profile_not_source_profile(monkeypatch):
    import gateway.run as gateway_run
    import gateway.session_policy as session_policy
    import gateway.session_identity as session_identity

    monkeypatch.setattr(gateway_run, "_resolve_gateway_model", lambda config: "legacy")
    monkeypatch.setattr(gateway_run, "_resolve_runtime_agent_kwargs", lambda: {
        "provider": "provider", "base_url": "https://api.example/v1", "api_mode": "chat_completions",
        "api_key": "private", "credential_pool": "pool-a",
    })
    monkeypatch.setattr(session_policy, "policy_for_source", lambda runner, source: None)
    monkeypatch.setattr(session_identity, "identity_of", lambda source: SimpleNamespace(runtime_profile="roshi"))
    runner = _TurnRunner(_policy())
    source = SimpleNamespace(profile="ragnar", platform="discord", chat_id="42")

    model, _runtime = runner._resolve_session_agent_runtime(
        source=source, session_key="session-a", conversation_session_id="conversation-88"
    )

    assert model == "fleet"


def test_gateway_turn_entry_clears_old_epoch_selection_and_fails_closed_on_route_mismatch(monkeypatch):
    import gateway.run as gateway_run
    import gateway.session_policy as session_policy

    monkeypatch.setattr(gateway_run, "_resolve_gateway_model", lambda config: "legacy")
    monkeypatch.setattr(gateway_run, "_resolve_runtime_agent_kwargs", lambda: {
        "provider": "provider", "base_url": "https://api.example/v1", "api_mode": "chat_completions",
        "api_key": "private", "credential_pool": "pool-a",
    })
    monkeypatch.setattr(session_policy, "policy_for_source", lambda runner, source: None)
    import gateway.session_identity as session_identity
    monkeypatch.setattr(session_identity, "identity_of", lambda source: SimpleNamespace(runtime_profile="ragnar"))
    source = SimpleNamespace(profile="ragnar", platform="discord", chat_id="42")
    policy = _policy()
    runner = _TurnRunner(policy)
    runner._sessions["session-a"].conversation.route_selection = create_route_selection(
        policy, "selected", profile_id="ragnar", adapter_id="discord", channel_id="42",
        conversation_session_id="session-a", actor="user",
    )
    policy.catalog = RouteCatalog({
        "fleet": Route("provider", "fleet", "https://api.example/v1", "openai", "pool-a"),
        "profile": Route("provider", "profile", "https://api.example/v1", "openai", "pool-a"),
        "channel": Route("provider", "channel", "https://api.example/v1", "openai", "pool-a"),
        "selected": Route("provider", "selected", "https://api.changed/v1", "openai", "pool-a"),
    })

    model, _runtime = runner._resolve_session_agent_runtime(
        source=source, session_key="session-a", conversation_session_id="session-a"
    )

    assert model == "channel"
    assert runner._sessions["session-a"].conversation.route_selection is None

    policy.catalog = RouteCatalog({
        "channel": Route("provider", "channel", "https://other.example/v1", "openai", "pool-a"),
        "profile": Route("provider", "profile", "https://other.example/v1", "openai", "pool-a"),
        "fleet": Route("provider", "fleet", "https://other.example/v1", "openai", "pool-a"),
        "selected": Route("provider", "selected", "https://other.example/v1", "openai", "pool-a"),
    })
    with pytest.raises(RouteSelectionError, match="route_target_credential_unavailable"):
        _TurnRunner(policy)._resolve_session_agent_runtime(
            source=source, session_key="session-a", conversation_session_id="session-a"
        )


def test_injected_catalog_policy_refuses_to_override_local_launch_authority(monkeypatch):
    import gateway.session_policy as session_policy
    import gateway.run_turn_prepare as run_turn_prepare

    monkeypatch.setattr(session_policy, "policy_for_source", lambda runner, source: object())
    monkeypatch.setattr(run_turn_prepare, "_resolve_policy_agent_runtime", lambda runner, policy, fallback, record_notice=True: (
        "local-authorized", {"provider": "local", "base_url": "https://tenant.example/v1",
                             "api_mode": "chat_completions", "api_key": "tenant-key"}
    ))
    source = SimpleNamespace(platform="local")

    legacy_model, legacy_runtime = _TurnRunner()._resolve_session_agent_runtime(
        source=source, session_key="local-session"
    )
    assert legacy_model == "local-authorized"
    assert legacy_runtime["base_url"] == "https://tenant.example/v1"

    with pytest.raises(RouteSelectionError, match="launch_policy_route_binding_required"):
        _TurnRunner(_policy())._resolve_session_agent_runtime(
            source=source, session_key="local-session", conversation_session_id="local-conversation"
        )
