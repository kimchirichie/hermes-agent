"""Ordered-restart reachability (plan step 1, ``agent.restart_ordered``).

The tests plan §9 names for this slice, on real modules: the dynamic pause deadline in the
stream monitor, the ``_abandon_error`` channel that carries it (r2 K3), the retry boundaries
(stream and codex), the pause-typed error never being retried, the handoff content, the
deadline-bounded phase honouring, and the surface split (a chat turn soft-stops, a kanban
worker parks). Every ordered behaviour is gated on ``restart_ordered``; the flag-off control
asserts today's path is unchanged.
"""
from __future__ import annotations

import json
import os
import threading
import time
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import httpx
import pytest

import agent.conversation_loop  # bootstraps before the home I/O guard is armed
import run_agent  # same: the module probes the checkout at import, before the guard is armed
from agent import restart_soft_stop as rss


def _reset_record_cache():
    rss._RECORD_CACHE.update(key=None, fields=None, at=0.0)


def _publish(home, *, phase="board", deadline_in=60.0, ordered=True, requested=True):
    """An ordered-restart snapshot as ``GatewayRunner._update_runtime_status`` publishes it."""
    rec = {
        "restart_requested": requested,
        "restart_ordered": ordered,
        "restart_phase": phase,
        "restart_deadline_at": round(time.time() + deadline_in, 1),
        "updated_at": time.strftime("%Y-%m-%dT%H:%M:%S+00:00", time.gmtime()),
    }
    (home / "gateway_state.json").write_text(json.dumps(rec))
    _reset_record_cache()


@pytest.fixture
def home(tmp_path, monkeypatch):
    h = tmp_path / "home"
    h.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(h))
    monkeypatch.setenv("HERMES_PROFILE", "ordered-pause")
    monkeypatch.delenv("HERMES_KANBAN_TASK", raising=False)
    monkeypatch.delenv("HERMES_RESTART_REQUEST_COMPLETION_CAP", raising=False)
    monkeypatch.delenv("HERMES_RESTART_SOFT_STOP_TURNS", raising=False)
    from pathlib import Path as _Path
    monkeypatch.setattr(_Path, "home", lambda: tmp_path)
    _reset_record_cache()
    return h


def _chat_agent(*, eligible=True, base_url="https://api.example.com/v1"):
    from run_agent import AIAgent

    agent = AIAgent(
        api_key="test-key", base_url=base_url, model="test-model", provider="openrouter",
        quiet_mode=True, skip_context_files=True, skip_memory=True, enabled_toolsets=[], max_iterations=2,
    )
    agent.api_mode = "chat_completions"
    agent._restart_soft_stop_eligible = eligible
    agent._interrupt_requested = False
    return agent


# ── the published record and its deadline bound (§5) ─────────────────────────────────────────

def test_a_phase_is_honoured_only_with_the_ordered_mode(home):
    _publish(home, ordered=False)  # restart_phased on, restart_ordered off: today's behaviour
    rec = rss.restart_record()
    assert rec.phase == "board" and rec.ordered is False and rec.honoured is False
    _publish(home, ordered=True)
    assert rss.restart_record().honoured is True


def test_a_stale_phase_past_its_deadline_is_ignored(home):
    """§5, r1 I2: a phase left behind by a dead gateway must not pause workers forever."""
    _publish(home, deadline_in=-600.0)  # ten minutes in the past
    assert rss.restart_record().honoured is False
    _publish(home, deadline_in=60.0)
    assert rss.restart_record().honoured is True


def test_an_unknown_phase_or_missing_deadline_is_not_honoured(home):
    _publish(home, phase="nonsense")
    assert rss.restart_record().honoured is False
    (home / "gateway_state.json").write_text(json.dumps(
        {"restart_requested": True, "restart_ordered": True, "restart_phase": "board"}))
    _reset_record_cache()
    assert rss.restart_record().honoured is False


