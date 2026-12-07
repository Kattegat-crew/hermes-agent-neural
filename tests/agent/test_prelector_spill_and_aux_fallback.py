"""Tests for pre_llm_call no_spill opt-out and auxiliary fallback resilience."""

from types import SimpleNamespace
from unittest.mock import MagicMock

from agent import auxiliary_client, turn_context


def test_turn_context_skips_spill_when_no_spill_true(monkeypatch):
    spilled_calls = []

    def fake_spill(text, **_kwargs):
        spilled_calls.append(text)
        return "SPILLED"

    monkeypatch.setattr("tools.hook_output_spill.get_spill_config", lambda: {"enabled": True, "max_chars": 100})
    monkeypatch.setattr("tools.hook_output_spill.spill_if_oversized", fake_spill)
    monkeypatch.setattr(
        "hermes_cli.lifecycle.invoke_hook",
        lambda *_a, **_kw: [
            {"context": "X" * 500, "no_spill": True},
            {"context": "Y" * 500},
        ],
    )
    agent = SimpleNamespace(session_id="sess-1", model="deepseek-v4-flash", platform="discord")
    out = turn_context._collect_pre_llm_call_context(
        agent,
        effective_task_id="task-1",
        turn_id="turn-1",
        original_user_message="hello",
        messages=[],
        conversation_history=[],
    )
    assert ("X" * 500) in out
    assert "SPILLED" in out
    assert len(spilled_calls) == 1


def test_try_main_agent_model_fallback_passes_main_runtime(monkeypatch):
    seen = {}

    monkeypatch.setattr(auxiliary_client, "_read_main_provider", lambda: "custom")
    monkeypatch.setattr(auxiliary_client, "_read_main_model", lambda: "deepseek-v4-flash")
    monkeypatch.setattr(auxiliary_client, "_custom_health_base_url", lambda _p: "https://api.nan.builders/v1")
    monkeypatch.setattr(auxiliary_client, "_is_provider_unhealthy", lambda *_a, **_kw: False)

    def fake_resolve(*, provider, model, main_runtime=None, **_kw):
        seen["provider"] = provider
        seen["model"] = model
        seen["main_runtime"] = main_runtime
        return MagicMock(), model

    monkeypatch.setattr(auxiliary_client, "resolve_provider_client", fake_resolve)
    rt = {"base_url": "https://api.nan.builders/v1", "api_key": "sk-test"}
    client, model, label = auxiliary_client._try_main_agent_model_fallback(
        "custom",
        "compression",
        reason="rate limit",
        failed_model="glm5.3-flash",
        failed_base_url="https://api.nan.builders/v1",
        main_runtime=rt,
    )
    assert client is not None
    assert model == "deepseek-v4-flash"
    assert label == "main-agent(custom)"
    assert seen["main_runtime"] == rt


def test_ladder_provider_fallback_tries_main_fallback_chain_on_capacity_error(monkeypatch):
    called = []
    fake_client = MagicMock()

    monkeypatch.setattr(auxiliary_client, "_get_auxiliary_task_config", lambda _t: {})
    monkeypatch.setattr(
        auxiliary_client,
        "_try_configured_fallback_chain",
        lambda *_a, **_kw: (None, None, ""),
    )

    def fake_main_fb(*_a, **_kw):
        called.append(True)
        return fake_client, "deepseek-v4.1-flash", "OpenCode-Go"

    monkeypatch.setattr(auxiliary_client, "_try_main_fallback_chain", fake_main_fb)
    monkeypatch.setattr(
        auxiliary_client,
        "_try_main_agent_model_fallback",
        lambda *_a, **_kw: (_ for _ in ()).throw(AssertionError("should not fall back to main-agent first")),
    )

    from agent import auxiliary_error_policy as aux_errors

    route = auxiliary_client._LadderRoute(
        client=MagicMock(),
        task="compression",
        tag="",
        async_mode=False,
        base_info="https://api.nan.builders/v1",
        resolved_provider="custom",
        resolved_model="glm5.3-flash",
        resolved_base_url="https://api.nan.builders/v1",
        resolved_api_key="sk-test",
        resolved_api_mode=None,
        final_model="glm5.3-flash",
        main_runtime={"base_url": "https://api.nan.builders/v1", "api_key": "sk-test"},
        route_info={},
        timeout=30.0,
    )
    err = RuntimeError("Error code: 429 rate_limit_error")
    failure = aux_errors.Failure(
        error=err,
        verdict=aux_errors.classify_attempt(err, "custom"),
    )
    gen = auxiliary_client._ladder_provider_fallback(failure, route, rung_spent=False)
    step = next(gen)
    assert called == [True]
    assert step.kind == "fallback"
    assert step.args[1] == "deepseek-v4.1-flash"
    assert step.args[2] == "OpenCode-Go"


def test_next_fallback_after_quarantine_falls_back_to_main_agent_with_runtime(monkeypatch):
    seen = {}
    main_client = MagicMock()

    monkeypatch.setattr(auxiliary_client, "_try_configured_fallback_chain", lambda *_a, **_kw: (None, None, ""))
    monkeypatch.setattr(auxiliary_client, "_try_main_fallback_chain", lambda *_a, **_kw: (None, None, ""))
    monkeypatch.setattr(
        auxiliary_client,
        "_try_payment_fallback",
        lambda *_a, **_kw: (_ for _ in ()).throw(AssertionError("payment fallback must not run when not is_auto")),
    )

    def fake_main_agent(provider, task, **kw):
        seen["provider"] = provider
        seen["main_runtime"] = kw.get("main_runtime")
        return main_client, "deepseek-v4-flash", "main-agent(custom)"

    monkeypatch.setattr(auxiliary_client, "_try_main_agent_model_fallback", fake_main_agent)
    rt = {"base_url": "https://api.nan.builders/v1", "api_key": "sk-test"}
    route = auxiliary_client._LadderRoute(
        client=MagicMock(),
        task="compression",
        tag="",
        async_mode=False,
        base_info="https://api.nan.builders/v1",
        resolved_provider="custom",
        resolved_model="glm5.3-flash",
        resolved_base_url="https://api.nan.builders/v1",
        resolved_api_key="sk-test",
        resolved_api_mode=None,
        final_model="glm5.3-flash",
        main_runtime=rt,
        route_info={},
        timeout=30.0,
    )
    fb_client, fb_model, fb_label = auxiliary_client._next_fallback_after_quarantine(
        "compression", "custom", False, route, "glm5.3-flash", None, is_capacity_error=True
    )
    assert fb_client is main_client
    assert fb_model == "deepseek-v4-flash"
    assert fb_label == "main-agent(custom)"
    assert seen["main_runtime"] == rt
