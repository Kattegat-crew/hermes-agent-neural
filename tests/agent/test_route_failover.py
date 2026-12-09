"""C04 — outcome classification, bounded retry, and pool exclusion.

Behaviour contracts for ``agent.route_failover`` (design §4/§5 of
``.specs/agent-channel-model-routing/02-design.md``): an explicit definitive-budget signal
excludes exactly the known account pool across model/provider labels; a plain 429 is transient
and receives one bounded same-route retry before only explicitly permitted alternatives are
considered. Pool identity is never inferred from provider/model labels; unknown pools are
ineligible. Exclusion state is non-secret, survives process restart, and clears only on a
policy-epoch change or an explicit reset. The legacy (no route policy) fallback path stays
behaviourally identical.
"""

from __future__ import annotations

import json
import os
import stat

import pytest

from agent.error_classifier import ClassifiedError, FailoverReason
from agent.route_failover import (
    PoolExclusionStore,
    RetryAction,
    RouteOutcomeKind,
    classify_route_outcome,
    plan_retry,
    policy_bound_candidate_excluded,
    record_definitive_budget_exclusion,
)
from agent.turn_route_binding import TurnRouteContext, bind_turn_route
from hermes_cli.route_policy import Route


def _route(model: str, pool: str | None, provider: str = "prov",
           host: str = "https://api.example.com/v1") -> Route:
    return Route(provider, model, host, "chat_completions", pool)


def _classified(reason: FailoverReason, status: int | None = None,
                context: dict | None = None) -> ClassifiedError:
    return ClassifiedError(
        reason=reason, status_code=status, provider="some-provider", model="some-model",
        message="synthetic provider message", error_context=dict(context or {}),
    )


@pytest.fixture
def home(tmp_path, monkeypatch):
    hermes_home = tmp_path / ".hermes"
    hermes_home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(hermes_home))
    return hermes_home


# ── classify_route_outcome ──────────────────────────────────────────────

def test_definitive_budget_from_quota_exhausted_context_on_429():
    classified = _classified(FailoverReason.rate_limit, 429, {"quota_exhausted": True})
    assert classify_route_outcome(classified).kind is RouteOutcomeKind.DEFINITIVE_BUDGET


def test_plain_429_is_transient_rate_limit():
    classified = _classified(FailoverReason.rate_limit, 429)
    assert classify_route_outcome(classified).kind is RouteOutcomeKind.TRANSIENT_RATE_LIMIT
    upstream = _classified(FailoverReason.upstream_rate_limit, 429)
    assert classify_route_outcome(upstream).kind is RouteOutcomeKind.TRANSIENT_RATE_LIMIT


def test_verified_billing_is_definitive_and_unverified_is_not():
    verified = _classified(FailoverReason.billing, 402)
    assert classify_route_outcome(verified).kind is RouteOutcomeKind.DEFINITIVE_BUDGET
    unverified = _classified(FailoverReason.billing, 402, {"billing_unverified": True})
    outcome = classify_route_outcome(unverified)
    assert outcome.kind is not RouteOutcomeKind.DEFINITIVE_BUDGET
    assert outcome.kind is RouteOutcomeKind.UNKNOWN


def test_other_outcome_classes_are_distinct():
    expected = {
        FailoverReason.auth: RouteOutcomeKind.AUTH,
        FailoverReason.auth_permanent: RouteOutcomeKind.AUTH,
        FailoverReason.content_policy_blocked: RouteOutcomeKind.POLICY_REFUSAL,
        FailoverReason.data_policy_denied: RouteOutcomeKind.POLICY_REFUSAL,
        FailoverReason.provider_policy_blocked: RouteOutcomeKind.POLICY_REFUSAL,
        FailoverReason.format_error: RouteOutcomeKind.REQUEST_SHAPE,
        FailoverReason.model_not_found: RouteOutcomeKind.REQUEST_SHAPE,
        FailoverReason.context_overflow: RouteOutcomeKind.REQUEST_SHAPE,
        FailoverReason.timeout: RouteOutcomeKind.TIMEOUT,
        FailoverReason.overloaded: RouteOutcomeKind.TRANSPORT,
        FailoverReason.server_error: RouteOutcomeKind.TRANSPORT,
        FailoverReason.unknown: RouteOutcomeKind.UNKNOWN,
    }
    for reason, kind in expected.items():
        assert classify_route_outcome(_classified(reason, None)).kind is kind, reason


def test_outcome_never_carries_pool_or_message():
    outcome = classify_route_outcome(_classified(FailoverReason.billing, 402))
    assert not hasattr(outcome, "account_pool_id")
    assert "synthetic" not in repr(outcome)
    assert "some-provider" not in repr(outcome)
    assert "some-model" not in repr(outcome)


