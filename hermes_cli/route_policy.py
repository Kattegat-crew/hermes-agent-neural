"""Validated immutable route identity and catalog primitives.

These values deliberately do not resolve credentials or infer provider, protocol, or pool
relationships. Callers must supply those identities explicitly at the configuration boundary.
"""

from __future__ import annotations

from collections.abc import Iterable, Iterator, Mapping
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import Generic, TypeVar
from urllib.parse import urlsplit

_Value = TypeVar("_Value")


class RouteConfigurationError(ValueError):
    """A route policy value is invalid; messages never echo input values."""

    def __init__(self, code: str = "invalid_route_configuration") -> None:
        self.code = code
        super().__init__(code)


def _clean_identifier(value: object, code: str) -> str:
    if not isinstance(value, str):
        raise RouteConfigurationError(code)
    normalized = value.strip()
    if not normalized or any(
        character.isspace() or ord(character) < 32 or ord(character) == 127
        for character in normalized
    ):
        raise RouteConfigurationError(code)
    return normalized


def _normalize_base_url(value: object) -> str:
    raw = _clean_identifier(value, "invalid_route_endpoint")
    try:
        parsed = urlsplit(raw)
        hostname = parsed.hostname
        port = parsed.port
    except ValueError:
        raise RouteConfigurationError("invalid_route_endpoint") from None
    if (
        parsed.scheme.lower() not in {"http", "https"}
        or not hostname
        or any(character.isspace() for character in hostname)
        or parsed.username is not None
        or parsed.password is not None
        or parsed.query
        or parsed.fragment
    ):
        raise RouteConfigurationError("invalid_route_endpoint")
    host = hostname.lower()
    if ":" in host:
        host = f"[{host}]"
    default_port = 80 if parsed.scheme.lower() == "http" else 443
    netloc = f"{host}:{port}" if port is not None and port != default_port else host
    path = parsed.path.rstrip("/")
    return f"{parsed.scheme.lower()}://{netloc}{path}"


@dataclass(frozen=True, repr=False)
class Route:
    """A provider request destination with no credential material."""

    provider: str
    model: str
    base_url: str
    protocol: str
    account_pool_id: str | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "provider", _clean_identifier(self.provider, "invalid_route_provider"))
        object.__setattr__(self, "model", _clean_identifier(self.model, "invalid_route_model"))
        object.__setattr__(self, "base_url", _normalize_base_url(self.base_url))
        object.__setattr__(self, "protocol", _clean_identifier(self.protocol, "invalid_route_protocol"))
        if self.account_pool_id is not None:
            object.__setattr__(
                self,
                "account_pool_id",
                _clean_identifier(self.account_pool_id, "invalid_route_pool"),
            )

    def __repr__(self) -> str:
        return "Route(<redacted>)"


@dataclass(frozen=True, repr=False)
class RouteReference:
    """A normalized, opaque reference to a route in a catalog."""

    value: str

    def __post_init__(self) -> None:
        object.__setattr__(self, "value", _clean_identifier(self.value, "invalid_route_reference"))

    def __repr__(self) -> str:
        return "RouteReference(<redacted>)"


class _ImmutableMapping(Mapping[str, _Value], Generic[_Value]):
    """A mapping view that is immutable and does not reveal configured keys in repr."""

    __slots__ = ("_values",)

    def __init__(self, values: Mapping[str, _Value]) -> None:
        object.__setattr__(self, "_values", MappingProxyType(dict(values)))

    def __setattr__(self, name: str, value: object) -> None:
        raise TypeError("route mappings are immutable")

    def __getitem__(self, key: str) -> _Value:
        return self._values[key]

    def __iter__(self) -> Iterator[str]:
        return iter(self._values)

    def __len__(self) -> int:
        return len(self._values)

    def __repr__(self) -> str:
        return "<immutable route mapping>"


@dataclass(frozen=True, init=False, repr=False)
class RouteCatalog:
    """A validated immutable set of route identities and explicitly permitted references."""

    routes: Mapping[str, Route] = field(compare=True)
    permitted_alternatives: Mapping[str, tuple[str, ...]] = field(compare=True)
    fallback_refs: tuple[str, ...] = field(compare=True)

    def __init__(
        self,
        routes: Mapping[str, Route],
        *,
        permitted_alternatives: Mapping[str, Iterable[str]] | None = None,
        fallback_refs: Iterable[str] = (),
        known_pool_ids: Iterable[str] | None = None,
    ) -> None:
        if not isinstance(routes, Mapping):
            raise RouteConfigurationError("invalid_route_catalog")
        normalized_routes: dict[str, Route] = {}
        for raw_ref, route in routes.items():
            ref = RouteReference(raw_ref).value
            if ref in normalized_routes or not isinstance(route, Route):
                raise RouteConfigurationError("invalid_route_catalog")
            normalized_routes[ref] = route

        known_pools = None
        if known_pool_ids is not None:
            if isinstance(known_pool_ids, (str, bytes)):
                raise RouteConfigurationError("invalid_route_pool_list")
            known_pools = frozenset(
                _clean_identifier(pool_id, "invalid_route_pool") for pool_id in known_pool_ids
            )
            if any(
                route.account_pool_id is not None and route.account_pool_id not in known_pools
                for route in normalized_routes.values()
            ):
                raise RouteConfigurationError("unknown_route_pool")

        normalized_alternatives: dict[str, tuple[str, ...]] = {}
        if permitted_alternatives is not None and not isinstance(permitted_alternatives, Mapping):
            raise RouteConfigurationError("invalid_permitted_alternatives")
        for raw_ref, raw_alternatives in (permitted_alternatives or {}).items():
            ref = RouteReference(raw_ref).value
            if ref in normalized_alternatives:
                raise RouteConfigurationError("duplicate_route_reference")
            if isinstance(raw_alternatives, (str, bytes)) or not isinstance(
                raw_alternatives, Iterable
            ):
                raise RouteConfigurationError("invalid_route_reference_list")
            alternatives = tuple(RouteReference(item).value for item in raw_alternatives)
            if ref not in normalized_routes or any(item not in normalized_routes for item in alternatives):
                raise RouteConfigurationError("unknown_route_reference")
            if len(set(alternatives)) != len(alternatives):
                raise RouteConfigurationError("duplicate_route_reference")
            normalized_alternatives[ref] = alternatives

        if isinstance(fallback_refs, (str, bytes)) or not isinstance(fallback_refs, Iterable):
            raise RouteConfigurationError("invalid_route_reference_list")
        normalized_fallbacks = tuple(RouteReference(ref).value for ref in fallback_refs)
        if any(ref not in normalized_routes for ref in normalized_fallbacks):
            raise RouteConfigurationError("unknown_route_reference")
        if len(set(normalized_fallbacks)) != len(normalized_fallbacks):
            raise RouteConfigurationError("duplicate_route_reference")

        object.__setattr__(self, "routes", _ImmutableMapping(normalized_routes))
        object.__setattr__(self, "permitted_alternatives", _ImmutableMapping(normalized_alternatives))
        object.__setattr__(self, "fallback_refs", normalized_fallbacks)

    def resolve(self, reference: str | RouteReference) -> Route:
        """Return a route for a known normalized reference or raise a redacted error."""
        ref = reference if isinstance(reference, RouteReference) else RouteReference(reference)
        try:
            return self.routes[ref.value]
        except KeyError:
            raise RouteConfigurationError("unknown_route_reference") from None

    def __repr__(self) -> str:
        return "RouteCatalog(<redacted>)"
