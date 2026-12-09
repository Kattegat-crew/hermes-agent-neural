# 03-tasks.md — Atomic Implementation Tasks (`upgrade-v1.0.0`)

## Phase 2: Core Replay & Conflict Resolution (in `upgrade-v1.0` worktree)
- [ ] **T2.1**: Port `agent-channel-model-routing` (`auxiliary_task_config.py`, `plugin_llm.py`, `model_metadata.py`, `prompt_builder.py`, `fallback_cooldown.py`, `gateway/run_turn*.py`, `session_*.py`, `hermes_cli/`).
  - *Skill*: `.skills/hermes-agent/SKILL.md`
- [ ] **T2.2**: Port Pre-Lector `no_spill` (`agent/turn_context.py`, `agent/auxiliary_client.py`, `agent/turn_recovery.py`) + KV-Cache / `semantic_triage`.
  - *Skill*: `.skills/hermes-agent/SKILL.md`
- [ ] **T2.3**: Port `HERMES-DSML-GUARD` + `dsml-stream-buffer` + fleet secret regexes onto `v1.0.0` `stream_delivery.py`, `chat_completion_helpers.py`, `redact.py`.
  - *Skill*: `.skills/python-patterns/SKILL.md`
- [ ] **T2.4**: Port `lock_default_in_config` (`agent/tool_guardrails.py`), scrubbing (`terminal_backends/local_env_policy.py`), and `session-routing-fast-save` / `shutdown_forensics` / `turn_thread_reset.py` check.
  - *Skill*: `.skills/hermes-agent/SKILL.md`
- [ ] **T2.5**: Port platform adapters: Telegram `_edit_flood_state`, Discord `thread_tags_changed` + presence, WhatsApp `wa-route-tie` + `busy-queue-head-order` + `bridge.js` merge with `bridge_auth.js`.
  - *Skill*: `.skills/nodejs-backend-patterns/SKILL.md`
- [ ] **T2.6**: Port Cron (`killguard`, failed-turn boundary, ack forensics), `mcp-idle-lifecycle`, `skill_utils`, `locales/es.yaml`, `AGENTS.md`, and drop superseded `mcp_tool_transport.py` / `plugins/observability/langfuse/`.
  - *Skill*: `.skills/code-review-and-quality/SKILL.md`

## Phase 3: Build, Plugins, Hooks & Data-Repo Compatibility
- [ ] **T3.1**: Rebuild worktree `.venv` (`uv sync --locked` with `facts.json` extras) and compile `web/` → `hermes_cli/web_dist/` using Node `v26.12.1`.
  - *Skill*: `.skills/hermes-agent/SKILL.md`
- [ ] **T3.2**: Patch `plugins/hermes-session-reset-policy/__init__.py:314`, migrate `SessionDB` in `memory-wiki` / `session_reset.py` / `inbox`, add `profiles/njord/plugins/` symlinks, and verify `langfuse-fleet` + `morning-briefing`.
  - *Skill*: `.skills/python-patterns/SKILL.md`
- [ ] **T3.3**: Fix `hooks/guard_config_model_mutation.py` (`[:300]` + `pre-lector-route.yaml`), update `/reload-mcp` → `/reload mcp` in skills/docs, stage `/opt/hermes-agent-data/scripts/whatsapp-bridge/` + `npm ci` + `node --test *.test.mjs`.
  - *Skill*: `.skills/nodejs-backend-patterns/SKILL.md`

## Phase 4 & 5: Offline Migration Rehearsal, Suites & Canary
- [ ] **T4.1**: Run offline `state.db` migration (`33 → 35`) on `/opt/backups/hermes-v1.0-20261209/db/state.db` copy, verify `PRAGMA integrity_check`, and test `config.yaml` (`53 → 57` without `google_meet` + `delegation.max_iterations: 250` restored) with `cfgctl.py validate`.
  - *Skill*: `.skills/hermes-agent/SKILL.md`
- [ ] **T5.1**: Verify Gates G1/G2/G3 (`0` dirty, AST/grep patch check, `0` `root` files) and run `scripts/check`, `scripts/run_tests.sh`, plugin `pytest` suites, and `selfcheck_hooks.py`.
  - *Skill*: `.skills/python-testing-patterns/SKILL.md`
- [ ] **T5.2**: Run isolated canary (`:18642` / `:19112`), verify `hermes doctor` (`0` `"no longer applied"`), and rehearse rollback to `pre-v1.0-dev-20261209`.
  - *Skill*: `.skills/hermes-agent/SKILL.md`

## Phase 6: DEV Cutover & Post-Deploy Verification (Requires explicit `AUTORIZO CUTOVER DEV`)
- [ ] **T6.1**: Pre-cutover `state.db.pre-cutover` backup, stop services, fast-forward `prod-stable` to `feat/upgrade-v1.0.0`, deploy `web_dist/` + `install-stamp.json` + bridge + `config.yaml` updates, start services, and pass all 8-platform + Pre-Lector + Langfuse + Dashboard smoke tests.
  - *Skill*: `.skills/hermes-agent/SKILL.md`