# ── plan_retry ──────────────────────────────────────────────────────────

def test_plain_429_retries_same_route_once():
    outcome = classify_route_outcome(_classified(FailoverReason.rate_limit, 429))
    plan = plan_retry(
        outcome=outcome, failed_route=_route("m1", "pool-a"), failed_route_ref="r1",
        permitted_alternatives=(("r2", _route("m2", "pool-b", provider="other")),),
        same_route_retries_used=0,
    )
    assert plan.action is RetryAction.RETRY_SAME_ROUTE
    assert plan.reason_code == "bounded_same_route_retry"


def test_plain_429_second_failure_selects_permitted_alternative():
    outcome = classify_route_outcome(_classified(FailoverReason.rate_limit, 429))
    plan = plan_retry(
        outcome=outcome, failed_route=_route("m1", "pool-a"), failed_route_ref="r1",
        permitted_alternatives=(("r2", _route("m2", "pool-b", provider="other")),),
        same_route_retries_used=1,
    )
    assert plan.action is RetryAction.SWITCH_ROUTE
    assert plan.route_ref == "r2"


def test_definitive_budget_excludes_exact_known_pool_across_labels():
    outcome = classify_route_outcome(_classified(FailoverReason.billing, 402))
    plan = plan_retry(
        outcome=outcome, failed_route=_route("m1", "pool-a"), failed_route_ref="r1",
        permitted_alternatives=(
            ("same-pool", _route("m9", "pool-a", provider="totally-other",
                                 host="https://elsewhere.example/v1")),
            ("other-pool", _route("m3", "pool-b", provider="third")),
        ),
    )
    assert plan.action is RetryAction.SWITCH_ROUTE
    assert plan.route_ref == "other-pool"
    assert plan.excluded_pool_ids == frozenset({"pool-a"})


def test_definitive_budget_skips_unknown_pool_candidates():
    outcome = classify_route_outcome(_classified(FailoverReason.rate_limit, 429,
                                                 {"quota_exhausted": True}))
    plan = plan_retry(
        outcome=outcome, failed_route=_route("m1", "pool-a"), failed_route_ref="r1",
        permitted_alternatives=(("unknown", _route("m2", None)),),
    )
    assert plan.action is RetryAction.TERMINAL
    assert plan.reason_code == "no_eligible_candidate"


def test_each_candidate_attempted_at_most_once():
    outcome = classify_route_outcome(_classified(FailoverReason.billing, 402))
    plan = plan_retry(
        outcome=outcome, failed_route=_route("m1", "pool-a"), failed_route_ref="r1",
        permitted_alternatives=(("r2", _route("m2", "pool-b")),),
        attempted_refs=("r2",),
    )
    assert plan.action is RetryAction.TERMINAL
    assert plan.reason_code == "no_eligible_candidate"


def test_generic_errors_do_not_hop():
    for reason in (FailoverReason.auth, FailoverReason.timeout, FailoverReason.overloaded,
                   FailoverReason.format_error, FailoverReason.content_policy_blocked,
                   FailoverReason.unknown):
        plan = plan_retry(
            outcome=classify_route_outcome(_classified(reason, None)),
            failed_route=_route("m1", "pool-a"), failed_route_ref="r1",
            permitted_alternatives=(("r2", _route("m2", "pool-b")),),
            same_route_retries_used=5,
        )
        assert plan.action is RetryAction.TERMINAL, reason
        assert plan.reason_code == "outcome_not_failover_eligible", reason


def test_explicit_policy_can_permit_other_classes():
    plan = plan_retry(
        outcome=classify_route_outcome(_classified(FailoverReason.auth, 401)),
        failed_route=_route("m1", "pool-a"), failed_route_ref="r1",
        permitted_alternatives=(("r2", _route("m2", "pool-b")),),
        failover_permitted_kinds=frozenset({RouteOutcomeKind.AUTH}),
    )
    assert plan.action is RetryAction.SWITCH_ROUTE
    assert plan.route_ref == "r2"


def test_failover_disabled_attempts_only_selected_route():
    transient = classify_route_outcome(_classified(FailoverReason.rate_limit, 429))
    plan = plan_retry(
        outcome=transient, failed_route=_route("m1", "pool-a"), failed_route_ref="r1",
        permitted_alternatives=(("r2", _route("m2", "pool-b")),),
        same_route_retries_used=1, failover_enabled=False,
    )
    assert plan.action is RetryAction.TERMINAL
    assert plan.reason_code == "failover_disabled"
    # the one bounded same-route retry is a retry, not a failover — still allowed
    plan = plan_retry(outcome=transient, failed_route=_route("m1", "pool-a"),
                      failover_enabled=False)
    assert plan.action is RetryAction.RETRY_SAME_ROUTE


