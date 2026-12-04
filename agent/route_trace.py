"""Content-free route-decision observability (design §6 of ``agent-channel-model-routing``).

One structured JSON event per route decision/attempt, on the dedicated ``hermes.route_trace``
logger. The serialized key set is an exact allowlist: opaque turn correlation, profile/channel,
request kind, route epoch, provider/model, sanitized endpoint, protocol, stream flag, outcome,
candidate index, retry count, and a closed pool-decision vocabulary. Message/history/response
text, credentials, user identifiers, raw provider errors, and pool IDs are not inputs to this
module at all — the builder rejects unknown kwargs fail-closed, sanitizes the endpoint down to
``scheme://host[:port]/path``, and coerces every identifier through a non-echoing normalizer.

Standard library only; no telemetry transport, no new dependency.
"""

from __future__ import annotations

import json
import logging
import re
import uuid
from dataclasses import dataclass, fields
from typing import Any
from urllib.parse import urlsplit, urlunsplit

from agent.route_failover import RouteOutcomeKind
from agent.turn_route_binding import TurnRouteContext, current_turn_route

TRACE_LOGGER_NAME = "hermes.route_trace"
_trace_logger = logging.getLogger(TRACE_LOGGER_NAME)

# The exact serialized allowlist. Anything not named here cannot reach the event.
EVENT_KEYS: tuple[str, ...] = (
    "turn_id", "profile_id", "channel_id", "request_kind", "route_epoch", "provider", "model",
    "endpoint", "protocol", "stream", "outcome", "candidate_index", "retry_count", "pool_decision",
)

REQUEST_KINDS = frozenset({"main", "aux"})
OUTCOMES = frozenset({"selected"} | {kind.value for kind in RouteOutcomeKind})
POOL_DECISIONS = frozenset({"not_evaluated", "eligible", "ineligible", "excluded"})
_DEFAULT_POOL_DECISION = "not_evaluated"

_MAX_IDENTIFIER_CHARS = 64
_MAX_ENDPOINT_PATH_CHARS = 160
_OPAQUE_TURN_ID = re.compile(r"[0-9a-f]{32}")


@dataclass(frozen=True, repr=False)
class RouteTrace:
    """One serialized route-decision event. Values are already sanitized by ``build_route_trace``."""

    turn_id: str
    profile_id: str
    channel_id: str
    request_kind: str
    route_epoch: str
    provider: str
    model: str
    endpoint: str
    protocol: str
    stream: bool
    outcome: str
    candidate_index: int | None
    retry_count: int | None
    pool_decision: str

    def __repr__(self) -> str:
        return "RouteTrace(<redacted>)"

    def payload(self) -> dict[str, Any]:
        return {field.name: getattr(self, field.name) for field in fields(self)}


def _identifier(value: object) -> str:
    """Identifier-normalize: only whitespace/control-free strings survive, length-capped.

    Free text (prompt, error, PII) always contains whitespace or control characters, so a
    rejection here can never echo it — the value is dropped, not truncated into a leak."""
    if not isinstance(value, str):
        return ""
    cleaned = value.strip()
    if not cleaned or any(char.isspace() or ord(char) < 33 or ord(char) == 127 for char in cleaned):
        return ""
    return cleaned[:_MAX_IDENTIFIER_CHARS]


def _sanitize_endpoint(value: object) -> str:
    """``scheme://host[:port]/path`` only: userinfo, query, and fragment are dropped. Malformed
    input yields an empty string — never a partial echo of the original."""
    if not isinstance(value, str):
        return ""
    try:
        parts = urlsplit(value.strip())
        host = (parts.hostname or "").lower()
        port = parts.port
    except ValueError:
        return ""
    scheme = parts.scheme.lower()
    if scheme not in {"http", "https"} or not host:
        return ""
    netloc = f"{host}:{port}" if port else host
    path = "".join(char for char in (parts.path or "") if ord(char) > 32 and ord(char) != 127)
    return urlunsplit((scheme, netloc, path[:_MAX_ENDPOINT_PATH_CHARS], "", ""))


def _opaque_turn_id(value: object) -> str:
    """Accept only a fresh opaque correlation id; anything else (session/message-shaped) is
    replaced with a new ``uuid4().hex`` instead of being serialized."""
    if isinstance(value, str) and _OPAQUE_TURN_ID.fullmatch(value):
        return value
    return uuid.uuid4().hex


