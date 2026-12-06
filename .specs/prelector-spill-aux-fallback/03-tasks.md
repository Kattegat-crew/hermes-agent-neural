# 03-tasks.md — Tasks

- [ ] T1: Patch `agent/turn_context.py` for `no_spill: True`.
- [ ] T2: Patch `agent/auxiliary_client.py` (`main_runtime`, 429 concurrency retry, `fallback_providers` before main-agent fallback).
- [ ] T3: Add unit tests and run `pytest` on `test_hook_output_spill.py`, `test_agent_channel_matrix.py`, and new aux fallback tests.
