"""Tests for the two-stage Kanban runaway-thinking guard and per-model extra_body caps."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from agent.agent_init import _custom_provider_extra_body_for_agent
from agent.context_compressor import _DB_PERSISTED_MARKER
from agent.kanban_thinking_guard import (
    DEFAULT_HARD_REASONING_TOKENS,
    DEFAULT_HARD_TRUNCATIONS,
    DEFAULT_POST_WARN_GRACE_ROUNDS,
    DEFAULT_WARN_REASONING_TOKENS,
    DEFAULT_WARN_TRUNCATIONS,
    kanban_thinking_guard_enabled,
    maybe_halt_on_truncations,
    maybe_halt_runaway_thinking,
    maybe_inject_thinking_warning,
    record_turn_truncation,
)
from agent.prompt_builder import KANBAN_GUIDANCE


def _make_agent(**overrides):
    defaults = dict(
        session_reasoning_tokens=0,
        _kanban_thinking_warn_injected=False,
        _kanban_thinking_warn_round=0,
        _kanban_thinking_tool_rounds=0,
        _kanban_thinking_truncations=0,
        _kanban_thinking_guard_halted=False,
    )
    defaults.update(overrides)
    return SimpleNamespace(**defaults)


@pytest.fixture
def owned_kanban_env(monkeypatch):
    monkeypatch.setenv("HERMES_KANBAN_TASK", "t_test1234")
    monkeypatch.delenv("HERMES_KANBAN_THINKING_GUARD", raising=False)
    monkeypatch.delenv("HERMES_KANBAN_THINKING_WARN_TOKENS", raising=False)
    monkeypatch.delenv("HERMES_KANBAN_THINKING_HARD_TOKENS", raising=False)
    monkeypatch.delenv("HERMES_KANBAN_THINKING_WARN_TRUNCS", raising=False)
    monkeypatch.delenv("HERMES_KANBAN_THINKING_HARD_TRUNCS", raising=False)
    monkeypatch.delenv("HERMES_KANBAN_THINKING_GRACE_ROUNDS", raising=False)
    # Ensure owned_kanban_task() sees this as the top-level worker, not a delegate child.
    monkeypatch.setattr("agent.kanban_thinking_guard.owned_kanban_task", lambda: True)


def test_disabled_for_non_kanban_and_explicit_opt_out(monkeypatch):
    monkeypatch.setattr("agent.kanban_thinking_guard.owned_kanban_task", lambda: False)
    assert kanban_thinking_guard_enabled() is False

    monkeypatch.setattr("agent.kanban_thinking_guard.owned_kanban_task", lambda: True)
    assert kanban_thinking_guard_enabled() is True

    monkeypatch.setenv("HERMES_KANBAN_THINKING_GUARD", "0")
    assert kanban_thinking_guard_enabled() is False


def test_normal_heavy_card_never_choked(owned_kanban_env):
    """Completed Spark cards peak around ~130k reasoning tokens — guard must stay silent."""
    agent = _make_agent(session_reasoning_tokens=200_000)
    msgs = [{"role": "tool", "name": "terminal", "content": "ok"}]
    assert maybe_inject_thinking_warning(agent, msgs) is False
    assert "thinking budget checkpoint" not in msgs[0]["content"]
    assert maybe_halt_runaway_thinking(agent, msgs, api_call_count=120) is None
    assert agent._kanban_thinking_guard_halted is False


def test_stage1_warning_fires_once_and_preserves_persisted_rows(owned_kanban_env):
    agent = _make_agent(session_reasoning_tokens=DEFAULT_WARN_REASONING_TOKENS)

    # Persisted tool message must never be mutated (cache/durability invariant)
    persisted = [{"role": "tool", "name": "terminal", "content": "old", _DB_PERSISTED_MARKER: True}]
    assert maybe_inject_thinking_warning(agent, persisted) is False
    assert agent._kanban_thinking_warn_injected is False
    assert persisted[0]["content"] == "old"

    # Unpersisted newest tool message receives the one-shot checkpoint notice
    msgs = [
        {"role": "tool", "name": "terminal", "content": "older", _DB_PERSISTED_MARKER: True},
        {"role": "tool", "name": "terminal", "content": "latest result"},
    ]
    assert maybe_inject_thinking_warning(agent, msgs) is True
    assert agent._kanban_thinking_warn_injected is True
    assert "thinking budget checkpoint" in msgs[1]["content"]
    assert "250,000 internal reasoning tokens" in msgs[1]["content"]
    assert msgs[0]["content"] == "older"

    # Second call does not inject again
    msgs.append({"role": "tool", "name": "terminal", "content": "next result"})
    assert maybe_inject_thinking_warning(agent, msgs) is False
    assert "thinking budget checkpoint" not in msgs[2]["content"]


def test_stage2_honors_grace_rounds_then_blocks_card(owned_kanban_env):
    agent = _make_agent(session_reasoning_tokens=DEFAULT_HARD_REASONING_TOKENS + 10_000)
    msgs = [{"role": "tool", "name": "terminal", "content": "r0"}]
    blocked_reasons: list[str] = []

    def fake_block(reason: str) -> bool:
        blocked_reasons.append(reason)
        return True

    # Stage 1 fires first at round 0
    assert maybe_inject_thinking_warning(agent, msgs) is True
    assert agent._kanban_thinking_warn_round == 0

    # First (grace - 1) rounds after warning do NOT halt (worker gets room to edit/wrap up)
    for step in range(1, DEFAULT_POST_WARN_GRACE_ROUNDS):
        res = maybe_halt_runaway_thinking(agent, msgs, api_call_count=100 + step, block_fn=fake_block)
        assert res is None
        assert blocked_reasons == []

    # Reaching grace round trips Stage 2 cleanly and parks the card as blocked
    halt = maybe_halt_runaway_thinking(agent, msgs, api_call_count=140, block_fn=fake_block)
    assert halt is not None
    assert "Kanban runaway-thinking guard" in halt
    assert "blocked (kind=needs_input)" in halt
    assert len(blocked_reasons) == 1
    assert "460,000 reasoning tokens" in blocked_reasons[0]
    assert agent._kanban_thinking_guard_halted is True


def test_skips_guard_if_terminal_kanban_tool_already_called(owned_kanban_env):
    agent = _make_agent(
        session_reasoning_tokens=DEFAULT_HARD_REASONING_TOKENS + 100_000,
        _kanban_thinking_warn_injected=True,
        _kanban_thinking_warn_round=0,
        _kanban_thinking_tool_rounds=10,
    )
    msgs = [
        {
            "role": "assistant",
            "tool_calls": [{"function": {"name": "kanban_complete", "arguments": "{}"}}],
        },
        {"role": "tool", "name": "kanban_complete", "content": '{"ok": true}'},
    ]
    called = []
    assert maybe_inject_thinking_warning(agent, msgs) is False
    assert (
        maybe_halt_runaway_thinking(
            agent, msgs, api_call_count=150, block_fn=lambda r: called.append(r) or True
        )
        is None
    )
    assert called == []


def test_truncation_warning_and_hard_halt(owned_kanban_env):
    agent = _make_agent(session_reasoning_tokens=50_000)
    msgs = [{"role": "tool", "name": "terminal", "content": "out"}]
    blocked = []

    assert record_turn_truncation(agent, "stop") == 0
    assert record_turn_truncation(agent, "length") == 1
    assert maybe_inject_thinking_warning(agent, msgs) is False

    assert record_turn_truncation(agent, "length") == DEFAULT_WARN_TRUNCATIONS
    assert maybe_inject_thinking_warning(agent, msgs) is True
    assert "2 output truncation(s)" in msgs[0]["content"]

    assert record_turn_truncation(agent, "length") == 3
    assert maybe_halt_on_truncations(agent, msgs, api_call_count=40, block_fn=lambda r: blocked.append(r) or True) is None

    assert record_turn_truncation(agent, "length") == DEFAULT_HARD_TRUNCATIONS
    halt = maybe_halt_on_truncations(agent, msgs, api_call_count=41, block_fn=lambda r: blocked.append(r) or True)
    assert halt is not None
    assert len(blocked) == 1
    assert "4 output truncations" in blocked[0]


def test_malformed_tool_envelope_with_provider_stop_is_not_counted(owned_kanban_env):
    """A provider that finished normally while the tool-call args would not parse (a malformed
    envelope, e.g. Spark DSML kept as content) is not an output-length truncation: the streaming
    assembly stamps finish_reason='length' for recovery, but the guard must key on what the
    provider reported."""
    from agent.chat_completion_helpers import _StreamingCall

    call = _StreamingCall.__new__(_StreamingCall)
    call.agent = SimpleNamespace(log_prefix="", _vprint=lambda *a, **k: None)
    acc = {0: {"id": "call_1", "type": "function", "function": {"name": "tool_call", "arguments": '{"calls":'}}}
    response = call._finish_chat_stream(
        stream=None, role="assistant", content_parts=[], reasoning_parts=["thinking"],
        tool_calls_acc=acc, finish_reason="stop", model_name="spark-box:deepseek-flash-ab",
        usage_obj=None, flush_pending=lambda: None,
    )
    assert response.choices[0].finish_reason == "length"
    assert response._provider_finish_reason == "stop"

    agent = _make_agent(session_reasoning_tokens=22_621)
    msgs = [{"role": "tool", "name": "terminal", "content": "ok"}]
    for _ in range(DEFAULT_HARD_TRUNCATIONS):
        assert record_turn_truncation(agent, response._provider_finish_reason) == 0
    assert agent._kanban_thinking_truncations == 0
    assert maybe_halt_on_truncations(agent, msgs, api_call_count=61) is None
    assert agent._kanban_thinking_guard_halted is False

    # Control: a provider-confirmed length stop still counts and trips Stage 2 at the threshold.
    for _ in range(DEFAULT_HARD_TRUNCATIONS):
        record_turn_truncation(agent, "length")
    assert agent._kanban_thinking_truncations == DEFAULT_HARD_TRUNCATIONS
    assert maybe_halt_on_truncations(
        agent, msgs, api_call_count=62, block_fn=lambda r: True
    ) is not None


def test_per_model_custom_provider_extra_body_targeting():
    cps = [
        {
            "name": "litellm",
            "base_url": "https://litellm.sinbros.xyz/v1",
            "model": "deepseek:deepseek-flash",
            "models": {
                "dario:sonnet": {"context_length": 1000000},
                "spark-box:deepseek-flash": {
                    "context_length": 1048576,
                    "extra_body": {"max_tokens": 16384},
                },
                "spark-box:deepseek-flash-ab": {
                    "context_length": 1048576,
                    "extra_body": {"max_tokens": 16384},
                },
            },
        }
    ]
    assert _custom_provider_extra_body_for_agent(
        provider="custom:litellm",
        model="spark-box:deepseek-flash-ab",
        base_url="https://litellm.sinbros.xyz/v1",
        custom_providers=cps,
    ) == {"max_tokens": 16384}
    assert _custom_provider_extra_body_for_agent(
        provider="custom:litellm",
        model="dario:sonnet",
        base_url="https://litellm.sinbros.xyz/v1",
        custom_providers=cps,
    ) is None

    # Per-model extra_body merges cleanly over entry-level extra_body
    cps_merged = [
        {
            "name": "litellm",
            "base_url": "https://litellm.sinbros.xyz/v1",
            "model": "spark-box:deepseek-flash",
            "extra_body": {"foo": "bar", "max_tokens": 32768},
            "models": {
                "spark-box:deepseek-flash-ab": {"extra_body": {"max_tokens": 16384}},
            },
        }
    ]
    assert _custom_provider_extra_body_for_agent(
        provider="custom:litellm",
        model="spark-box:deepseek-flash-ab",
        base_url="https://litellm.sinbros.xyz/v1",
        custom_providers=cps_merged,
    ) == {"foo": "bar", "max_tokens": 16384}


def test_kanban_guidance_includes_anti_paralysis_section():
    assert "Pacing and anti-paralysis" in KANBAN_GUIDANCE
    assert "kanban_block" in KANBAN_GUIDANCE
