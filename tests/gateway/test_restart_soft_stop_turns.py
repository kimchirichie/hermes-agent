"""A pending graceful restart soft-stops a gateway chat turn at its next step boundary.

Deliberately runs on its own home and session (never the default profile or board), so nothing
here can read or write a live gateway's state. Covers the four promises of the feature:

1. With ``restart_requested`` published, the turn breaks BEFORE its next provider call and
   exits ``interrupted`` with ``soft_stop_restart_pending`` (the marker the gateway keys on).
2. With no restart pending — no file at all, or ``restart_requested: false`` — the turn runs.
3. Non-chat runs (cron, delegations, api_server, kanban) are never eligible, and the config
   key can disable the stop outright.
4. The gateway writes ``resume_pending`` for that result and never clears it on the same turn;
   an older marker is not treated as fresh, so it does not auto-continue a stale task.
"""
from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest

from agent.restart_soft_stop import EXIT_REASON, RESUME_REASON, enabled, soft_stop_requested
from agent.turn_iteration_prep import begin_iteration
from gateway.config import GatewayConfig, Platform
from gateway.run import _is_fresh_gateway_interruption, _should_clear_resume_pending_after_turn
from gateway.run_turn import GatewayTurnMixin
from gateway.session import AsyncSessionStore, SessionSource, SessionStore


@pytest.fixture
def other_home(tmp_path, monkeypatch):
    home = tmp_path / "soft-stop-home"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setenv("HERMES_PROFILE", "other-gateway")
    monkeypatch.delenv("HERMES_RESTART_SOFT_STOP_TURNS", raising=False)
    monkeypatch.delenv("HERMES_KANBAN_TASK", raising=False)
    return home


def _publish(home, restart_requested):
    """A live-gateway snapshot: ``updated_at`` is what marks it as a live record, not a leftover."""
    (home / "gateway_state.json").write_text(json.dumps({
        "restart_requested": restart_requested,
        "updated_at": datetime.now(UTC).isoformat(),
    }))


class _Budget:
    def __init__(self):
        self.used = 0

    def consume(self):
        self.used += 1
        return True


def _chat_agent(*, eligible=True):
    """The loop locals ``begin_iteration`` reads, as a gateway turn would carry them."""
    return SimpleNamespace(
        _interrupt_requested=False, _tool_interrupt_reason=None, quiet_mode=True,
        _budget_grace_call=False, iteration_budget=_Budget(),
        _touch_activity=lambda *_a, **_k: None,
        _drain_pending_redirect=lambda: None,
        _checkpoint_mgr=SimpleNamespace(new_turn=lambda: None),
        _restart_soft_stop_eligible=eligible,
    )


def _step(agent, api_call_count=1):
    return begin_iteration(
        agent, messages=[], conversation_history=[], original_user_message="hi",
        api_call_count=api_call_count, interrupted=False, _turn_exit_reason="unknown",
    )


# ---------------------------------------------------------------------------
# Step boundary in the conversation loop
# ---------------------------------------------------------------------------


def test_turn_stops_at_the_next_step_boundary_when_a_restart_is_pending(other_home):
    _publish(other_home, True)
    agent = _chat_agent()

    verdict = _step(agent)

    assert verdict.action == "break"
    assert verdict.interrupted is True
    assert verdict._turn_exit_reason == EXIT_REASON
    assert verdict.api_call_count == 1  # unchanged: no new provider call was issued
    assert agent.iteration_budget.used == 0


def test_a_turn_in_a_profile_home_reads_the_flag_published_at_the_root(tmp_path, monkeypatch):
    root = tmp_path / "root"
    profile_home = root / "profiles" / "ani"
    profile_home.mkdir(parents=True)
    monkeypatch.setenv("HERMES_HOME", str(profile_home))
    monkeypatch.delenv("HERMES_RESTART_SOFT_STOP_TURNS", raising=False)
    _publish(root, True)
    assert not (profile_home / "gateway_state.json").exists()
    assert soft_stop_requested(_chat_agent()) is True


def test_a_turn_that_has_not_started_is_not_soft_stopped(other_home):
    """A message admitted while the restart waits is still served: only a turn mid-work stops."""
    _publish(other_home, True)
    agent = _chat_agent()

    verdict = _step(agent, api_call_count=0)

    assert verdict.action == "fallthrough"
    assert verdict.interrupted is False
    assert agent.iteration_budget.used == 1