def test_pause_surface_splits_chat_from_kanban(home, monkeypatch):
    """r3 reviewer note 1: the same record consumes differently per surface.

    Chat is paused only once the board is quiet (``sessions``/``force``); during ``board`` a chat
    turn keeps working, exactly as the step-boundary soft stop already did.
    """
    _publish(home, phase="board")
    assert rss.pause_surface(_chat_agent(eligible=True)) is None  # board: chat keeps working
    _publish(home, phase="sessions")
    assert rss.pause_surface(_chat_agent(eligible=True)) == rss.SURFACE_CHAT
    assert rss.pause_surface(_chat_agent(eligible=False)) is None  # cron/delegation/api_server
    monkeypatch.setenv("HERMES_KANBAN_TASK", "t1")
    monkeypatch.setattr("tools.kanban_tools._is_dispatcher_owned_worker", lambda: True)
    assert rss.pause_surface(_chat_agent(eligible=False)) == rss.SURFACE_KANBAN
    _publish(home, phase="board")
    assert rss.pause_surface(_chat_agent(eligible=False)) == rss.SURFACE_KANBAN  # kanban: every phase
    monkeypatch.setattr("tools.kanban_tools._is_dispatcher_owned_worker", lambda: False)
    assert rss.pause_surface(_chat_agent(eligible=False)) is None  # a delegate child


def test_a_board_phase_chat_turn_is_not_soft_stopped(home, monkeypatch):
    """§1/§5: sessions pause only after the board is quiet. In the ``board`` phase a chat turn is
    not paused by checkpoint 3, 3b, the codex retry or the 120 s monitor cap; ``sessions`` pauses
    it. Kanban workers are unaffected (they pause in every phase)."""
    _publish(home, phase="board")
    agent = _chat_agent(eligible=True)
    assert rss.pause_surface(agent) is None
    assert rss.pause_error(agent) is None
    assert rss.restart_pause_bound(agent, time.time()) is None
    assert rss.pause_deadline_reached(agent, time.time() - 600) is False
    # The step-boundary soft stop agrees: board does not stop a chat turn.
    assert rss.soft_stop_requested(agent) is False
    _publish(home, phase="force")
    assert rss.pause_surface(agent) == rss.SURFACE_CHAT
    assert isinstance(rss.pause_error(agent), rss.RestartPauseError)
    _publish(home, phase="sessions")
    assert rss.pause_surface(agent) == rss.SURFACE_CHAT


def test_the_pause_bound_is_the_minimum_of_the_deadline_and_the_cap(home, monkeypatch):
    _publish(home, phase="sessions", deadline_in=600.0)
    monkeypatch.setenv("HERMES_RESTART_REQUEST_COMPLETION_CAP", "2")
    agent = _chat_agent()
    started = time.time()
    bound = rss.restart_pause_bound(agent, started)
    assert bound == pytest.approx(started + 2, abs=0.01)
    # A call already older than the cap gets no fresh budget (the cap is anchored at its start).
    assert rss.pause_deadline_reached(agent, started - 10) is True
    # The restart's own deadline always wins when it is nearer (and the phase stays honoured:
    # a deadline inside the 5 s margin is treated as no restart at all, §5).
    monkeypatch.setenv("HERMES_RESTART_REQUEST_COMPLETION_CAP", "120")
    _publish(home, phase="sessions", deadline_in=10.0)
    assert rss.restart_pause_bound(agent, started) == pytest.approx(
        rss.restart_record().deadline_at, abs=0.01)
    # A deadline inside the margin is not honoured at all: no pause fires.
    _publish(home, phase="sessions", deadline_in=1.0)
    assert rss.restart_pause_bound(agent, started) is None


def test_flag_off_makes_every_ordered_checkpoint_inert(home, monkeypatch):
    _publish(home, ordered=False, phase="sessions")
    agent = _chat_agent()
    assert rss.pause_surface(agent) is None
    assert rss.pause_error(agent) is None
    assert rss.restart_pause_bound(agent, time.time()) is None
    # Today's phased path still soft-stops a chat turn at its step boundary.
    assert rss.soft_stop_requested(agent) is True