def _closed(value: object, vocabulary: frozenset[str], fallback: str) -> str:
    normalized = _identifier(value).lower()
    return normalized if normalized in vocabulary else fallback


def _count(value: object) -> int | None:
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    return value if 0 <= value <= 1_000_000 else None


def build_route_trace(
    *,
    turn_id: str | None = None,
    profile_id: str = "",
    channel_id: str = "",
    request_kind: str,
    route_epoch: str = "",
    provider: str = "",
    model: str = "",
    endpoint: str = "",
    protocol: str = "",
    stream: bool = False,
    outcome: str,
    candidate_index: int | None = None,
    retry_count: int | None = None,
    pool_decision: str = _DEFAULT_POOL_DECISION,
) -> RouteTrace:
    """Build one event from allowlisted raw inputs only.

    The keyword-only signature is the fail-closed boundary: message/prompt/history/response/
    credential/error kwargs raise ``TypeError`` rather than get silently serialized. ``request_kind``
    has no neutral member, so an invalid one raises; outcome and pool decision collapse to their
    closed fallback members (a pool ID can never appear as a decision)."""
    kind = _closed(request_kind, REQUEST_KINDS, "")
    if not kind:
        raise ValueError("invalid_route_trace_request_kind")
    return RouteTrace(
        turn_id=_opaque_turn_id(turn_id),
        profile_id=_identifier(profile_id),
        channel_id=_identifier(channel_id),
        request_kind=kind,
        route_epoch=_identifier(route_epoch),
        provider=_identifier(provider),
        model=_identifier(model),
        endpoint=_sanitize_endpoint(endpoint),
        protocol=_identifier(protocol),
        stream=bool(stream),
        outcome=_closed(outcome, OUTCOMES, RouteOutcomeKind.UNKNOWN.value),
        candidate_index=_count(candidate_index),
        retry_count=_count(retry_count),
        pool_decision=_closed(pool_decision, POOL_DECISIONS, _DEFAULT_POOL_DECISION),
    )


def emit_route_trace(event: RouteTrace) -> None:
    """Write exactly one JSON object per event at INFO on the dedicated trace logger.

    Only a built :class:`RouteTrace` is accepted — a raw mapping (which could carry untrusted
    keys) raises instead of being logged."""
    if not isinstance(event, RouteTrace):
        raise TypeError("emit_route_trace accepts only a built RouteTrace event")
    _trace_logger.info(
        "%s", json.dumps(event.payload(), sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    )


def trace_route_selected(context: TurnRouteContext, *, request_kind: str, stream: bool) -> None:
    """Emit the ``selected`` event for one bound route decision (main or aux)."""
    emit_route_trace(build_route_trace(
        turn_id=context.turn_id, profile_id=context.profile_id, channel_id=context.channel_id,
        request_kind=request_kind, route_epoch=context.epoch, provider=context.route.provider,
        model=context.route.model, endpoint=context.route.base_url,
        protocol=context.route.protocol, stream=stream, outcome="selected",
    ))


def trace_route_attempt(classified: Any, *, agent: Any, retry_count: Any,
                        pool_recorded: bool) -> None:
    """Emit one content-free attempt event on the policy-bound error path.

    The classified provider message is never read: only the C04 outcome kind, the loop's retry
    count, the candidate index when it is a plain int, and whether the exact known pool was
    recorded (``excluded``) — never the pool ID itself. Silent on the legacy unbound path."""
    bound = current_turn_route()
    if bound is None:
        return
    from agent.route_failover import classify_route_outcome

    emit_route_trace(build_route_trace(
        turn_id=bound.turn_id, profile_id=bound.profile_id, channel_id=bound.channel_id,
        request_kind="main", route_epoch=bound.epoch, provider=bound.route.provider,
        model=bound.route.model, endpoint=bound.route.base_url, protocol=bound.route.protocol,
        stream=not bool(getattr(agent, "_disable_streaming", False)),
        outcome=classify_route_outcome(classified).kind.value,
        candidate_index=getattr(agent, "_fallback_index", None), retry_count=retry_count,
        pool_decision="excluded" if pool_recorded else _DEFAULT_POOL_DECISION,
    ))


__all__ = [
    "EVENT_KEYS",
    "POOL_DECISIONS",
    "REQUEST_KINDS",
    "RouteTrace",
    "TRACE_LOGGER_NAME",
    "build_route_trace",
    "emit_route_trace",
    "trace_route_attempt",
    "trace_route_selected",
]
