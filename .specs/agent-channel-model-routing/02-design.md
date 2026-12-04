# Design: Agent- and Channel-Scoped Model Routing (Core)

- **Feature ID**: `agent-channel-model-routing` (paired with `/opt/hermes-agent-data/.specs/agent-channel-model-routing/02-design.md`)
- **Status**: Phase 2 design approved on 2026-12-03; Phase 4 is underway in isolated DEV worktrees only. Core runtime implementation remains incomplete.
- **Owner**: Hermes core request assembly, route resolution seams, and provider transport.
- **Date**: 2026-12-03
- **Approval boundary**: Phase 1 and Phase 2 approved; the operator explicitly authorized this paired Pre-Lector route implementation on 2026-12-03. Other fleet routing tasks and rollout actions remain independently bounded.
- **Normative ownership**: Fleet operator policy and migration are canonical in the companion design. This document defines the core runtime/transport contract only.

## 1. Context and Boundaries

The current host `pre_llm_call` interface (`agent/turn_context.py:912-935`) carries model/platform but not a normalized provider, endpoint, protocol, or account-pool identity. Current provider selection/credential resolution already has seams in `hermes_cli/runtime_provider.py`; fallback compatibility is loaded in `hermes_cli/fallback_config.py:126-145` and refreshed by `gateway/run_config_loaders.py:574-580`. Keep the system prompt and tool prefix stable: routing is request metadata, never injected into cached prompt text.

**Current operational handover (2026-12-03):** The canonical fleet design records the scoped operator preference: NaN Builders / `deepseek-v4-flash` for Ragnar and Roshi; other profiles retain their existing NaN selections. A guarded config apply changed only the root primary `model.*` fields; the gateway was not restarted. A single fresh Ragnar Discord turn was observed in active `logs/agent.log`: the turn at 08:35:33 used `custom/deepseek-v4-flash`; client entries at 08:35:32 and 08:35:50 named `api.nan.builders/v1` and `deepseek-v4-flash`; API request #1 at 08:35:53 matched and later calls stayed on route. The auxiliary call at 08:35:41 stayed `deepseek-v4.1-flash` under the unchanged OpenCode-Go pin. This does not establish behavior for other channels or Roshi; no agent-sent probes or restart occurred. Earlier #13–16 at 08:23–08:24 belonged to a Discord turn started at 08:06:42, before the write; preserve that observation without generalizing it to all post-apply requests. The root explicit Pre-Lector pin was later moved to NaN-Builders/deepseek-v4-flash on 2026-12-03 18:43 via a guarded cfgctl apply; the 08:35 auxiliary observation is historical. See the paired fleet design §1 for policy and full provenance; this core design owns only the runtime/transport contract.

**Proposed component flow (C4 level 2):**

```text
active profile config + adapter/channel + explicit current-session choice
  -> RouteCatalog (validate route refs; Fleet policy owns their authorization)
  -> RouteResolver (precedence, epoch, immutable per-turn RouteContext)
  -> Main/aux request planner -> ProviderRuntime resolver -> existing transport
  -> OutcomeClassifier -> bounded retry / pool exclusion / failback state
  -> content-free RouteTrace
```

Core must not decide that two providers, hosts, or API keys share an account. Fleet policy supplies explicit, non-secret pool references and permitted alternatives; unknown pool identity is ineligible. Never derive a pool from provider/model labels or credentials.

## 2. Proposed Types and Seams

Names below are proposed contracts, not existing symbols or approved public API. Prefer extending the existing runtime provider/fallback seams over parallel provider clients.

```python
@dataclass(frozen=True)
class Route:
    provider: str
    model: str
    endpoint: str        # normalized configured URL; no query/credential data
    protocol: str        # explicit transport/API mode
    account_pool_id: str | None  # operator-assigned opaque eligibility label

@dataclass(frozen=True)
class RouteContext:
    profile_id: str
    channel_id: str
    turn_id: str
    route_epoch: str
    source: Literal["session", "channel", "profile", "fleet"]
    primary: Route
    auxiliary: Route
    permitted_alternatives: tuple[Route, ...]
    excluded_pool_ids: frozenset[str]
    stream: bool

resolve_route(profile, channel, current_session_choice, policy, state) -> RouteContext
resolve_aux_route(context, task, explicit_aux_policy=None) -> Route
classify_provider_outcome(response_or_error) -> Outcome
plan_retry(context, outcome, attempts) -> RetryPlan
```

Transport receives a validated route and a separate credential resolver input; secrets never enter `Route`, logs, config examples, or trace events. The resolver rejects malformed endpoint/protocol combinations and routes absent from the validated catalog before transport. `unknown` account pool is never considered distinct from another unknown pool; it cannot establish alternative eligibility.

## 3. Resolution, Precedence, and Invalidation

1. An intentional `/model` selection in the active user session wins when it names a validated catalog route. It is session-scoped and is not inherited from an old session cache. A staff selection counts only when an explicit, authorized current-session event identifies it; role detection alone is not an override. A separately declared mandatory staff policy may constrain available choices, but cannot silently rewrite a user selection.
2. Otherwise use the explicit agent+channel route; if absent, the agent/profile route; then the fleet default. A missing route is an error, not an implicit provider/model guess.
3. An epoch/fingerprint is derived from normalized route identity and policy revision, excluding secrets. Resolve it at every turn boundary. Channel/profile/policy changes invalidate cached route state before the next request. A cached session selection is retained only for that live session and only while its referenced route remains valid; invalidation falls back to the effective current agent/channel route, never the stale choice.
4. All enabled adapters, including Discord, supply stable channel identity to the resolver. Plain messages do not pin the preceding session's route.

