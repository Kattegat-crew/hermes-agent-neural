"""Typed route outcomes, bounded eligibility planning, and durable non-secret pool exclusion.

Design §4/§5 of ``.specs/agent-channel-model-routing``: this module is the eligibility-coordinator
contract for policy-bound routes. It never infers that two providers, hosts, or credentials share
an account — pool identity comes only from the operator-assigned ``Route.account_pool_id`` label.
Unbound (legacy) fallback behaviour is unchanged: both wiring hooks no-op when no turn route is
bound, and ``plan_retry`` is a pure planner whose inputs (permitted alternatives, attempt counts,
exclusions) the caller supplies from the validated ``RouteCatalog`` and :class:`PoolExclusionStore`.
"""

from __future__ import annotations

import enum
import logging
import threading
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from agent.error_classifier import POLICY_REFUSAL_REASONS, ClassifiedError, FailoverReason
from hermes_cli.route_policy import Route
from utils import atomic_json_write, read_json_or_empty

logger = logging.getLogger(__name__)

__all__ = [
    "PoolExclusionStore",
    "RetryAction",
    "RetryPlan",
    "RouteOutcome",
    "RouteOutcomeKind",
    "classify_route_outcome",
    "plan_retry",
    "policy_bound_candidate_excluded",
    "record_definitive_budget_exclusion",
]

# One bounded same-route retry for a plain 429; the retry loop's own backoff owns the wait.
_SAME_ROUTE_429_RETRY_CEILING = 1


class RouteOutcomeKind(enum.Enum):
    """Why a route attempt failed, in eligibility terms (design §4 outcome classes)."""

    DEFINITIVE_BUDGET = "definitive_budget"
    TRANSIENT_RATE_LIMIT = "transient_rate_limit"
    AUTH = "auth"
    POLICY_REFUSAL = "policy_refusal"
    REQUEST_SHAPE = "request_shape"
    TIMEOUT = "timeout"
    TRANSPORT = "transport"
    UNKNOWN = "unknown"


_FAILOVER_PERMITTED_KINDS = frozenset({
    RouteOutcomeKind.DEFINITIVE_BUDGET,
    RouteOutcomeKind.TRANSIENT_RATE_LIMIT,
})

_TRANSIENT_REASONS = frozenset({FailoverReason.rate_limit, FailoverReason.upstream_rate_limit})
_AUTH_REASONS = frozenset({FailoverReason.auth, FailoverReason.auth_permanent})
_POLICY_REFUSAL_REASONS = POLICY_REFUSAL_REASONS | {
    FailoverReason.provider_policy_blocked, FailoverReason.model_entitlement,
}
# The request itself (or its replay state) is what the destination rejects — a different
# account would refuse it the same way; never a pool-exhaustion signal.
_REQUEST_SHAPE_REASONS = frozenset({
    FailoverReason.format_error, FailoverReason.role_alternation,
    FailoverReason.invalid_encrypted_content, FailoverReason.payload_too_large,
    FailoverReason.context_overflow, FailoverReason.long_context_tier,
    FailoverReason.image_too_large, FailoverReason.image_corrupt,
    FailoverReason.multimodal_tool_content_unsupported, FailoverReason.reasoning_mandatory,
    FailoverReason.model_not_found, FailoverReason.thinking_signature,
    FailoverReason.llama_cpp_grammar_pattern, FailoverReason.oauth_long_context_beta_forbidden,
})
_TRANSPORT_REASONS = frozenset({
    FailoverReason.overloaded, FailoverReason.server_error,
    FailoverReason.ssl_cert_verification,
})


@dataclass(frozen=True)
class RouteOutcome:
    """Route-decision classification. Carries no provider message and no pool identity:
    provider/model labels never establish eligibility, and error text never reaches callers
    that persist this value."""

    kind: RouteOutcomeKind
    reason: FailoverReason | None = None
    status_code: int | None = None

    @property
    def is_definitive_budget(self) -> bool:
        return self.kind is RouteOutcomeKind.DEFINITIVE_BUDGET


