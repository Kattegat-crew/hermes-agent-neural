# 01-spec.md — Pre-Lector `no_spill` & Auxiliary Fallback / 429 Concurrency Resilience

## 1. Requirements
- **R1 (`agent/turn_context.py`)**: Skip `_spill_if_oversized` when a `pre_llm_call` plugin returns `{"context": ..., "no_spill": True}` so `pre-lector-cognitivo` can inject up to 10 complete skills while `hooks.output_spill` remains active for all other hooks.
- **R2 (`agent/auxiliary_client.py`)**:
  - Pass `main_runtime` in `_try_main_agent_model_fallback()` so bare `"custom"` never falls through to `OpenCode-Go` with a `NaN-Builders`-only model (`deepseek-v4-flash`).
  - Add short jittered retry on `429` concurrency-limit errors (`"Concurrency limit reached"`) before declaring fallback.
  - Consult configured `fallback_providers` (e.g. `OpenCode-Go / deepseek-v4.1-flash`) with that leg's own `model` before `_try_main_agent_model_fallback()`.
