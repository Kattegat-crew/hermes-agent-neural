# NeuralCrew Labs — Core Engine Overlay Manifest (`docs/ncl-overlay.md`)

This manifest is the single source of truth for:
1. **Mandatory SDD & Boundary Paths** that MUST survive every upstream rebase or port.
2. **Custom Engine Patches** maintained on top of `NousResearch/hermes-agent` across DEV (`systemd`) and PROD (`Docker` + `s6-overlay`).

```yaml
mandatory_sdd_paths:
  - .agents/rules/01-sdd-workflow.md
  - .agents/rules/02-vps-guardrails.md
  - .agents/rules/03-code-standards.md
  - .agents/rules/04-memory-and-reuse.md
  - .skills
  - .atl/skill-registry.md
  - AGENTS.md
  - ARCHITECTURE.md
  - PROJECT_MEMORY.md
  - docs/ncl-overlay.md

engine_patches:
  - id: progress_replace_and_heartbeat
    env: both
    files:
      - gateway/run_turn_progress.py
      - gateway/run_turn.py
    summary: "Restore is_replace, suppress_replace_updates, _ProgressStatusUpdate, and 20s Spanish heartbeat."
  - id: whatsapp_bridge_hardening
    env: both
    files:
      - scripts/whatsapp-bridge/bridge.js
      - scripts/whatsapp-bridge/bridge_helpers.js
      - scripts/whatsapp-bridge/bridge_auth.js
      - scripts/whatsapp-bridge/package.json
    summary: "adContext extraction, inbound dedupe, /presence, bridge_auth bearer proof, fetchLatestWaWebVersion, link-preview-js."
  - id: wa_route_tie_and_dsml
    env: both
    files:
      - gateway/run.py
      - agent/dsml_guard.py
    summary: "unambiguous_route_target multi-profile routing, Spanish stall guard, and HERMES-DSML-GUARD."
  - id: killguard
    env: both
    files:
      - agent/deadline.py
      - agent/killguard.py
      - cron/scheduler_script.py
    summary: "Verified-identity process group termination for cron/subagent deadlines."
  - id: prod_docker_overlay
    env: prod
    files:
      - docker-compose.yml
      - nginx-proxy/config/nginx.conf
      - plugins/observability/jev_judge/worker.py
      - tools/uvx
    summary: "PROD Tailscale ports (9119/8646), volumes, client_max_body_size 25m, JEV judge worker, and live jev_guard.js hook in /opt/data/scripts/whatsapp-bridge/bridge.js."
```
