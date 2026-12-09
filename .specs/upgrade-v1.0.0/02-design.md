# 02-design.md — Technical Design (`v0.23.1` → `v1.0.0`)

## 1. Integration Topology
- **Base commit**: `v1.0.0` (`2e0157dd930767521e3f9ed1a7f61a7b59a0576d`) in isolated worktree `/opt/hermes-agent-data/fleet/worktrees/hermes-agent/upgrade-v1.0` (`feat/upgrade-v1.0.0`).
- **Method**: Ordered group-by-group replay/port on top of `v1.0.0`, avoiding the 25-conflict single merge commit and leaving an auditable diff for future `v1.x` upgrades.
- **Skill Compliance**: Follows `.skills/hermes-agent/SKILL.md` (3-tier KV-cache prompt stability, narrow `agent/` waist), `.skills/python-patterns/SKILL.md`, `.skills/python-testing-patterns/SKILL.md`, and `.skills/nodejs-backend-patterns/SKILL.md`.

## 2. Module-by-Module Port & Conflict Resolution
1. **`agent/auxiliary_task_config.py` & `agent/plugin_llm.py`**:
   - Retain `v1.0.0` security gating (`allow_provider_override`, `allow_model_override`, `allow_agent_override`, `allow_profile_override`, `allow_task_override`, `_core_rooted`, `_holds_task_override`).
   - Port `_apply_fleet_pre_lector_route` (`pre-lector-route.yaml` via `hermes_yaml`) for `"cognitive_triage"`, ensuring `HERMES_HOME/pre-lector-route.yaml` is not blocked by `_core_rooted`.
2. **`agent/turn_context.py`**:
   - Re-apply `no_spill` (`isinstance(r, dict) and r.get("no_spill") is True`) targeting `v1.0.0`'s `agent/hook_output_spill.py` (moved from `tools/hook_output_spill.py`).
3. **`agent/stream_delivery.py`, `agent/chat_completion_helpers.py`, `agent/redact.py`**:
   - Keep `v1.0.0:agent/redact.py` base and inject fleet secret regexes + `RedactingFormatter`.
   - Port `HERMES-DSML-GUARD` and DSML prefix buffering onto `v1.0.0` stream state machine.
4. **`gateway/run_turn.py`, `gateway/run_turn_prepare.py`, `gateway/session.py`, `gateway/session_lifecycle.py`, `gateway/session_ingress_context.py`, `gateway/session_messaging_picks.py`**:
   - Adapt AC-MR route resolution, bound turn entry, and `route_decision` tracing to `v1.0.0` `AuthorityRefusal` (`persistence.core.errors`), `session_lifecycle._update_entry_metadata`, and `expected_revision` / `parse_mutation` fences.
5. **`gateway/platforms/base.py`, `gateway/platforms/helpers.py`, `gateway/run_turn_progress.py`, `gateway/run_busy.py`, `gateway/turn_thread_reset.py`**:
   - Port `tool_progress_grouping: replace`, long-task progress heartbeat, `busy_input_mode: queue`, WhatsApp burst `commit_head`, and verify/fix `tools.terminal_tool_sudo` circular import in `gateway/turn_thread_reset.py:46`.
6. **`plugins/platforms/telegram/adapter.py`, `plugins/platforms/discord/adapter.py`, `plugins/platforms/whatsapp/adapter.py`, `scripts/whatsapp-bridge/`**:
   - Telegram: port `_edit_flood_state` + `flood_until` short-circuit onto `v1.0.0` adapter.
   - Discord: port `_emit_platform_event("thread_tags_changed", ...)` and online presence.
   - WhatsApp: keep `v1.0.0` `bridge_auth.js` (`HERMES_WHATSAPP_BRIDGE_TOKEN`, `.bridge-token`, `GET /auth-proof`, `SCRIPT_HASH`) and merge `profile_batch_overrides`, `wa-route-tie`, `/delete`, `/presence`, `/profile-name`, `planReconnect`, and `isDuplicateInboundMessage`; sync `/opt/hermes-agent-data/scripts/whatsapp-bridge/` + `npm ci` (`Node v26.12.1`).
7. **`cron/scheduler_script.py`, `cron/scheduler.py`, `agent/tool_guardrails.py`, `terminal_backends/local_env_policy.py`, `tools/mcp/`**:
   - Port `killguard` PID-recycle check, pre-ack worker death reporting, failed-turn notice suppression, `lock_default_in_config`, scrubbing policy, and `mcp-idle-lifecycle` (`idle_timeout_seconds`).
   - Drop `tools/mcp_tool_transport.py` (superseded by `v1.0.0` `mcp==2.3.0` / `tools/mcp/connection.py`) and `plugins/observability/langfuse/__init__.py` (replaced by `langfuse-fleet`).

## 3. Data-Repo, Migration & Verification Design
- **Plugins & Hooks**: Patch `hermes-session-reset-policy/__init__.py:314` (`agent.subagents.background.interrupt_for_session` with `tools.async_delegation` fallback); migrate `SessionDB` imports in `memory-wiki`, `scripts/session_reset.py`, `plugins/inbox/collectors.py`; add `njord` symlinks; fix `guard_config_model_mutation.py` (`[:300]` & `pre-lector-route.yaml`); remove `google_meet` & `post_tool_call[0].fail_closed: true`; restore `delegation.max_iterations: 250` post-v57 migration via `cfgctl.py`.
- **SQLite & Canary**: Run offline `persistence/sqlite/_schema.py` (`33 → 35`) on `.backup` copy of `state.db` (2.1 GB), record duration & `PRAGMA integrity_check`, and run isolated canary on `:18642` / `:19112` with `hermes doctor`.
