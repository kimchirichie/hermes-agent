"""Unit and loop tests for short transient local-Spark capacity 429 in-place retries.

Verifies that:
- Short local-Spark capacity 429s (e.g. ``HTTP 429: rate limit: spark pair cd at capacity
  (4/pair), retry after 5s``) retry in-place up to 5 times with jittered backoff
  ``min(max(retry_after, 5) + uniform(1, 4), 20)`` even when ``agent.api_max_retries == 1``.
- Hard cloud quota / billing walls (``monthly Google AI Ultra allowance``,
  ``All 1 pool seat are over their rate-limit windows``, ``insufficient_quota``,
  ``credit balance``) do NOT sleep-retry and fail fast cleanly to ``rc=75``.
"""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from agent.kanban_turn_recovery import should_recover_turn
from agent.retry_utils import (
    is_short_transient_capacity_429,
    short_capacity_429_backoff,
    short_capacity_429_retry_after_seconds,
    short_capacity_429_retry_ceiling,
)
from hermes_cli.turn_exit import turn_exit_code
from run_agent import AIAgent


class _RateLimitError(Exception):
    def __init__(self, message: str, *, status_code: int = 429, headers: dict | None = None, body: dict | None = None):
        super().__init__(message)
        self.status_code = status_code
        self.message = message
        self.response = SimpleNamespace(headers=headers or {}, status_code=status_code)
        self.body = body


def _make_worker_agent(*, api_max_retries: int = 1, auto_recovery_cycles: int = 5) -> AIAgent:
    with (
        patch("tools.schemas.get_tool_definitions", return_value=[]),
        patch("tools.schemas.check_toolset_requirements", return_value={}),
        patch("agent.process_bootstrap.OpenAI", return_value=MagicMock()),
    ):
        agent = AIAgent(
            api_key="litellm-test-key",
            base_url="https://litellm.sinbros.xyz/v1",
            provider="custom:litellm",
            model="spark-box:deepseek-flash-cd",
            quiet_mode=True,
            skip_context_files=True,
            skip_memory=True,
            fallback_model=[],
        )
        agent.client = MagicMock()
        agent._api_max_retries = api_max_retries
        agent._auto_recovery_cycles = auto_recovery_cycles
        return agent


def _ok_response(content: str = "Done"):
    msg = SimpleNamespace(content=content, tool_calls=None)
    choice = SimpleNamespace(message=msg, finish_reason="stop")
    return SimpleNamespace(choices=[choice], model="spark-box:deepseek-flash-cd", usage=None)


class TestShortCapacity429Classification:
    @pytest.mark.parametrize(
        "err",
        [
            _RateLimitError(
                "HTTP 429: rate limit: spark pair cd at capacity (4/pair), retry after 5s",
                headers={"Retry-After": "5"},
            ),
            _RateLimitError(
                "Error code: 429 - {'error': {'message': 'rate limit: spark pair ab at capacity (4/pair), retry after 8s'}}",
            ),
            _RateLimitError("HTTP 429: rate limit: local worker pool busy, retry after 12s"),
            _RateLimitError("HTTP 429: rate limit: retry after 30s"),
            _RateLimitError("HTTP 429: server at capacity", headers={"Retry-After": "10"}),
        ],
    )
    def test_matches_short_transient_capacity_429s(self, err):
        assert is_short_transient_capacity_429(err) is True

    @pytest.mark.parametrize(
        "err",
        [
            _RateLimitError("You have reached your monthly Google AI Ultra allowance in third-party apps"),
            _RateLimitError(
                "You have reached your monthly Google AI Ultra allowance in third-party apps; retry after 5s",
                headers={"Retry-After": "5"},
            ),
            _RateLimitError("All 1 pool seat are over their rate-limit windows"),
            _RateLimitError("All 1 pool seat are over their rate-limit windows", headers={"Retry-After": "5"}),
            _RateLimitError("Error code: 429 - insufficient_quota: You exceeded your current quota"),
            _RateLimitError(
                "rate limit, retry after 5s",
                body={"error": {"code": "insufficient_quota", "message": "retry after 5s"}},
            ),
            _RateLimitError("Your credit balance is too low to access the API"),
            _RateLimitError("Billing hard limit reached, retry after 5s"),
            _RateLimitError("HTTP 429: rate limit: spark pair cd at capacity (4/pair), retry after 60s"),
            _RateLimitError("HTTP 429: rate limit: retry after 45s", headers={"Retry-After": "45"}),
            _RateLimitError("Internal server error, retry after 5s", status_code=500),
            _RateLimitError("Forbidden, retry after 5s", status_code=403),
        ],
    )
    def test_excludes_hard_cloud_quota_walls_long_delays_and_non_429s(self, err):
        assert is_short_transient_capacity_429(err) is False

    def test_backoff_respects_floor_jitter_and_20s_cap(self):
        assert short_capacity_429_retry_ceiling() == 6  # 1 initial + 5 retries

        err_5s = _RateLimitError(
            "HTTP 429: rate limit: spark pair cd at capacity (4/pair), retry after 5s",
            headers={"Retry-After": "5"},
        )
        assert short_capacity_429_retry_after_seconds(err_5s) == 5.0
        waits_5s = [short_capacity_429_backoff(err_5s) for _ in range(50)]
        assert all(6.0 <= w <= 9.0 for w in waits_5s)
        assert len(set(waits_5s)) > 10  # decorrelated jitter

        err_2s = _RateLimitError("HTTP 429: rate limit: retry after 2s")
        assert all(6.0 <= short_capacity_429_backoff(err_2s) <= 9.0 for _ in range(30))

        err_18s = _RateLimitError("HTTP 429: rate limit: retry after 18s")
        waits_18s = [short_capacity_429_backoff(err_18s) for _ in range(30)]
        assert all(19.0 <= w <= 20.0 for w in waits_18s)

        err_25s = _RateLimitError("HTTP 429: rate limit: retry after 25s")
        assert all(short_capacity_429_backoff(err_25s) == 20.0 for _ in range(10))


