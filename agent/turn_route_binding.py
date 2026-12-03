"""Host-only, per-turn route identity binding for trusted auxiliary work.

The binding carries no credential material. Its dispatcher is installed only by the
gateway for the synchronous conversation lifetime and is never exposed to plugins.
"""

from __future__ import annotations

from contextvars import ContextVar, Token
from dataclasses import dataclass, field, replace
from typing import Any, Callable, Iterator
from contextlib import contextmanager
from uuid import uuid4

from hermes_cli.route_policy import Route


class TurnRouteBindingError(RuntimeError):
    """A route-bound auxiliary request cannot be safely dispatched."""

    def __init__(self, code: str) -> None:
        self.code = code
        super().__init__(code)


@dataclass(frozen=True, repr=False)
class TurnRouteContext:
    route: Route
    epoch: str
    dispatch: Callable[..., tuple[str, str, Any]] | None = field(default=None, repr=False, compare=False)
    # Non-secret decision scope for content-free observability (agent.route_trace). The turn_id
    # is a fresh opaque correlation value — never a session, message, or conversation identifier.
    profile_id: str = ""
    adapter_id: str = ""
    channel_id: str = ""
    turn_id: str = field(default_factory=lambda: uuid4().hex)

    def __repr__(self) -> str:
        return "TurnRouteContext(<redacted>)"

    def metadata(self) -> dict[str, str | None]:
        """Return the non-secret route identity allowed in host-side request traces."""
        return {
            "provider": self.route.provider,
            "model": self.route.model,
            "base_url": self.route.base_url,
            "protocol": self.route.protocol,
            "epoch": self.epoch,
            "account_pool_id": self.route.account_pool_id,
        }

    def with_dispatch(self, dispatch: Callable[..., tuple[str, str, Any]]) -> "TurnRouteContext":
        return replace(self, dispatch=dispatch)


_TURN_ROUTE: ContextVar[TurnRouteContext | None] = ContextVar("hermes_turn_route", default=None)


def canonical_route_protocol(protocol: str) -> str:
    """Map route-policy aliases to the runtime's actual transport protocol identity."""
    try:
        from hermes_cli.runtime_provider import _parse_api_mode
        return _parse_api_mode(protocol) or protocol
    except Exception:
        return protocol


def current_turn_route() -> TurnRouteContext | None:
    return _TURN_ROUTE.get()


@contextmanager
def bind_turn_route(route: TurnRouteContext | None) -> Iterator[None]:
    token: Token = _TURN_ROUTE.set(route)
    try:
        yield
    finally:
        _TURN_ROUTE.reset(token)

