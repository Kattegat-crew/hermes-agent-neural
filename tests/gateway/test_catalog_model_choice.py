from types import SimpleNamespace

import pytest

from agent.route_resolution import resolve_effective_route
from gateway.slash_commands_model import GatewayModelCommandsMixin
from gateway.session_state import SessionState
from hermes_cli.route_policy import Route, RouteCatalog


def _policy():
    return SimpleNamespace(
        schema_version=1, policy_epoch=3, mode="strict",
        catalog=RouteCatalog({"blue": Route("p", "blue-model", "https://api.example/v1", "openai")}),
        channels={}, profiles={"profile-a": "blue"}, fleet_default="blue",
    )


class _Runner(GatewayModelCommandsMixin):
    def __init__(self):
        self._agent_route_policy = _policy()
        self._session_model_overrides = {}
        self._sessions = {"route-key": SessionState()}
        self.config = SimpleNamespace(multiplex_profiles=False)
        self.async_session_store = SimpleNamespace(get_or_create_session=self._get_session)

    async def _get_session(self, source):
        return SimpleNamespace(session_id="conversation-1")

    def _model_switch_lock(self):
        from contextlib import nullcontext
        return nullcontext()

    def _normalize_source_for_session_key(self, source):
        return source

    def _session_key_for_source(self, source):
        return "route-key"

    def _peek_session_state(self, key):
        return self._sessions.get(key)

    def _evict_cached_agent(self, key):
        pass

    def _cached_agent_for(self, key):
        return None

    def _typed_command_prefix_for(self, platform):
        return "/"


@pytest.mark.asyncio
async def test_catalog_model_command_selects_and_resets_only_live_conversation(monkeypatch):
    import gateway.session_identity as session_identity
    monkeypatch.setattr(session_identity, "identity_of", lambda source: SimpleNamespace(runtime_profile="profile-a"))
    runner = _Runner()
    source = SimpleNamespace(platform="discord", profile="profile-a", chat_id="42", user_id="u1")
    event = SimpleNamespace(source=source, get_command_args=lambda: "route:blue")
    # A catalog route command must not go through provider discovery or persist model defaults.
    reply = await runner._handle_model_command(event)
    selection = runner._sessions["route-key"].conversation.route_selection
    assert reply
    assert selection.route_ref == "blue"
    assert selection.conversation_session_id == "conversation-1"
    assert runner._session_model_overrides == {}

    route = resolve_effective_route(
        runner._agent_route_policy, profile_id="profile-a", adapter_id="discord", channel_id="42",
        conversation_session_id="conversation-1", selection=selection,
    )
    assert route.source == "session"

    event.get_command_args = lambda: "reset"
    await runner._handle_model_command(event)
    assert runner._sessions["route-key"].conversation.route_selection is None


@pytest.mark.asyncio
async def test_policy_mode_rejects_legacy_global_once_and_bare_model_syntax(monkeypatch):
    import gateway.session_identity as session_identity
    monkeypatch.setattr(session_identity, "identity_of", lambda source: SimpleNamespace(runtime_profile="profile-a"))
    runner = _Runner()
    source = SimpleNamespace(platform="discord", profile="profile-a", chat_id="42", user_id="u1")
    for args in ("--global route:blue", "route:blue --once", "provider/model", ""):
        event = SimpleNamespace(source=source, get_command_args=lambda args=args: args)
        reply = await runner._handle_model_command(event)
        assert "catalog" in reply.lower() or "route:" in reply.lower()
        assert runner._sessions["route-key"].conversation.route_selection is None
        assert runner._session_model_overrides == {}


@pytest.mark.asyncio
async def test_catalog_route_selection_requires_cost_guard_confirmation(monkeypatch):
    import gateway.session_identity as session_identity
    from hermes_cli.model_selection_guards import SelectionWarning
    from hermes_cli import model_selection_guards
    monkeypatch.setattr(session_identity, "identity_of", lambda source: SimpleNamespace(runtime_profile="profile-a"))
    monkeypatch.setattr(model_selection_guards, "combined_selection_warning", lambda *a, **k: SelectionWarning(
        kind="cost", title="Cost", model="blue-model", provider="p", message="confirm cost"))
    runner = _Runner()
    prompts = []

    async def request_slash_confirm(**kwargs):
        prompts.append(kwargs)
        return "Confirmation required."

    runner._request_slash_confirm = request_slash_confirm
    source = SimpleNamespace(platform="discord", profile="profile-a", chat_id="42", user_id="u1")
    reply = await runner._handle_model_command(SimpleNamespace(
        source=source, get_command_args=lambda: "route:blue"))
    assert reply == "Confirmation required."
    assert prompts and runner._sessions["route-key"].conversation.route_selection is None
    await prompts[0]["handler"]("unexpected")
    assert runner._sessions["route-key"].conversation.route_selection is None
    await prompts[0]["handler"]("once")
    assert runner._sessions["route-key"].conversation.route_selection.route_ref == "blue"
