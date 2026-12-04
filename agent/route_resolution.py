"""Per-turn resolution of a fleet-validated route policy.

This module selects catalog identities only. Credential acquisition and request transport stay
with the existing provider runtime; a caller must not layer a route identity over a different
credential tuple.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from typing import Any

from hermes_cli.route_policy import Route, RouteConfigurationError


class RouteSelectionError(ValueError):
    """The explicit route policy cannot be safely applied to this turn."""

    def __init__(self, code: str) -> None:
        self.code = code
        super().__init__(code)


@dataclass(frozen=True)
class RouteSelectionIntent:
    """Trusted action metadata presented to the selection constructor."""

    route_ref: str
    actor: str
    profile_id: str
    adapter_id: str
    channel_id: str
    conversation_session_id: str
    explicit_action: bool
    authorized: bool = False
    one_turn: bool = False


@dataclass(frozen=True)
class RouteSelection:
    """Internal `/model` selection provenance, scoped to one conversation and route identity."""

    route_ref: str
    actor: str
    profile_id: str
    adapter_id: str
    channel_id: str
    conversation_session_id: str
    policy_revision: str
    fingerprint: str
    one_turn: bool = False
    authorized: bool = False

    def __post_init__(self) -> None:
        if self.actor not in {"user", "staff"}:
            raise RouteSelectionError("invalid_selection_actor")
        if self.actor == "staff" and self.authorized is not True:
            raise RouteSelectionError("unauthorized_staff_selection")
        for name in (
            "route_ref", "profile_id", "adapter_id", "channel_id", "conversation_session_id",
            "policy_revision", "fingerprint",
        ):
            value = getattr(self, name)
            if not isinstance(value, str) or not value.strip():
                raise RouteSelectionError(f"invalid_selection_{name}")


@dataclass(frozen=True)
class EffectiveRoute:
    """A resolved per-turn route identity and the policy version that selected it."""

    route_ref: str
    route: Route
    epoch: str
    fingerprint: str
    source: str
    selection_invalidated: bool = False
    one_turn_selection: bool = False


def _policy_revision(policy: Any) -> str:
    schema = getattr(policy, "schema_version", None)
    epoch = getattr(policy, "policy_epoch", None)
    if isinstance(schema, bool) or not isinstance(schema, int) or schema < 1:
        raise RouteSelectionError("invalid_route_policy_revision")
    if isinstance(epoch, bool) or not isinstance(epoch, int) or epoch < 0:
        raise RouteSelectionError("invalid_route_policy_revision")
    return f"{schema}:{epoch}"


def _route_identity(route: Route) -> dict[str, str | None]:
    return {
        "provider": route.provider,
        "model": route.model,
        "base_url": route.base_url,
        "protocol": route.protocol,
        "account_pool_id": route.account_pool_id,
    }


def policy_fingerprint(
    policy: Any,
    *,
    profile_id: str,
    adapter_id: str,
    channel_id: str,
    route_ref: str,
) -> str:
    """Fingerprint the scoped decision, revision, and complete credential-free route identity."""
    catalog = getattr(policy, "catalog", None)
    if catalog is None:
        raise RouteSelectionError("invalid_route_policy")
    try:
        route = catalog.resolve(route_ref)
    except RouteConfigurationError:
        raise RouteSelectionError("invalid_route_policy_reference") from None
    channels = getattr(policy, "channels", {})
    profile_channels = channels.get(profile_id, {}) if profile_id else {}
    scoped = {
        "revision": _policy_revision(policy),
        "mode": getattr(policy, "mode", None),
        "profile": profile_id,
        "adapter": adapter_id,
        "channel": channel_id,
        "channel_ref": profile_channels.get(adapter_id, {}).get(channel_id),
        "profile_ref": getattr(policy, "profiles", {}).get(profile_id),
        "fleet_ref": getattr(policy, "fleet_default", None),
        "selected_ref": route_ref,
        "route": _route_identity(route),
    }
    encoded = json.dumps(scoped, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def create_route_selection(
    policy: Any,
    route_ref: str | RouteSelectionIntent,
    *,
    profile_id: str = "",
    adapter_id: str = "",
    channel_id: str = "",
    conversation_session_id: str = "",
    actor: str = "",
    authorized: bool = False,
    one_turn: bool = False,
) -> RouteSelection:
    """Create a catalog-backed choice from a trusted explicit event, never from message text."""
    if isinstance(route_ref, RouteSelectionIntent):
        intent = route_ref
        if intent.explicit_action is not True:
            raise RouteSelectionError("selection_not_explicit")
        route_ref = intent.route_ref
        profile_id = intent.profile_id
        adapter_id = intent.adapter_id
        channel_id = intent.channel_id
        conversation_session_id = intent.conversation_session_id
        actor = intent.actor
        authorized = intent.authorized
        one_turn = intent.one_turn
    if actor not in {"user", "staff"}:
        raise RouteSelectionError("invalid_selection_actor")
    if actor == "staff" and authorized is not True:
        raise RouteSelectionError("unauthorized_staff_selection")
    if not isinstance(conversation_session_id, str) or not conversation_session_id.strip():
        raise RouteSelectionError("invalid_selection_session")
    try:
        policy.catalog.resolve(route_ref)
    except (AttributeError, RouteConfigurationError):
        raise RouteSelectionError("invalid_selection_reference") from None
    return RouteSelection(
        route_ref=route_ref,
        actor=actor,
        profile_id=profile_id,
        adapter_id=adapter_id,
        channel_id=channel_id,
        conversation_session_id=conversation_session_id,
        policy_revision=_policy_revision(policy),
        fingerprint=policy_fingerprint(
            policy, profile_id=profile_id, adapter_id=adapter_id, channel_id=channel_id,
            route_ref=route_ref,
        ),
        one_turn=one_turn,
        authorized=authorized,
    )


def resolve_effective_route(
    policy: Any,
    *,
    profile_id: str,
    adapter_id: str,
    channel_id: str,
    conversation_session_id: str | None = None,
    selection: RouteSelection | None = None,
) -> EffectiveRoute:
    """Resolve current session > exact profile/adapter/channel > profile > fleet.

    The policy shape is the immutable parsed F02 ``RoutePolicy``. Resolution is intentionally
    repeated at each turn boundary: policy edits and changed offer maps cannot leave a cached route
    active. A session choice is accepted only when its full scope, live conversation ID, policy
    revision, and normalized route fingerprint still match.
    """
    revision = _policy_revision(policy)
    catalog = getattr(policy, "catalog", None)
    if catalog is None:
        raise RouteSelectionError("invalid_route_policy")
    epoch = str(policy.policy_epoch)
    profile = profile_id.strip() if isinstance(profile_id, str) else ""
    adapter = adapter_id.strip() if isinstance(adapter_id, str) else ""
    channel = channel_id.strip() if isinstance(channel_id, str) else ""
    conversation_id = (conversation_session_id.strip()
                       if isinstance(conversation_session_id, str) else "")

    invalidated = False
    if selection is not None:
        if not isinstance(selection, RouteSelection):
            raise RouteSelectionError("invalid_selection_provenance")
        scope_matches = (
            bool(conversation_id)
            and selection.conversation_session_id == conversation_id
            and selection.profile_id == profile
            and selection.adapter_id == adapter
            and selection.channel_id == channel
            and selection.policy_revision == revision
        )
        try:
            fingerprint = policy_fingerprint(
                policy, profile_id=profile, adapter_id=adapter, channel_id=channel,
                route_ref=selection.route_ref,
            )
            fingerprint_matches = fingerprint == selection.fingerprint
            selected_route = catalog.resolve(selection.route_ref)
        except RouteSelectionError:
            fingerprint_matches = False
            selected_route = None
        except RouteConfigurationError:
            fingerprint_matches = False
            selected_route = None
        if scope_matches and fingerprint_matches and selected_route is not None:
            return EffectiveRoute(
                selection.route_ref, selected_route, epoch, fingerprint, "session",
                one_turn_selection=selection.one_turn,
            )
        invalidated = True

    channels = getattr(policy, "channels", {})
    profile_channels = channels.get(profile, {}) if profile else {}
    channel_ref = profile_channels.get(adapter, {}).get(channel) if adapter and channel else None
    candidates = (
        (channel_ref, "channel"),
        (getattr(policy, "profiles", {}).get(profile), "profile"),
        (getattr(policy, "fleet_default", None), "fleet"),
    )
    for route_ref, source in candidates:
        if route_ref is None:
            continue
        try:
            route = catalog.resolve(route_ref)
        except RouteConfigurationError:
            raise RouteSelectionError("invalid_route_policy_reference") from None
        return EffectiveRoute(
            route_ref, route, epoch,
            policy_fingerprint(
                policy, profile_id=profile, adapter_id=adapter, channel_id=channel,
                route_ref=route_ref,
            ),
            source, invalidated,
        )
    raise RouteSelectionError("missing_effective_route")
