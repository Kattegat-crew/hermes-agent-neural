# Feature Specification: Agent- and Channel-Scoped Model Routing

- **Feature ID**: `agent-channel-model-routing` (paired with `/opt/hermes-agent-data/.specs/agent-channel-model-routing/01-spec.md`)
- **Status**: Phase 1 and Phase 2 approved by the operator on 2026-12-03; the operator explicitly authorized Phase 4 implementation of the independent Pre-Lector default on 2026-12-03.
- **Owner**: Hermes core routing, request assembly, and provider transport contracts.
- **Date**: 2026-12-03

## 1. Problem and Motivation

The approved `fleet-latency-and-routing` spec describes a default NaN-Builders route, same-provider model fallback, and OpenCode-Go failover; later fleet configuration changes and the Dec 1 Ragnar triage spec document distinct effective settings. Routing intent is therefore not reliably traceable from a user-selected agent/channel through auxiliary inference to the request on the wire. A model name alone is insufficient evidence of provider, host, quota pool, or authentication boundary.

This paired proposal defines observable behavior and acceptance only. The operator selected NaN-Builders / `deepseek-v4-flash` at the standard endpoint as the independent fleet Pre-Lector default; this does not imply an internal migration or account-pool equivalence. The standard NaN inference endpoint is `https://api.nan.builders/v1`; any alternative quota/auth or enterprise host must be independently evidenced before it can be applied. An explicit profile route override wins atomically, with no fallback configured by default.

## 2. Goals and Non-Goals

### Goals
- Make the effective provider/model/endpoint/protocol route explicit per agent and channel, including Discord and every enabled adapter.
- Keep Pre-Lector on an independent fleet default, unaffected by main-model or title-generation changes; allow an explicit atomic profile override.
- Define failover and recovery against actual error class, configured alternatives, and account quota-pool identity.
- Verify source-to-wire behavior without real network calls, user data, secrets, or production access.

### Non-Goals
- No production migration, provider/account selection, model recommendation, secrets handling, or runtime behavior changes in this Phase 1 draft.
- No assumption that a different NaN host, provider, or internal service is the intended replacement.

## 3. Users and Requirements

Operators need to select and understand the effective route for each agent/channel. Plain messages always follow that effective agent/channel route; an old session cache never pins it. Only an intentional selection made in the current user session may override it. Phase 2 specifies precedence: current intentional session selection, channel, profile, then fleet default.

The canonical configuration inventory must include active and operationally relevant ignored YAML, templates, guards, defaults, and derived settings. Evidence must distinguish values actually loaded by the running configuration path from comments, examples, stale files, or inactive profile copies.

## 4. Acceptance Criteria (shared IDs with fleet spec)

1. **A1 — Endpoint and account identity**: Evidence verifies the standard NaN inference route at `https://api.nan.builders/v1` and separately identifies any quota/auth or enterprise host only when supported by configuration/provider evidence. It does not infer an internal migration or interchangeable account. Any unverified alternative/legacy host remains a dependency before application and is not guessed.
2. **A2 — Complete effective-config inventory**: A reproducible inventory covers operational settings, including ignored YAML, templates, guards, and derived values; it reports the configuration actually loaded, and does not treat comments, examples, or inactive files as runtime truth.
3. **A3 — Explicit scoped route choice**: For each agent and channel, including Discord and all enabled adapters, route identity is represented as provider, model, endpoint, and protocol without secrets. Plain messages always use the effective agent/channel route; old session caches do not pin a route. Only an intentional current-user-session selection may override it. Configuration examples illustrate scoped shape, not a rigid fleet-wide model, provider, or account. A change cannot silently continue on stale routing state.
4. **A4 — Independent auxiliary route**: Pre-Lector defaults to NaN-Builders / `deepseek-v4-flash` at the standard endpoint, independently of main-model and title-generation changes. An explicit profile route wins atomically; no implicit fallback or provider hopping is added.
5. **A5 — Correct quota-aware failover**: Failover considers only configured, permitted alternatives, with eligibility established by account/quota-pool identity, not provider or model name. Tests distinguish transient HTTP 429 from definitive budget exhaustion. Once an account-credit pool is exhausted, every alternative in that same pool is skipped even when model names differ; temporary exclusions do not rewrite configured defaults. Ordinary errors do not produce false failover.
6. **A6 — Recovery and compatibility**: Behavior is specified and verified for failback, failover disablement, no available backup, terminal error, and process restart. Existing dual-list compatibility is handled by an explicit migration/precedence rule and conflicting sources are detected rather than silently merged or guessed.
7. **A7 — Isolated end-to-end matrix**: The pending matrix in `/opt/hermes-agent-data/.specs/agent-channel-model-routing/audit-2026-12-03.md` covers all 14 served profile-route inputs (not only two reference fixtures), cold/warm state, multiple channels, and main/auxiliary streaming and non-streaming request wires. It covers Pre-Lector's four outcomes (`DIRECT_REPLY` injects no context and does not answer for the primary model; `MEMORY_ONLY` checks temporal/live-state recall; `SKILL_ONLY` and `ENRICHED_TASK` check graph skills and procedures), retries/timeouts/fallback, on-demand routing, ledger deduplication plus compaction/session/profile isolation, SDD gates/guardrails, ordering, and the 9,800-character ceiling. Instrumented fakes use no external network or customer data; route traces record metadata only, never message content or secrets. This E2E remains pending.

## 5. Applicable Project Skills

- `.skills/systematic-debugging/SKILL.md` — require evidence-based route diagnosis and a tight, deterministic reproduction before any fix.
- `.skills/api-and-interface-design/SKILL.md` — preserve explicit provider request/transport contracts and backward-compatible interfaces.
- `.skills/codebase-inspection/SKILL.md` — trace effective route resolution across core and adapters before design or implementation.

## 6. Scope, Constraints, and Approval Boundary

- Paired scope: core route resolution/transport contracts here; fleet configuration, channel/agent inventory, and Pre-Lector effective-route expectations in the data-repository companion spec.
- Preserve existing dirty files. The operator explicitly authorized only the independent Pre-Lector F06 implementation and its named DEV config cleanup on 2026-12-03; all other rollout/config/service/production actions remain unauthorized.
- Existing route code/configuration is recorded in the companion audit as current state, not evidence that this proposed contract is already implemented.
- The operator approved the Phase 1 scope and Phase 2 design and authorized the precise F06 route implementation on 2026-12-03. The verified standard endpoint supports this route; an unknown alternative endpoint/account boundary cannot be applied unless separately confirmed. This does not approve broader route migration or service restart.