def test_no_alternatives_is_terminal():
    outcome = classify_route_outcome(_classified(FailoverReason.billing, 402))
    plan = plan_retry(outcome=outcome, failed_route=_route("m1", "pool-a"),
                      failed_route_ref="r1")
    assert plan.action is RetryAction.TERMINAL
    assert plan.reason_code == "no_eligible_candidate"


def test_output_started_never_replays():
    for reason in (FailoverReason.rate_limit, FailoverReason.billing):
        plan = plan_retry(
            outcome=classify_route_outcome(_classified(reason, 429)),
            failed_route=_route("m1", "pool-a"), failed_route_ref="r1",
            permitted_alternatives=(("r2", _route("m2", "pool-b")),),
            output_started=True,
        )
        assert plan.action is RetryAction.TERMINAL, reason
        assert plan.reason_code == "stream_output_started", reason


def test_store_exclusions_apply_to_planning():
    outcome = classify_route_outcome(_classified(FailoverReason.rate_limit, 429))
    plan = plan_retry(
        outcome=outcome, failed_route=_route("m1", "pool-x"), failed_route_ref="r1",
        permitted_alternatives=(
            ("r2", _route("m2", "pool-a")),
            ("r3", _route("m3", "pool-b")),
        ),
        same_route_retries_used=1,
        excluded_pool_ids=frozenset({"pool-a"}),
    )
    assert plan.route_ref == "r3"


# ── PoolExclusionStore ──────────────────────────────────────────────────

def test_exclusion_roundtrip_across_restart(home):
    store = PoolExclusionStore()
    store.record("pool-a", "7")
    path = home / "route_pool_exclusions.json"
    assert path.exists()
    assert stat.S_IMODE(os.stat(path).st_mode) == 0o600
    # A brand-new store (simulated restart) rehydrates from disk.
    assert PoolExclusionStore().is_excluded("pool-a", "7") is True
    assert PoolExclusionStore().excluded_pools("7") == frozenset({"pool-a"})


def test_epoch_change_invalidates_old_exclusions_and_prunes_on_write(home):
    store = PoolExclusionStore()
    store.record("pool-a", "7")
    assert store.is_excluded("pool-a", "8") is False  # new epoch never matches old rows
    store.record("pool-b", "8")                        # policy revision prunes epoch 7
    assert store.is_excluded("pool-a", "7") is False
    assert store.is_excluded("pool-b", "8") is True


def test_missing_or_malformed_file_is_tolerated_then_repaired(home):
    store = PoolExclusionStore()
    assert store.excluded_pools("7") == frozenset()
    path = home / "route_pool_exclusions.json"
    path.write_text("not json {{{", encoding="utf-8")
    assert store.excluded_pools("7") == frozenset()
    path.write_text(json.dumps({"version": 1, "exclusions": {"7": "pool-a", 3: ["x"]}}),
                    encoding="utf-8")
    assert store.excluded_pools("7") == frozenset()  # malformed rows skipped, no raise
    store.record("pool-a", "7")
    assert PoolExclusionStore().is_excluded("pool-a", "7") is True  # write repaired the file


def test_explicit_clear(home):
    store = PoolExclusionStore()
    store.record("pool-a", "7")
    store.record("pool-b", "7")
    store.clear(pool_id="pool-a")
    assert store.excluded_pools("7") == frozenset({"pool-b"})
    store.clear()
    assert store.excluded_pools("7") == frozenset()
    assert PoolExclusionStore().excluded_pools("7") == frozenset()


def test_file_contains_only_nonsecret_fields(home):
    PoolExclusionStore().record("pool-a", "7")
    data = json.loads((home / "route_pool_exclusions.json").read_text(encoding="utf-8"))
    assert set(data) == {"version", "exclusions"}
    assert data["exclusions"] == {"7": ["pool-a"]}
    assert "api" not in json.dumps(data).lower()


# ── narrow wiring hooks ─────────────────────────────────────────────────

def _route_classified_error(agent, classified):
    """Drive the real error-routing phase with the minimum loop state a non-overflow verdict needs."""
    from unittest.mock import MagicMock

    from agent.turn_recovery import route_classified_error
    from agent.turn_retry_state import TurnRetryState
    agent = MagicMock() if agent is None else agent
    agent._fallback_chain = []
    agent._fallback_index = 0
    return route_classified_error(
        agent, RuntimeError("synthetic"), classified, TurnRetryState(),
        error_msg="synthetic", error_context={}, recovered_with_pool=False,
        base_url="https://api.example.com/v1", model="m1", messages=[], api_messages=[],
        system_message=None, active_system_prompt=None, conversation_history=None,
        retry_count=1, max_retries=2, compression_attempts=0, max_compression_attempts=1,
        api_call_count=1, effective_task_id="t",
    )