# ── the dynamic deadline in the stream monitor (§4.2 checkpoint 4) ──────────────────────────

def _hanging_stream_agent(base_url):
    agent = _chat_agent(base_url=base_url)
    agent._buffer_diagnostic_status = lambda *a, **k: None
    agent._touch_activity = lambda *a, **k: None
    agent._emit_wait_notice = lambda *a, **k: None
    agent._emit_diagnostic_wait = lambda *a, **k: None
    return agent


def _run_streaming_call(agent, on_create, *, timeout=25.0):
    """Drive one ``_StreamingCall.run()`` on its own thread; return (outcome, calls)."""
    calls = []

    def create(**kwargs):
        calls.append(kwargs.get("model"))
        return on_create(**kwargs)

    client = MagicMock()
    client.chat.completions.create.side_effect = create
    outcome = {}

    def _run():
        try:
            with patch("run_agent.AIAgent._create_request_openai_client", return_value=client), \
                    patch("run_agent.AIAgent._close_request_openai_client"):
                outcome["value"] = agent._interruptible_streaming_api_call(
                    {"model": "test-model", "messages": [{"role": "user", "content": "hi"}]})
        except BaseException as exc:  # recorded for the assertions
            outcome["error"] = exc

    caller = threading.Thread(target=_run, name="ordered-pause-caller", daemon=True)
    caller.start()
    caller.join(timeout=timeout)
    return caller, outcome, calls


class _NeverRespondingStream:
    """A stream that yields no chunks for as long as the test lets it run."""

    def __init__(self, release: threading.Event):
        self.release = release
        self.response = MagicMock(headers={})

    def __iter__(self):
        self.release.wait(timeout=20.0)
        return iter(())

    def close(self):
        return None


@pytest.mark.parametrize("base_url", [
    "http://127.0.0.1:9/v1",              # loopback: ``is_local_server`` true, stale floor 900 s
    "https://api.example.com/v1",          # remote-looking: stale floor 180 s
], ids=["loopback", "remote"])
def test_the_dynamic_deadline_aborts_one_call_and_opens_no_second_connection(home, monkeypatch, base_url):
    """§9: cap=2 cuts the stream at ~2 s on BOTH base_urls (never through the 180/900 s resolver),
    the abandon channel carries a ``RestartPauseError``, and no second connection is opened."""
    from agent import restart_soft_stop as rss_mod

    monkeypatch.setenv("HERMES_RESTART_REQUEST_COMPLETION_CAP", "2")
    _publish(home, phase="sessions")  # chat pauses once the board is quiet (§1/§5)
    agent = _hanging_stream_agent(base_url)
    release = threading.Event()

    def _open(**kwargs):
        return _NeverRespondingStream(release)

    try:
        caller, outcome, calls = _run_streaming_call(agent, _open)
    finally:
        release.set()

    assert not caller.is_alive(), "the call never ended: the cap never fired"
    assert isinstance(outcome.get("error"), rss_mod.RestartPauseError), outcome
    assert len(calls) == 1, f"a second connection was opened: {calls}"


def test_flag_off_opens_the_retry_connection(home, monkeypatch):
    """Control: with ``restart_ordered: false`` the same failing attempt IS retried (today's code)."""
    monkeypatch.setenv("HERMES_STREAM_RETRIES", "1")
    _publish(home, ordered=False)
    agent = _hanging_stream_agent("https://api.example.com/v1")
    calls = []

    def _open(**kwargs):
        calls.append(1)
        raise httpx.ReadError("dropped")

    with patch("agent.retry_utils.jittered_backoff", lambda *a, **k: 0.0):
        caller, _outcome, _ = _run_streaming_call(agent, _open)
    assert not caller.is_alive()
    assert len(calls) == 2, f"flag off must retry the transient drop: {calls}"


# ── the K3 unit test: a cancelled attempt raises out of run() ───────────────────────────────

