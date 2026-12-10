# 01-spec.md — Hermes Agent Core Upgrade (`v0.23.1` → `v1.0.0`)

- **Feature ID**: `upgrade-v1.0.0`
- **Status**: Approved (DEV Planning)
- **Target Branch**: `feat/upgrade-v1.0.0` (isolated worktree `/opt/hermes-agent-data/fleet/worktrees/hermes-agent/upgrade-v1.0` based on tag `v1.0.0` `2e0157dd93`)
- **Rollback Baseline**: `prod-stable` @ `e23f9f879f` (tag `pre-v1.0-dev-20261209`)

---

## 1. Objective
Upgrade the DEV Hermes Agent core engine from `v0.23.1` (`prod-stable`) to upstream stable `v1.0.0` ("Olympus") via a clean, ordered replay in an isolated worktree, preserving all active NeuralCrew-Labs customizations, migrating incompatible runtime plugins/bridge/config surfaces in `/opt/hermes-agent-data`, and validating all channels before DEV cutover.

## 2. In-Scope
1. Replay and adapt all active NeuralCrew-Labs core patches (`agent-channel-model-routing`, Pre-Lector `no_spill`, `HERMES-DSML-GUARD` + `dsml-stream-buffer`, KV-Cache / `semantic_triage`, `lock_default_in_config` & scrubbing, ephemeral progress / Telegram `_edit_flood_state` / Discord `thread_tags_changed`, WhatsApp `busy-queue-head-order` + `wa-route-tie` + bridge merge with `bridge_auth.js`, `session-routing-fast-save` / `shutdown_forensics`, cron `killguard` / failed-turn boundary / ack forensics, `mcp-idle-lifecycle`, `buzon-push-webhook`, `skill_utils`, `locales/es.yaml`).
2. Drop upstream-superseded core patches (`tools/mcp_tool_transport.py`, `plugins/observability/langfuse/__init__.py`).
3. Compatibility fixes in `/opt/hermes-agent-data`:
   - `plugins/hermes-session-reset-policy/__init__.py:314` (`tools.async_delegation` → `agent.subagents.background`).
   - `scripts/whatsapp-bridge/` merge with `v1.0.0` (`bridge_auth.js`, `SCRIPT_HASH`, `npm ci`) preserving `/delete`, `/presence`, `/profile-name`, `planReconnect`, `isDuplicateInboundMessage`.
   - `profiles/njord/plugins/` missing symlinks (`pre-lector-cognitivo`, `hermes-session-reset-policy`).
   - `hooks/guard_config_model_mutation.py` (`[:300]` truncation fix + `pre-lector-route.yaml` protection) and `config.yaml:668` (`post_tool_call[0].fail_closed` cleanup).
   - Migrate `SessionDB` / `hermes_state` imports in `plugins/memory-wiki/dashboard/plugin_api.py:52`, `scripts/session_reset.py:251`, and `plugins/inbox/collectors.py` (Roshi audit item) + update `/reload-mcp` references to `/reload mcp`.
   - Approved operator decisions: remove `google_meet` from `config.yaml` and `profiles/bragi/config.yaml`; preserve `delegation.max_iterations: 250` post-migration (`_config_version: 57`); `profiles/default/config.yaml` (v50) archived in Fase 0.
4. Rebuild `.venv` (matching `facts.json` extras), `web_dist/` (`Node v26.12.1`), `install-stamp.json`, and clean dashboard release (`hermes-dashboard.service` `:9112`).
5. Offline SQLite migration rehearsal (`state.db` `schema_version` `33` → `35`) and isolated canary validation (`:18642` / `:19112`) prior to cutover.

## 3. Out-of-Scope
- Modifying PROD (`169.58.189.222`), `upstream/main` (`9dc679a576`), or `/opt/hermes_focus_plugin`.
- Direct git mutations on `/opt/hermes-agent` before Phase 6 cutover.
- `git push` without explicit human authorization.

## 4. Acceptance Criteria
1. Clean `feat/upgrade-v1.0.0` worktree (`0` dirty files, `0` `root`-owned files) with one conventional commit per preserved feature group on top of `v1.0.0`.
2. Core check & test suites (`scripts/check`, `scripts/run_tests.sh`), all `/opt/hermes-agent-data/plugins/*/tests`, `hooks/selfcheck_hooks.py`, and WhatsApp bridge `node --test *.test.mjs` pass.
3. Offline `state.db` (`33 → 35`) and `config.yaml` (`53 → 57` + `max_iterations: 250` restored) pass integrity and `cfgctl.py validate`.
4. Canary `hermes doctor` emits zero `"no longer applied"` warnings; canary dashboard and health endpoint respond cleanly.
5. DEV cutover succeeds with all 8 gateway platforms up, `:8642/health` reporting `"1.0.0"`, `:9112` serving `web_dist/`, and rollback verified `< 2 min`.

## 5. Applicable Project Skills
- `.skills/hermes-agent/SKILL.md`
- `.skills/python-patterns/SKILL.md`
- `.skills/python-testing-patterns/SKILL.md`
- `.skills/nodejs-backend-patterns/SKILL.md`
- `.skills/code-review-and-quality/SKILL.md`