## 4. Main, Auxiliary, and Failure State

Pre-Lector dispatches through its registered auxiliary task route, not the main route bridge. The canonical fleet-root `pre-lector-route.yaml` supplies the independently selected NaN-Builders / `deepseek-v4-flash` route; a profile's explicit route overrides the whole provider/model/endpoint bundle. Main model and `title_generation` changes cannot alter that default. The old root pin was operator-applied at 18:43, and the targeted cfgctl cleanup removes only its route keys after resolver verification. A failure of the auxiliary call alone does not switch the primary, abort triage, or rewrite defaults; use the plugin's already-defined local/equation-only fallback and preserve the four outcome semantics in the fleet design.

A turn-scoped eligibility coordinator keeps a monotonic set of excluded **known** account-pool IDs. Thus an auxiliary call that definitively exhausts a known pool before the main request updates the context before the primary dispatch; a later auxiliary call sees primary's exclusions. If an auxiliary route fails transiently, the primary route remains unchanged. If main inference definitively exhausts a pool, later auxiliary inference cannot resurrect it. No result already emitted to a streaming client may be transparently replayed through another provider; return the terminal error rather than duplicate/contradict partial output.

**Outcome classes and bounds:** explicit definitive budget-exhaustion evidence excludes that exact known pool; HTTP 429 without definitive-budget evidence is transient throttling and may receive one bounded backoff/retry before considering configured permitted routes. Authentication, policy, malformed request, timeout, transport, and unknown responses remain distinct; fail over only when the operator policy explicitly permits that class. Each candidate is attempted at most once per request plan, with a finite retry ceiling; no recursive fallback or generic-error hopping. Same-pool alternatives are skipped regardless of model/provider label. A candidate with missing/unknown pool evidence is not eligible to bypass a definitive budget exclusion.

Non-secret exclusion state is keyed by explicit pool ID plus policy epoch, shared only across routes whose operator-assigned pool ID matches. Definitive exhaustion survives process restart and cannot be cleared by restart alone; clear only on an authoritative eligibility refresh or explicit operator policy/route revision. Transient circuit state has bounded expiry. Failback is evaluated at a later turn after eligibility recovers; never mutate configured defaults or switch a response mid-stream.

## 5. Compatibility and Failure Contract

Use the companion fleet design's migration mode and explicit route policy. During compatibility reading, preserve legacy values only where the normalized source is unambiguous. If `fallback_providers` and `fallback_model` conflict, report a typed configuration conflict and do not silently concatenate, reorder, or select one. Legacy-only configurations remain readable behind the compatibility mode; strict mode requires canonical route definitions. Failover disabled means only the selected route is attempted. No backup, no eligible alternative, exhausted retry budget, invalid route, and provider failure return distinct typed outcomes to the existing caller. A process restart rehydrates only the explicitly scoped non-secret exhaustion state described above.

## 6. Privacy-Safe Observability

Emit one structured event per route decision/attempt with opaque turn correlation, profile/channel identifiers, request kind (main/aux), route epoch, provider/model, endpoint host/path without query, protocol, stream flag, outcome class, candidate index, retry count, and pool-exclusion decision. Do not record message/history, response body, account credentials, API keys, user identifiers, or raw provider error payloads. Correlation must not expose session content; use existing turn/session identifiers only if their log privacy contract allows them, otherwise a fresh opaque per-turn ID.

## 7. Verification and Traceability

No tests were run for this passive design. The implementation phase must add deterministic fake-transport coverage for cold/warm route resolution, stream/non-stream source-to-wire parity, both main and auxiliary paths, same-pool exclusion across different model/provider labels, 429 versus definitive exhaustion, bounded retries, failback/disable/no backup/restart, stale session invalidation, and conflict handling. Disable network and use synthetic route/account labels only. The complete 14-profile and Pre-Lector matrix is specified once in the fleet companion's A1–A7 traceability section; it remains pending, not satisfied by the previously reported 74/74 plugin and 16/16 selected core tests.

| Criterion | Design coverage |
|---|---|
| A1 | §1, §2: standard endpoint may be configured; unknown host/account boundaries cannot be inferred. |
| A2 | Fleet companion §2/§7 owns effective-source inventory. |
| A3 | §3: agent/channel resolution, session choice and invalidation. |
| A4 | §4: auxiliary inherits the effective route, explicit exception only. |
| A5 | §4: typed quota/transient classification and pool eligibility. |
| A6 | §5: migration, conflict and restart/error semantics. |
| A7 | §7: cross-linked offline matrix; not run. |

## 8. Approval Gate

Phase 2 design approved on 2026-12-03. The scoped F06 independent route implementation and DEV config cleanup are complete; this document does not authorize broader config migration, service restart, provider traffic, production action, or endpoint substitution. See the canonical fleet design for operator policy, inventory, rollout, and rollback constraints.