def _bare_streaming_call(agent):
    from agent.chat_completion_helpers import _StreamingCall

    call = _StreamingCall(agent, {"model": "test-model"}, None)
    call._resolve_stale_timeout()
    call._call_done = threading.Event()
    call._monitor_interrupted = {"yes": False}
    call.worker = None  # inline mode: ``run()`` drives ``_call`` on this thread
    call._forget_calls = []
    real_forget = call._forget_invisible_deltas

    def _tracked(exc):
        call._forget_calls.append(exc)
        return real_forget(exc)

    call._forget_invisible_deltas = _tracked
    return call


def _cancelled_call_shape(agent, *, abandon_error, visible_text=False):
    """``_call`` returns with nothing set (the monitor-cancel shape), as RAN on main-rick."""
    call = _bare_streaming_call(agent)
    call._request_cancelled["value"] = True
    if visible_text:
        call.deltas_were_sent["yes"] = True
        agent._current_streamed_assistant_text = "Hello there"
    call._abandon_error = abandon_error

    def _call():
        return None

    call._call = _call
    return call


def test_a_cancelled_attempt_raises_the_pause_out_of_run_without_deltas(home):
    """r2 K3: the plain cancel leaves ``result`` unset and ``run()`` returns None. The monitor's
    pause sets ``_abandon_error``; ``run()`` must raise it instead."""
    agent = _chat_agent()
    err = rss.RestartPauseError(rss.SURFACE_KANBAN)
    call = _cancelled_call_shape(agent, abandon_error=err)
    with pytest.raises(rss.RestartPauseError):
        call.run()


def test_a_cancelled_attempt_raises_the_pause_out_of_run_with_visible_text(home):
    """The pause bypasses ``_partial_stream_stub``: visible text must not turn it into a
    continuation stub on a card that is being parked (r2 M6)."""
    agent = _chat_agent()
    err = rss.RestartPauseError(rss.SURFACE_CHAT)
    call = _cancelled_call_shape(agent, abandon_error=err, visible_text=True)
    with pytest.raises(rss.RestartPauseError):
        call.run()


def test_a_plain_cancel_without_the_abandon_error_returns_none(home):
    """Documents why the plain cancel is insufficient: no pause error is raised, and a future
    refactor that drops ``_abandon_error`` fails here rather than reopening the turn-level retry."""
    agent = _chat_agent()
    call = _cancelled_call_shape(agent, abandon_error=None)
    assert call.run() is None


def test_the_pause_does_not_run_the_invisible_delta_reset(home):
    """A deliberate stop must not be logged as an undelivered stream failure (§4.2.4)."""
    agent = _chat_agent()
    call = _cancelled_call_shape(agent, abandon_error=rss.RestartPauseError(rss.SURFACE_KANBAN))
    with pytest.raises(rss.RestartPauseError):
        call.run()
    assert call._forget_calls == []


# ── checkpoint 3b: the retry boundary sets result["error"] and returns ──────────────────────

def test_the_retry_boundary_pauses_instead_of_opening_attempt_two(home, monkeypatch):
    """§9: under a published ordered phase a failing attempt does not start attempt 2."""
    monkeypatch.setenv("HERMES_STREAM_RETRIES", "2")
    _publish(home, phase="sessions")
    agent = _hanging_stream_agent("https://api.example.com/v1")
    calls = []

    def _open(**kwargs):
        calls.append(1)
        raise httpx.ReadError("dropped")

    with patch("agent.retry_utils.jittered_backoff", lambda *a, **k: 0.0):
        caller, outcome, _ = _run_streaming_call(agent, _open)

    assert not caller.is_alive()
    assert isinstance(outcome.get("error"), rss.RestartPauseError), outcome
    assert len(calls) == 1, f"attempt 2 opened under an ordered phase: {calls}"