def classify_route_outcome(classified: ClassifiedError) -> RouteOutcome:
    """Map a ``ClassifiedError`` onto a route eligibility outcome.

    Definitive budget evidence is exactly two things: the classifier's explicit
    ``error_context["quota_exhausted"]`` flag and a verified ``billing`` verdict (an
    ``billing_unverified`` body is ambiguous, so it stays ``unknown``). A 429 without the
    quota context is transient throttling. The classified provider/model fields are never
    consulted — pool identity is not derived from labels here or anywhere in this module."""
    reason = classified.reason
    context = classified.error_context or {}
    if context.get("quota_exhausted") is True:
        kind = RouteOutcomeKind.DEFINITIVE_BUDGET
    elif reason is FailoverReason.billing and not classified.billing_unverified:
        kind = RouteOutcomeKind.DEFINITIVE_BUDGET
    elif reason in _TRANSIENT_REASONS:
        kind = RouteOutcomeKind.TRANSIENT_RATE_LIMIT
    elif reason in _AUTH_REASONS:
        kind = RouteOutcomeKind.AUTH
    elif reason in _POLICY_REFUSAL_REASONS:
        kind = RouteOutcomeKind.POLICY_REFUSAL
    elif reason in _REQUEST_SHAPE_REASONS:
        kind = RouteOutcomeKind.REQUEST_SHAPE
    elif reason is FailoverReason.timeout:
        kind = RouteOutcomeKind.TIMEOUT
    elif reason in _TRANSPORT_REASONS:
        kind = RouteOutcomeKind.TRANSPORT
    else:
        kind = RouteOutcomeKind.UNKNOWN
    return RouteOutcome(kind=kind, reason=reason, status_code=classified.status_code)


class RetryAction(enum.Enum):
    """What the next attempt on this request plan may be."""

    RETRY_SAME_ROUTE = "retry_same_route"
    SWITCH_ROUTE = "switch_route"
    TERMINAL = "terminal"


@dataclass(frozen=True)
class RetryPlan:
    """A bounded eligibility decision. ``route``/``route_ref`` name the switch target only for
    ``SWITCH_ROUTE``; ``excluded_pool_ids`` is the effective exclusion set after this outcome so
    the caller can persist it."""

    action: RetryAction
    route_ref: str | None = None
    route: Route | None = None
    reason_code: str = ""
    excluded_pool_ids: frozenset[str] = frozenset()


def plan_retry(
    *,
    outcome: RouteOutcome,
    failed_route: Route | None = None,
    failed_route_ref: str = "",
    permitted_alternatives: Sequence[tuple[str, Route]] = (),
    attempted_refs: Collection[str] = (),
    same_route_retries_used: int = 0,
    excluded_pool_ids: Collection[str] = (),
    output_started: bool = False,
    failover_enabled: bool = True,
    failover_permitted_kinds: frozenset[RouteOutcomeKind] | None = None,
) -> RetryPlan:
    """Plan at most one next attempt for a policy-bound request.

    A definitive budget outcome excludes exactly the known failing pool; only explicitly
    permitted alternatives (operator-supplied catalog refs) with a *known* pool that differs are
    eligible — an unknown pool cannot establish alternative eligibility, so it never bypasses a
    definitive exclusion. A plain 429 receives one bounded same-route retry before alternatives
    are considered. Every other class is terminal unless the operator policy explicitly permits
    that class via ``failover_permitted_kinds``. Each candidate is attempted at most once
    (``attempted_refs``), there is no recursion, and once stream output has begun nothing is
    replayed: the plan is terminal so the caller returns the partial-output error instead of
    duplicating it on another route."""
    permitted = (_FAILOVER_PERMITTED_KINDS if failover_permitted_kinds is None
                 else frozenset(failover_permitted_kinds))
    excluded = set(excluded_pool_ids)
    if outcome.is_definitive_budget and failed_route is not None and failed_route.account_pool_id:
        excluded.add(failed_route.account_pool_id)
    frozen_exclusions = frozenset(excluded)

    def _terminal(code: str) -> RetryPlan:
        return RetryPlan(action=RetryAction.TERMINAL, reason_code=code,
                         excluded_pool_ids=frozen_exclusions)

    if output_started:
        return _terminal("stream_output_started")
    if (outcome.kind is RouteOutcomeKind.TRANSIENT_RATE_LIMIT
            and same_route_retries_used < _SAME_ROUTE_429_RETRY_CEILING):
        return RetryPlan(action=RetryAction.RETRY_SAME_ROUTE,
                         reason_code="bounded_same_route_retry",
                         excluded_pool_ids=frozen_exclusions)
    if outcome.kind not in permitted:
        return _terminal("outcome_not_failover_eligible")
    if not failover_enabled:
        return _terminal("failover_disabled")
    for ref, route in permitted_alternatives:
        if ref == failed_route_ref or ref in attempted_refs:
            continue
        pool = route.account_pool_id
        if pool is None or pool in excluded:
            continue
        return RetryPlan(action=RetryAction.SWITCH_ROUTE, route_ref=ref, route=route,
                         reason_code="permitted_candidate_selected",
                         excluded_pool_ids=frozen_exclusions)
    return _terminal("no_eligible_candidate")