class TestConversationLoopShortCapacity429:
    def test_spark_capacity_429_retries_in_place_and_succeeds_even_with_api_max_retries_1(self):
        agent = _make_worker_agent(api_max_retries=1)
        calls = 0
        sleeps: list[float] = []

        def fake_api_call(_api_kwargs):
            nonlocal calls
            calls += 1
            if calls <= 2:
                raise _RateLimitError(
                    "HTTP 429: rate limit: spark pair cd at capacity (4/pair), retry after 5s",
                    headers={"Retry-After": "5"},
                    body={
                        "error": {
                            "message": "rate limit: spark pair cd at capacity (4/pair), retry after 5s",
                            "type": "rate_limit_error",
                            "code": "429",
                        }
                    },
                )
            return _ok_response("Recovered on retry 2")

        def record_sleep(_agent, wait_time, *_args, **_kwargs):
            sleeps.append(wait_time)

        with (
            patch.object(agent, "_interruptible_api_call", side_effect=fake_api_call),
            patch("agent.turn_api_error.interruptible_backoff_sleep", side_effect=record_sleep),
            patch.object(agent, "_persist_session"),
            patch.object(agent, "_save_trajectory"),
        ):
            result = agent.run_conversation("hello")

        assert calls == 3
        assert len(sleeps) == 2
        assert all(6.0 <= w <= 9.0 for w in sleeps)
        assert result["completed"] is True
        assert result.get("failed") is not True
        assert result["final_response"] == "Recovered on retry 2"

    def test_short_retry_after_429_without_at_capacity_also_retries_in_place(self):
        agent = _make_worker_agent(api_max_retries=1)
        calls = 0
        sleeps: list[float] = []

        def fake_api_call(_api_kwargs):
            nonlocal calls
            calls += 1
            if calls <= 3:
                raise _RateLimitError("HTTP 429: rate limit: slot busy, retry after 5s")
            return _ok_response("Recovered on retry 3")

        def record_sleep(_agent, wait_time, *_args, **_kwargs):
            sleeps.append(wait_time)

        with (
            patch.object(agent, "_interruptible_api_call", side_effect=fake_api_call),
            patch("agent.turn_api_error.interruptible_backoff_sleep", side_effect=record_sleep),
            patch.object(agent, "_persist_session"),
            patch.object(agent, "_save_trajectory"),
        ):
            result = agent.run_conversation("hello")

        assert calls == 4
        assert len(sleeps) == 3
        assert all(6.0 <= w <= 9.0 for w in sleeps)
        assert result["completed"] is True
        assert result["final_response"] == "Recovered on retry 3"

    def test_spark_capacity_429_caps_at_5_in_place_retries_without_ladder_multiplication(self):
        agent = _make_worker_agent(api_max_retries=1, auto_recovery_cycles=5)
        calls = 0
        sleeps: list[float] = []

        def always_capacity_429(_api_kwargs):
            nonlocal calls
            calls += 1
            raise _RateLimitError(
                "HTTP 429: rate limit: spark pair cd at capacity (4/pair), retry after 5s",
                headers={"Retry-After": "5"},
            )

        def record_sleep(_agent, wait_time, *_args, **_kwargs):
            sleeps.append(wait_time)

        with (
            patch.object(agent, "_interruptible_api_call", side_effect=always_capacity_429),
            patch("agent.turn_api_error.interruptible_backoff_sleep", side_effect=record_sleep),
            patch.object(agent, "_persist_session"),
            patch.object(agent, "_save_trajectory"),
        ):
            result = agent.run_conversation("hello")

        # 1 initial attempt + 5 retries = 6 total attempts, 5 sleeps, no 5x auto-recovery loop.
        assert calls == 6
        assert len(sleeps) == 5
        assert all(6.0 <= w <= 9.0 for w in sleeps)
        assert result["failed"] is True
        assert result["failure_reason"] == "overloaded"
        assert turn_exit_code(result, kanban_worker=True) == 75

    @pytest.mark.parametrize(
        ("message", "expected_reason"),
        [
            ("You have reached your monthly Google AI Ultra allowance in third-party apps", "rate_limit"),
            ("All 1 pool seat are over their rate-limit windows", "rate_limit"),
            ("Error code: 429 - insufficient_quota: You exceeded your current quota", "billing"),
            ("Your credit balance is too low to access the API", "billing"),
        ],
        ids=["ultra-monthly", "pool-seats-window", "insufficient-quota", "credit-balance"],
    )
    def test_hard_cloud_quota_wall_does_not_sleep_retry_and_fails_fast_to_rc75(
        self, message, expected_reason
    ):
        agent = _make_worker_agent(api_max_retries=1, auto_recovery_cycles=5)
        calls = 0
        sleeps: list[float] = []

        def quota_wall(_api_kwargs):
            nonlocal calls
            calls += 1
            raise _RateLimitError(message, status_code=429)

        def record_sleep(_agent, wait_time, *_args, **_kwargs):
            sleeps.append(wait_time)

        with (
            patch.object(agent, "_interruptible_api_call", side_effect=quota_wall),
            patch("agent.turn_api_error.interruptible_backoff_sleep", side_effect=record_sleep),
            patch.object(agent, "_persist_session"),
            patch.object(agent, "_save_trajectory"),
        ):
            result = agent.run_conversation("hello")

        assert calls == 1
        assert sleeps == []
        assert result["failed"] is True
        assert result["failure_reason"] == expected_reason
        assert should_recover_turn(result, attempt=0, task_id="t_quota_wall") is False
        assert turn_exit_code(result, kanban_worker=True) == 75

    def test_hard_quota_wall_after_capacity_429_restores_fast_fail(self):
        """If retry 1 hits a short Spark capacity 429 and retry 2 hits a hard cloud quota wall,
        the elevated ceiling is dropped immediately so the quota wall does not burn 4 more sleeps."""
        agent = _make_worker_agent(api_max_retries=1)
        calls = 0
        sleeps: list[float] = []

        def capacity_then_wall(_api_kwargs):
            nonlocal calls
            calls += 1
            if calls == 1:
                raise _RateLimitError(
                    "HTTP 429: rate limit: spark pair cd at capacity (4/pair), retry after 5s",
                    headers={"Retry-After": "5"},
                )
            raise _RateLimitError("All 1 pool seat are over their rate-limit windows", status_code=429)

        def record_sleep(_agent, wait_time, *_args, **_kwargs):
            sleeps.append(wait_time)

        with (
            patch.object(agent, "_interruptible_api_call", side_effect=capacity_then_wall),
            patch("agent.turn_api_error.interruptible_backoff_sleep", side_effect=record_sleep),
            patch.object(agent, "_persist_session"),
            patch.object(agent, "_save_trajectory"),
        ):
            result = agent.run_conversation("hello")

        assert calls == 2
        assert len(sleeps) == 1
        assert result["failed"] is True
        assert result["failure_reason"] == "rate_limit"
        assert turn_exit_code(result, kanban_worker=True) == 75