def test_flag_off_retry_boundary_still_retries(home, monkeypatch):
    """Control for the same test: ``restart_phased: true, restart_ordered: false`` retries."""
    monkeypatch.setenv("HERMES_STREAM_RETRIES", "1")
    _publish(home, ordered=False)
    agent = _hanging_stream_agent("https://api.example.com/v1")
    calls = []

    def _open(**kwargs):
        calls.append(1)
        raise httpx.ReadError("dropped")

    with patch("agent.retry_utils.jittered_backoff", lambda *a, **k: 0.0):
        caller, _outcome, _ = _run_streaming_call(agent, _open)
    assert not caller.is_alive()
    assert len(calls) == 2


def test_a_pause_passed_into_the_stream_error_handler_is_never_retried(home):
    """``_handle_stream_error`` refuses a pause outright: it must not fall into the
    ``StreamLifetimeExceeded`` transient branch, be classified, or be retried."""
    agent = _chat_agent()
    call = _bare_streaming_call(agent)
    err = rss.RestartPauseError(rss.SURFACE_KANBAN)
    assert call._handle_stream_error(err, 0, 2) is False
    assert call.result["error"] is err


# ── checkpoint 3: the turn-level branch, per surface ────────────────────────────────────────

def _handle_api_error(agent, api_error, messages=None, history=None):
    from agent.turn_api_error import handle_api_error

    return handle_api_error(
        agent, api_error=api_error, _retry=None, thinking_spinner=None, messages=messages or [],
        api_messages=[], api_kwargs={}, system_message="", active_system_prompt="",
        conversation_history=history or [], approx_tokens=0, retry_count=0, max_retries=3,
        compression_attempts=0, max_compression_attempts=3, api_call_count=1, api_request_id="r",
        api_start_time=time.time(), effective_task_id="t", turn_id="u")


def test_a_chat_turn_pauses_as_a_soft_stop_not_a_kanban_pause(home, monkeypatch):
    """r3 reviewer note 1: a chat turn exits ``soft_stop_restart_pending`` so the gateway writes
    ``resume_pending`` — NOT ``kanban_restart_pause``."""
    _publish(home, phase="sessions")
    agent = _chat_agent(eligible=True)
    agent._persist_session = lambda *a, **k: None
    agent.clear_interrupt = lambda **k: True
    err = rss.RestartPauseError(rss.SURFACE_CHAT)
    verdict = _handle_api_error(agent, err)
    assert verdict.action == "return"
    assert verdict.result["interrupted"] is True
    assert verdict.result["turn_exit_reason"] == rss.EXIT_REASON
    assert rss.is_soft_stop_result(verdict.result) is True


@pytest.mark.asyncio
async def test_a_chat_turn_that_hits_the_dynamic_deadline_writes_resume_pending(home, monkeypatch):
    """Reviewer note 1, end to end: the monitor's deadline cut -> ``RestartPauseError(chat)`` ->
    checkpoint 3 -> ``soft_stop_restart_pending`` -> the gateway writes ``resume_pending``.

    Nothing here stubs the marker: the real ``GatewayTurnMixin._hmwa_shape_agent_response`` runs
    over a real ``SessionStore``, so the assertion is that the resumed session is what the boot
    auto-resume sweeps for.
    """
    from gateway.config import GatewayConfig, Platform
    from gateway.run_turn import GatewayTurnMixin
    from gateway.session import AsyncSessionStore, SessionSource, SessionStore

    monkeypatch.setenv("HERMES_RESTART_REQUEST_COMPLETION_CAP", "2")
    _publish(home, phase="sessions")
    agent = _hanging_stream_agent("https://api.example.com/v1")
    release = threading.Event()

    def _open(**kwargs):
        return _NeverRespondingStream(release)

    try:
        caller, outcome, calls = _run_streaming_call(agent, _open)
    finally:
        release.set()
    assert not caller.is_alive()
    err = outcome.get("error")
    assert isinstance(err, rss.RestartPauseError) and err.surface == rss.SURFACE_CHAT
    assert len(calls) == 1

    agent._persist_session = lambda *a, **k: None
    agent.clear_interrupt = lambda **k: True
    verdict = _handle_api_error(agent, err)
    assert verdict.action == "return"
    assert rss.is_soft_stop_result(verdict.result) is True

    store = SessionStore(sessions_dir=home.parent / "sessions", config=GatewayConfig())
    source = SessionSource(platform=Platform.DISCORD, chat_id="ordered-chat", user_id="u")
    entry = store.get_or_create_session(source)

    class _TurnRunner(GatewayTurnMixin):
        def __init__(self, session_store):
            self.async_session_store = AsyncSessionStore(session_store)
            self._restart_soft_stop_sessions = set()

        async def _clear_restart_failure_count(self, *_a, **_k):
            return None

    runner = _TurnRunner(store)
    await runner._hmwa_shape_agent_response(
        verdict.result,
        SimpleNamespace(chat_id=entry.session_key, platform=Platform.DISCORD, is_bot=False),
        history=[], session_entry=entry, session_key=entry.session_key,
        _quick_key=entry.session_key, run_generation=0,
        _run_start_session_id=entry.session_id, _platform_name="discord", _msg_start_time=0.0,
    )
    marked = store._entries[entry.session_key]
    assert marked.resume_pending is True
    assert marked.resume_reason == rss.RESUME_REASON
    assert entry.session_key in runner._restart_soft_stop_sessions


