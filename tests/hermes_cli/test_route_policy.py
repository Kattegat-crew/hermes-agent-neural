"""Contracts for validated, immutable route policy values."""

from dataclasses import FrozenInstanceError

import pytest

from hermes_cli.fallback_config import (
    LegacyFallbackConflictError,
    LegacyFallbackDisabledError,
    RouteConfigurationError,
    parse_legacy_fallback_catalog,
)
from hermes_cli.route_policy import Route, RouteCatalog, RouteReference


def test_route_normalizes_endpoint_and_route_reference_without_inference():
    route = Route(
        provider="Vendor-X",
        model="model/alpha",
        base_url="HTTPS://Example.test/v1/",
        protocol="openai-compatible",
        account_pool_id="pool-red",
    )

    assert route.provider == "Vendor-X"
    assert route.model == "model/alpha"
    assert route.base_url == "https://example.test/v1"
    assert route.protocol == "openai-compatible"
    assert route.account_pool_id == "pool-red"
    assert RouteReference("  main-route ").value == "main-route"


def test_route_and_catalog_are_immutable_and_repr_does_not_expose_values():
    route = Route("provider-secret", "model-secret", "https://example.test/v1", "wire-v1")
    catalog = RouteCatalog({"primary-secret": route})

    with pytest.raises(FrozenInstanceError):
        route.model = "changed"  # type: ignore[misc]
    with pytest.raises(TypeError):
        catalog.routes["other"] = route  # type: ignore[index]
    assert "provider-secret" not in repr(route)
    assert "model-secret" not in repr(route)
    assert "primary-secret" not in repr(catalog)
    assert "primary-secret" not in repr(catalog.routes)
    with pytest.raises(TypeError):
        catalog.routes._values = {}  # type: ignore[attr-defined]
    assert catalog.resolve(" primary-secret ") is route


@pytest.mark.parametrize(
    "values",
    [
        ("", "model", "https://example.test", "wire"),
        ("provider", "", "https://example.test", "wire"),
        ("provider", "model", "file:///secret", "wire"),
        ("provider", "model", "https://user:password@example.test/v1", "wire"),
        ("provider", "model", "https://example.test/v1?token=private", "wire"),
        ("provider", "model", "https://example.test/v1#secret", "wire"),
    ],
)
def test_route_rejects_malformed_or_credential_bearing_data_without_echo(values):
    with pytest.raises(RouteConfigurationError) as error:
        Route(*values)

    assert "password" not in str(error.value)
    assert "private" not in str(error.value)
    assert "secret" not in str(error.value)


def test_known_pool_validation_is_optional_but_never_inferred():
    route = Route("unknown-provider", "model", "https://example.test", "custom-wire")
    assert RouteCatalog({"route-a": route}).resolve("route-a").account_pool_id is None

    with pytest.raises(RouteConfigurationError):
        RouteCatalog({"route-a": Route(
            "provider", "model", "https://example.test", "wire", "pool-unknown"
        )}, known_pool_ids={"pool-known"})

    catalog = RouteCatalog({"route-a": Route(
        "provider", "model", "https://example.test", "wire", "pool-known"
    )}, known_pool_ids={"pool-known"})
    assert catalog.resolve("route-a").account_pool_id == "pool-known"


def test_catalog_validates_permitted_route_references():
    route = Route("provider", "model", "https://example.test", "wire")
    with pytest.raises(RouteConfigurationError):
        RouteCatalog({"route-a": route}, permitted_alternatives={"route-a": ["missing"]})

    catalog = RouteCatalog(
        {"route-a": route, "route-b": route},
        permitted_alternatives={" route-a ": [" route-b "]},
    )
    assert catalog.permitted_alternatives["route-a"] == ("route-b",)


def test_catalog_rejects_duplicate_normalized_alternative_sources():
    route = Route("provider", "model", "https://example.test", "wire")

    with pytest.raises(RouteConfigurationError):
        RouteCatalog(
            {"route-a": route, "route-b": route},
            permitted_alternatives={"route-a": ["route-b"], " route-a ": []},
        )


@pytest.mark.parametrize("field", ["alternatives", "fallbacks"])
def test_catalog_rejects_string_route_sequences_instead_of_splitting(field):
    route = Route("provider", "model", "https://example.test", "wire")
    routes = {"a": route, "b": route, "c": route}

    with pytest.raises(RouteConfigurationError):
        if field == "alternatives":
            RouteCatalog(routes, permitted_alternatives={"a": "abc"})
        else:
            RouteCatalog(routes, fallback_refs="abc")


def test_legacy_parser_is_opt_in_and_requires_explicit_protocol():
    config = {
        "fallback_providers": [
            {"provider": "vendor", "model": "m", "base_url": "https://example.test", "protocol": "wire"}
        ]
    }

    with pytest.raises(LegacyFallbackDisabledError):
        parse_legacy_fallback_catalog(config)

    catalog = parse_legacy_fallback_catalog(config, compatibility_enabled=True)
    assert catalog.fallback_refs == ("fallback-0",)
    assert catalog.resolve("fallback-0").protocol == "wire"

    with pytest.raises(RouteConfigurationError):
        parse_legacy_fallback_catalog(
            {"fallback_model": {
                "provider": "vendor", "model": "m", "base_url": "https://example.test"
            }},
            compatibility_enabled=True,
        )


def test_legacy_parser_rejects_differing_sources_and_accepts_identical_sources():
    first = [{"provider": "Vendor", "model": "m", "base_url": "HTTPS://EXAMPLE.TEST/v1/", "protocol": "wire"}]
    same = [{"provider": "Vendor", "model": "m", "base_url": "https://example.test/v1", "protocol": "wire"}]
    config = {"fallback_providers": first, "fallback_model": same}
    catalog = parse_legacy_fallback_catalog(config, compatibility_enabled=True)
    assert catalog.fallback_refs == ("fallback-0",)

    config["fallback_model"] = [{
        "provider": "other", "model": "m", "base_url": "https://example.test", "protocol": "wire"
    }]
    with pytest.raises(LegacyFallbackConflictError) as error:
        parse_legacy_fallback_catalog(config, compatibility_enabled=True)
    assert "Vendor" not in str(error.value)
    assert "other" not in str(error.value)


@pytest.mark.parametrize("config", [[], "", 0, False])
def test_legacy_parser_rejects_falsey_non_mapping_configs(config):
    with pytest.raises(RouteConfigurationError):
        parse_legacy_fallback_catalog(config, compatibility_enabled=True)