class PoolExclusionStore:
    """Durable, non-secret ``(account_pool_id, policy_epoch)`` exhaustion rows.

    The file lives under ``get_hermes_home()`` (profile-aware) and is written atomically with
    mode ``0600``; it is re-read on every access, so a process restart alone never resurrects a
    definitively exhausted pool. Rows are epoch-keyed: a policy revision (new epoch) never
    matches old rows, and the first record under the new epoch prunes them. ``clear()`` is the
    explicit operator reset. Malformed or missing files degrade to empty and are repaired by
    the next write."""

    FILENAME = "route_pool_exclusions.json"
    VERSION = 1

    def __init__(self, path: Path | str | None = None) -> None:
        self._path = Path(path) if path is not None else None
        self._lock = threading.Lock()

    @property
    def path(self) -> Path:
        if self._path is not None:
            return self._path
        from hermes_constants import get_hermes_home
        return get_hermes_home() / self.FILENAME

    def __repr__(self) -> str:
        return "PoolExclusionStore(<nonsecret>)"

    def load(self) -> dict[str, frozenset[str]]:
        """Epoch-keyed pool rows, skipping any malformed entry instead of raising."""
        data = read_json_or_empty(self.path)
        raw = data.get("exclusions")
        if data.get("version") != self.VERSION or not isinstance(raw, Mapping):
            return {}
        rows: dict[str, frozenset[str]] = {}
        for epoch, pools in raw.items():
            if not isinstance(epoch, str) or not isinstance(pools, list):
                continue
            known = {pool.strip() for pool in pools if isinstance(pool, str) and pool.strip()}
            if known:
                rows[epoch] = frozenset(known)
        return rows

    def record(self, pool_id: str, epoch: str) -> None:
        """Persist one definitive exhaustion; rows from other epochs are policy-stale and pruned."""
        pool, revision = str(pool_id).strip(), str(epoch).strip()
        if not pool or not revision:
            raise ValueError("route pool exclusion requires a non-empty pool id and epoch")
        with self._lock:
            rows = self.load()
            pools = set(rows.get(revision, ())) | {pool}
            self._write({revision: pools})

    def is_excluded(self, pool_id: str, epoch: str) -> bool:
        return pool_id in self.excluded_pools(epoch)

    def excluded_pools(self, epoch: str) -> frozenset[str]:
        return self.load().get(epoch, frozenset())

    def clear(self, *, epoch: str | None = None, pool_id: str | None = None) -> int:
        """Explicit reset: all rows, one epoch, or one pool across epochs. Returns rows removed."""
        with self._lock:
            rows = {rev: set(pools) for rev, pools in self.load().items()}
            before = sum(len(pools) for pools in rows.values())
            if epoch is None and pool_id is None:
                rows = {}
            elif pool_id is not None:
                for rev in list(rows):
                    rows[rev].discard(pool_id)
                    if not rows[rev]:
                        del rows[rev]
            else:
                rows.pop(epoch, None)
            self._write(rows)
            return before - sum(len(pools) for pools in rows.values())

    def _write(self, rows: Mapping[str, set[str]]) -> None:
        payload = {
            "version": self.VERSION,
            "exclusions": {rev: sorted(pools) for rev, pools in sorted(rows.items())},
        }
        atomic_json_write(self.path, payload, mode=0o600, fsync_dir=True)


def record_definitive_budget_exclusion(classified: ClassifiedError) -> bool:
    """Hook for the turn error path: persist the exact known pool when a policy-bound route
    reports a definitive budget exhaustion.

    No-op on the legacy (unbound) path, on transient or unverified outcomes, and when the bound
    route carries no explicit pool label — pools are never inferred from provider/model."""
    from agent.turn_route_binding import current_turn_route
    bound = current_turn_route()
    if bound is None or not classify_route_outcome(classified).is_definitive_budget:
        return False
    pool = bound.route.account_pool_id
    if not pool:
        return False
    PoolExclusionStore().record(pool, bound.epoch)
    logger.warning(
        "Route policy: account pool %s is definitively budget-exhausted for policy epoch %s; "
        "excluded until the policy is revised or explicitly reset", pool, bound.epoch,
    )
    return True


def policy_bound_candidate_excluded(fb: Any) -> bool:
    """Hook for the fallback walk: True when a policy-bound walk must skip chain entry ``fb``.

    False (behaviour unchanged) on the legacy path. Under a bound route: a candidate whose
    explicit pool is exhausted — or equals the bound route's pool — is skipped regardless of its
    model/provider label, and while any definitive exclusion is in effect a candidate with no
    pool label cannot bypass it (unknown pools never establish eligibility)."""
    from agent.turn_route_binding import current_turn_route
    bound = current_turn_route()
    if bound is None:
        return False
    raw_pool = fb.get("account_pool_id") if isinstance(fb, Mapping) else None
    pool = raw_pool.strip() if isinstance(raw_pool, str) and raw_pool.strip() else None
    excluded = PoolExclusionStore().excluded_pools(bound.epoch)
    bound_pool = bound.route.account_pool_id
    if pool is not None and (pool in excluded or (bound_pool and pool == bound_pool)):
        return True
    return bool(excluded) and pool is None