def test_a_kanban_worker_pauses_as_kanban_restart_pause(home, monkeypatch, tmp_path):
    """The same checkpoint on a dispatcher-owned worker parks the card."""
    from hermes_cli import kanban_db as kb
    from hermes_cli import kanban_db_connect as kbc

    monkeypatch.setenv("HERMES_KANBAN_TASK", "t-ordered")
    monkeypatch.setenv("HERMES_PROFILE", "ordered-worker")
    monkeypatch.delenv("HERMES_SESSION_ID", raising=False)
    kb._INITIALIZED_PATHS.clear()
    kb.init_db()
    conn = kbc.connect()
    try:
        tid = kb.create_task(conn, title="card", assignee="ordered-worker")
        kb.claim_task(conn, tid)
        run_id = kb._current_run_id(conn, tid)
    finally:
        conn.close()
    monkeypatch.setenv("HERMES_KANBAN_TASK", tid)
    monkeypatch.setenv("HERMES_KANBAN_RUN_ID", str(run_id))
    monkeypatch.setattr("tools.kanban_tools._is_dispatcher_owned_worker", lambda: True)
    _publish(home)

    agent = _chat_agent(eligible=False)
    agent._persist_session = lambda *a, **k: None
    agent.clear_interrupt = lambda **k: True
    err = rss.RestartPauseError(rss.SURFACE_KANBAN)
    verdict = _handle_api_error(agent, err)
    assert verdict.action == "return"
    from agent import kanban_restart_pause as krp
    assert verdict.result["turn_exit_reason"] == krp.EXIT_REASON
    assert rss.is_soft_stop_result(verdict.result) is False
    conn = kbc.connect()
    try:
        row = conn.execute("SELECT status FROM tasks WHERE id=?", (tid,)).fetchone()
        run = conn.execute("SELECT outcome FROM task_runs WHERE task_id=?", (tid,)).fetchone()
    finally:
        conn.close()
    assert row["status"] in ("ready", "todo") and run["outcome"] == "interrupted"


def test_checkpoint_three_is_inert_with_the_flag_off(home):
    """Flag off: an ordinary error goes through classification exactly as today."""
    _publish(home, ordered=False)
    agent = _chat_agent(eligible=True)
    agent._persist_session = lambda *a, **k: None
    err = httpx.ReadError("dropped")
    with patch("agent.turn_api_error.recover_before_classification", lambda *a, **k: (False, "")), \
            patch("agent.turn_api_error.classify_api_error") as classify:
        classify.side_effect = AssertionError("classification should run with the flag off")
        with pytest.raises(AssertionError):
            _handle_api_error(agent, err)


# ── codex: the pause at the retry boundary, through _NonStreamRequest.run() ─────────────────