def test_error_routing_records_definitive_budget_on_bound_route(home):
    with bind_turn_route(TurnRouteContext(_route("m1", "pool-a"), "7")):
        _route_classified_error(None, _classified(FailoverReason.billing, 402))
    assert PoolExclusionStore().is_excluded("pool-a", "7") is True


def test_error_routing_records_nothing_for_transient_or_unbound(home):
    with bind_turn_route(TurnRouteContext(_route("m1", "pool-a"), "7")):
        _route_classified_error(None, _classified(FailoverReason.rate_limit, 429))
    _route_classified_error(None, _classified(FailoverReason.billing, 402))  # legacy: unbound
    assert not (home / "route_pool_exclusions.json").exists()


def test_fallback_walk_consults_pool_exclusion(home):
    from unittest.mock import MagicMock

    from agent.chat_completion_helpers import _should_skip_fallback_candidate
    PoolExclusionStore().record("pool-a", "7")
    fb = {"provider": "p", "model": "m", "account_pool_id": "pool-a"}
    with bind_turn_route(TurnRouteContext(_route("m1", "pool-a"), "7")):
        assert _should_skip_fallback_candidate(
            MagicMock(), fb, ("p", "m"), "p", "m", set()) is True


def test_record_noop_without_policy_bound_route(home):
    classified = _classified(FailoverReason.billing, 402)
    assert record_definitive_budget_exclusion(classified) is False
    assert not (home / "route_pool_exclusions.json").exists()


def test_record_persists_exact_known_pool_on_definitive_outcome(home):
    bound = TurnRouteContext(_route("m1", "pool-a"), "7")
    with bind_turn_route(bound):
        assert record_definitive_budget_exclusion(
            _classified(FailoverReason.rate_limit, 429, {"quota_exhausted": True})) is True
    assert PoolExclusionStore().is_excluded("pool-a", "7") is True


def test_record_skips_transient_unverified_and_unknown_pool(home):
    with bind_turn_route(TurnRouteContext(_route("m1", "pool-a"), "7")):
        assert record_definitive_budget_exclusion(
            _classified(FailoverReason.rate_limit, 429)) is False
        assert record_definitive_budget_exclusion(
            _classified(FailoverReason.billing, 402, {"billing_unverified": True})) is False
    with bind_turn_route(TurnRouteContext(_route("m1", None), "7")):
        assert record_definitive_budget_exclusion(
            _classified(FailoverReason.billing, 402)) is False  # never infer a pool
    assert not (home / "route_pool_exclusions.json").exists()


def test_candidate_check_unchanged_on_legacy_path(home):
    PoolExclusionStore().record("pool-a", "7")
    # No bound turn route: every candidate keeps its pre-C04 eligibility.
    assert policy_bound_candidate_excluded({"provider": "p", "model": "m"}) is False
    assert policy_bound_candidate_excluded(
        {"provider": "p", "model": "m", "account_pool_id": "pool-a"}) is False


def test_candidate_check_skips_same_pool_and_unknown_under_exclusions(home):
    PoolExclusionStore().record("pool-a", "7")
    with bind_turn_route(TurnRouteContext(_route("m1", "pool-a"), "7")):
        assert policy_bound_candidate_excluded(
            {"provider": "p", "model": "m", "account_pool_id": "pool-a"}) is True
        assert policy_bound_candidate_excluded({"provider": "p", "model": "m"}) is True
        assert policy_bound_candidate_excluded(
            {"provider": "p", "model": "m", "account_pool_id": "pool-b"}) is False


def test_candidate_check_skips_same_pool_even_without_recorded_exclusion(home):
    with bind_turn_route(TurnRouteContext(_route("m1", "pool-a"), "7")):
        assert policy_bound_candidate_excluded(
            {"provider": "other", "model": "z", "account_pool_id": "pool-a"}) is True
        assert policy_bound_candidate_excluded(
            {"provider": "other", "model": "z", "account_pool_id": "pool-b"}) is False


def test_candidate_check_allows_failback_after_epoch_change(home):
    PoolExclusionStore().record("pool-a", "7")
    with bind_turn_route(TurnRouteContext(_route("m1", "pool-a"), "8")):
        # New policy epoch: the authoritative revision cleared the exhaustion, so the
        # failback candidate is eligible again.
        assert policy_bound_candidate_excluded(
            {"provider": "p", "model": "m", "account_pool_id": "pool-b"}) is False
