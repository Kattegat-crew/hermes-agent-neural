# 02-design.md — Technical Design

1. `agent/turn_context.py`: Check `_no_spill = isinstance(r, dict) and r.get("no_spill") is True`; only call `_spill_if_oversized` when `not _no_spill`.
2. `agent/auxiliary_client.py`:
   - `_try_main_agent_model_fallback()`: accept `main_runtime` (or resolve via `_read_main_runtime_from_config()`) and pass `main_runtime=...` to `resolve_provider_client()`.
   - In `_ladder_credential_rungs()` / capacity-error handling: on `429` concurrency-limit error, perform 1 short jittered sleep (`1.5–2.5s`) and retry same provider before escalating to fallback.
   - In `_ladder_provider_fallback()`: try `_try_main_fallback_chain()` (configured `fallback_providers` such as `OpenCode-Go/deepseek-v4.1-flash`) before `_try_main_agent_model_fallback()`.