def test_codex_retry_boundary_raises_the_pause_through_the_nonstream_request(home):
    """r3 reviewer note 2: the codex pause path runs on ``_NonStreamRequest``'s worker thread.
    Driving ``run()`` must surface ``RestartPauseError`` on the caller's thread (so checkpoint 3
    can pause the turn) and must not open a second codex attempt."""
    from agent import codex_runtime
    from agent.chat_completion_nonstream import _NonStreamRequest

    _publish(home, phase="sessions")
    agent = _chat_agent()
    agent.api_mode = "codex_responses"
    agent._compute_non_stream_stale_timeout = lambda kwargs: 30.0
    agent._create_request_openai_client = lambda **kw: MagicMock()
    agent._close_request_openai_client = lambda *a, **k: None
    attempts = []

    def _fake_stream(*args, **kwargs):
        attempts.append(1)
        raise httpx.ReadError("dropped")

    request = _NonStreamRequest(agent, {"model": "test-model", "messages": []})
    with patch("agent.relay_llm.stream", _fake_stream):
        with pytest.raises(rss.RestartPauseError):
            request.run()
    assert len(attempts) == 1, f"the codex retry opened attempt 2: {attempts}"


def test_codex_retry_boundary_is_inert_with_the_flag_off(home):
    """Control: with the flag off the codex loop takes its usual retry path."""
    from agent import codex_runtime
    from agent.chat_completion_nonstream import _NonStreamRequest

    _publish(home, ordered=False)
    agent = _chat_agent()
    agent.api_mode = "codex_responses"
    agent._compute_non_stream_stale_timeout = lambda kwargs: 30.0
    agent._create_request_openai_client = lambda **kw: MagicMock()
    agent._close_request_openai_client = lambda *a, **k: None
    attempts = []

    def _fake_stream(*args, **kwargs):
        attempts.append(1)
        raise httpx.ReadError("dropped")

    request = _NonStreamRequest(agent, {"model": "test-model", "messages": []})
    with patch("agent.relay_llm.stream", _fake_stream):
        with pytest.raises(httpx.ReadError):
            request.run()
    assert len(attempts) == 2, "flag off must keep the codex retry"


# ── the handoff (§4.3) ──────────────────────────────────────────────────────────────────────

def test_build_handoff_names_abandoned_tool_calls_and_rewords_the_disk_claim():
    from agent.kanban_restart_pause import WORKER_HANDOFF_PREFIX, build_handoff

    calls = [
        {"id": "c1", "function": {"name": "terminal", "arguments": '{"command": "rm -rf build"}'}},
        {"id": "c2", "function": {"name": "write_file", "arguments": '{"path": "a.py"}'}},
    ]
    messages = [
        {"role": "user", "content": "go"},
        {"role": "assistant", "content": "working on it"},
        {"role": "tool", "tool_call_id": "x", "content": "line one\nline two"},
    ]
    body = build_handoff(messages, pending_tool_calls=calls)
    assert body.startswith(WORKER_HANDOFF_PREFIX)
    assert "terminal" in body and "write_file" in body
    assert '{"command": "rm -rf build"}' in body
    assert "Last tool result: line one" in body
    # M3: guidance, not a claim the parking code cannot verify.
    assert "Writes that completed before the pause are on disk" in body
    assert "may be partial — check the file before re-running it" in body
    assert "files on disk are intact" not in body


def test_build_handoff_falls_back_to_an_unanswered_tail():
    from agent.kanban_restart_pause import build_handoff

    messages = [
        {"role": "user", "content": "go"},
        {"role": "assistant", "content": "", "tool_calls": [
            {"id": "c9", "function": {"name": "search_files", "arguments": '{"pattern": "x"}'}}]},
    ]
    body = build_handoff(messages)
    assert "search_files" in body and "not executed" in body


def test_handoff_arguments_are_digested_not_dumped():
    from agent.kanban_restart_pause import build_handoff

    long_args = json.dumps({"blob": "x" * 5000})
    body = build_handoff([], pending_tool_calls=[
        {"id": "c1", "function": {"name": "terminal", "arguments": long_args}}])
    assert "x" * 301 not in body and "…" in body