def test_turn_runs_unchanged_when_no_restart_is_pending(other_home):
    _publish(other_home, False)
    agent = _chat_agent()

    verdict = _step(agent)

    assert verdict.action == "fallthrough"
    assert verdict.interrupted is False
    assert agent.iteration_budget.used == 1


def test_turn_runs_when_the_home_has_no_gateway_state(other_home):
    assert not (other_home / "gateway_state.json").exists()

    assert _step(_chat_agent()).action == "fallthrough"


def test_stale_leftover_gateway_state_does_not_soft_stop(other_home):
    """A snapshot from a gateway that died without restarting must not stop the next boot's turns."""
    (other_home / "gateway_state.json").write_text(json.dumps({
        "restart_requested": True,
        "updated_at": (datetime.now(UTC) - timedelta(days=1)).isoformat(),
    }))
    agent = _chat_agent()

    assert soft_stop_requested(agent) is False
    assert _step(agent).action == "fallthrough"


def test_non_chat_turn_is_not_soft_stopped(other_home):
    """Cron, delegation, api_server and kanban runs never carry the eligibility flag."""
    _publish(other_home, True)
    agent = _chat_agent(eligible=False)

    assert soft_stop_requested(agent) is False
    assert _step(agent).action == "fallthrough"


def test_config_can_disable_the_soft_stop(other_home, monkeypatch):
    _publish(other_home, True)
    monkeypatch.setenv("HERMES_RESTART_SOFT_STOP_TURNS", "false")
    agent = _chat_agent()

    assert enabled() is False
    assert soft_stop_requested(agent) is False
    assert _step(agent).action == "fallthrough"


# ---------------------------------------------------------------------------
# Gateway resume_pending marker
# ---------------------------------------------------------------------------


class _TurnRunner(GatewayTurnMixin):
    """Minimal turn-persistence host: the real async store, nothing else."""

    def __init__(self, store):
        self.async_session_store = AsyncSessionStore(store)
        self._restart_soft_stop_sessions = set()

    async def _clear_restart_failure_count(self, *_a, **_k):
        return None


@pytest.fixture
def other_session(tmp_path):
    store = SessionStore(sessions_dir=tmp_path, config=GatewayConfig())
    source = SessionSource(platform=Platform.DISCORD, chat_id="soft-stop-chat", user_id="someone-else")
    return store, store.get_or_create_session(source)


def _soft_stop_result():
    return {
        "final_response": "", "messages": [], "api_calls": 1, "completed": False,
        "interrupted": True, "turn_exit_reason": EXIT_REASON, "failed": False, "partial": False,
    }


@pytest.mark.asyncio
async def test_soft_stop_turn_writes_resume_pending_and_keeps_it(other_session):
    store, entry = other_session
    runner = _TurnRunner(store)
    result = _soft_stop_result()
    source = SimpleNamespace(chat_id=entry.session_key, platform=Platform.DISCORD, is_bot=False)

    response, silent, _messages = await runner._hmwa_shape_agent_response(
        result, source, history=[], session_entry=entry, session_key=entry.session_key,
        _quick_key=entry.session_key, run_generation=0, _run_start_session_id=entry.session_id,
        _platform_name="discord", _msg_start_time=0.0,
    )

    marked = store._entries[entry.session_key]
    assert marked.resume_pending is True
    assert marked.resume_reason == RESUME_REASON
    assert _is_fresh_gateway_interruption(marked.last_resume_marked_at, window_secs=3600) is True
    # Boot auto-resume claims exactly these reasons (gateway/run.py::_AUTO_RESUME_REASONS).
    from gateway.run import GatewayRunner
    assert RESUME_REASON in GatewayRunner._AUTO_RESUME_REASONS
    # The same post-turn pass must not clear what it just wrote.
    assert _should_clear_resume_pending_after_turn(result) is False
    assert entry.session_key in runner._restart_soft_stop_sessions
    # An interrupted turn after work stays silent instead of delivering a runtime error.
    assert response == ""
    assert silent is False


def test_stale_marker_is_not_fresh_so_it_does_not_auto_continue(other_session):
    store, entry = other_session
    store.mark_resume_pending(entry.session_key, RESUME_REASON)
    marked = store._entries[entry.session_key]

    def resume_note_applies(window_secs=3600):
        """The freshness gate run_turn_runner applies before injecting the resume note."""
        return bool(getattr(marked, "resume_pending", False)
                    and _is_fresh_gateway_interruption(
                        getattr(marked, "last_resume_marked_at", None), window_secs=window_secs))

    assert resume_note_applies() is True

    marked.last_resume_marked_at = datetime.now() - timedelta(hours=2)
    assert resume_note_applies() is False
