"""Kanban worker pause for a phased gateway restart (C3).

Real temp board, real park; the model call is simulated as the point where the worker polls the latch.
"""
from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import time
from types import SimpleNamespace

import pytest

from agent import kanban_restart_pause as krp
import agent.conversation_loop  # (bootstraps before the home I/O guard is armed)
from agent.turn_iteration_prep import begin_iteration


@pytest.fixture
def worker(monkeypatch, tmp_path):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setenv("HERMES_PROFILE", "pause-worker")
    monkeypatch.delenv("HERMES_SESSION_ID", raising=False)
    from pathlib import Path as _Path
    monkeypatch.setattr(_Path, "home", lambda: tmp_path)
    from hermes_cli import kanban_db as kb
    from hermes_cli import kanban_db_connect as kbc
    kb._INITIALIZED_PATHS.clear()
    kb.init_db()
    conn = kbc.connect()
    try:
        tid = kb.create_task(conn, title="card", assignee="pause-worker")
        kb.claim_task(conn, tid)
        run_id = kb._current_run_id(conn, tid)
        fails = conn.execute("SELECT consecutive_failures FROM tasks WHERE id=?", (tid,)).fetchone()[0]
    finally:
        conn.close()
    monkeypatch.setenv("HERMES_KANBAN_TASK", tid)
    monkeypatch.setenv("HERMES_KANBAN_RUN_ID", str(run_id))
    from tools import kanban_tools as kt
    monkeypatch.setattr(kt, "_is_dispatcher_owned_worker", lambda: True)
    return SimpleNamespace(tid=tid, home=home, fails=fails)


def _publish(home, phase, requested=True):
    rec = {"restart_requested": requested, "updated_at": time.strftime("%Y-%m-%dT%H:%M:%S+00:00", time.gmtime())}
    if phase:
        rec["restart_phase"] = phase
    (home / "gateway_state.json").write_text(json.dumps(rec))
    _reset_record_cache()


def _reset_record_cache():
    """The record read is cached ~1 s by file identity; a test rewrite must be visible at once."""
    from agent import restart_soft_stop as rss
    rss._RECORD_CACHE.update(key=None, fields=None, at=0.0)


def _publish_ordered(home, phase="board", deadline_in=60.0, ordered=True, requested=True,
                     updated_age_s=0.0):
    """An ordered-restart snapshot: the mode travels with the phase, as ``_update_runtime_status``
    publishes it. ``deadline_in`` is seconds from now (negative = a stale, past deadline);
    ``updated_age_s`` backdates ``updated_at`` past the 120 s runtime-status TTL."""
    rec = {
        "restart_requested": requested,
        "restart_ordered": ordered,
        "restart_phase": phase,
        "restart_deadline_at": round(time.time() + deadline_in, 1),
        "updated_at": time.strftime("%Y-%m-%dT%H:%M:%S+00:00", time.gmtime(time.time() - updated_age_s)),
    }
    (home / "gateway_state.json").write_text(json.dumps(rec))
    _reset_record_cache()


def _card(tid):
    from hermes_cli import kanban_db_connect as kbc
    conn = kbc.connect()
    try:
        row = conn.execute("SELECT status, consecutive_failures, worker_pid FROM tasks WHERE id=?", (tid,)).fetchone()
        run = conn.execute("SELECT status, outcome FROM task_runs WHERE task_id=?", (tid,)).fetchone()
        comments = conn.execute("SELECT body, id FROM task_comments WHERE task_id=? ORDER BY id", (tid,)).fetchall()
        events = conn.execute("SELECT kind, payload, id FROM task_events WHERE task_id=? ORDER BY id", (tid,)).fetchall()
        return row, run, comments, events
    finally:
        conn.close()


def test_latch_needs_a_published_phase(worker):
    _publish(worker.home, None)                       # restart pending, flag off: no phase published
    assert krp.pause_requested() is False
    _publish(worker.home, "board", requested=False)
    assert krp.pause_requested() is False
    _publish(worker.home, "board")
    assert krp.pause_requested() is True


def test_latch_is_off_for_non_workers(worker, monkeypatch):
    _publish(worker.home, "board")
    monkeypatch.delenv("HERMES_KANBAN_TASK")
    assert krp.pause_requested() is False


def test_pause_writes_handoff_before_park_and_spends_no_retry(worker):
    _publish(worker.home, "board")
    msgs = [{"role": "assistant", "content": "parsed the config; wiring the flag next"}]
    assert krp.pause_run(msgs) is True
    row, run, comments, events = _card(worker.tid)
    assert row["status"] in ("ready", "todo") and row["consecutive_failures"] == worker.fails
    assert run["outcome"] == "interrupted"
    assert len(comments) == 1 and "[handoff]" in comments[0]["body"] and "wiring the flag next" in comments[0]["body"]
    interrupted = next(e for e in events if e["kind"] == "interrupted")
    assert json.loads(interrupted["payload"])["parked_before_shutdown"] is True


def test_comment_is_written_before_the_park(worker, monkeypatch):
    order = []
    from hermes_cli import kanban_db as kb
    from hermes_cli import kanban_shutdown_park as ksp
    real_comment, real_park = kb.add_comment, ksp.park_run
    monkeypatch.setattr(kb, "add_comment", lambda *a, **k: order.append("comment") or real_comment(*a, **k))
    monkeypatch.setattr(ksp, "park_run", lambda *a, **k: order.append("park") or real_park(*a, **k))
    krp.pause_run([])
    assert order == ["comment", "park"]


def test_failed_comment_still_parks_and_marks_handoff_missing(worker, monkeypatch):
    from hermes_cli import kanban_db as kb

    def boom(*a, **k):
        raise RuntimeError("db busy")

    monkeypatch.setattr(kb, "add_comment", boom)
    assert krp.pause_run([]) is True
    _row, run, comments, events = _card(worker.tid)
    assert comments == [] and run["outcome"] == "interrupted"
    payload = json.loads(next(e for e in events if e["kind"] == "interrupted")["payload"])
    assert payload["handoff_missing"] is True


def test_pause_after_response_exits_the_turn_and_runs_no_tools(worker):
    _publish(worker.home, "board")
    state = SimpleNamespace(messages=[], interrupted=False, _turn_exit_reason="unknown")
    assert krp.pause_after_response(object(), state) is True
    assert state.interrupted is True and state._turn_exit_reason == krp.EXIT_REASON
    assert _card(worker.tid)[1]["outcome"] == "interrupted"


def test_no_pause_without_a_phase_so_flag_off_is_inert(worker):
    _publish(worker.home, None)
    state = SimpleNamespace(messages=[], interrupted=False, _turn_exit_reason="unknown")
    assert krp.pause_after_response(object(), state) is False
    assert state.interrupted is False
    assert _card(worker.tid)[0]["status"] == "running"


def test_ordered_latch_keys_on_the_deadline_not_the_120s_freshness(worker):
    """§5/§8: under ``restart_ordered`` the latch is the published record's deadline bound.

    A snapshot older than the 120 s runtime-status TTL must NOT disable checkpoints 1/2 while the
    ordered deadline is still live: the board phase alone can last 360 s, so freshness would let a
    worker open a new provider call (checkpoint 1) and run the tool calls of a completed response
    (checkpoint 2) after the pause was decided.
    """
    _publish_ordered(worker.home, phase="board", deadline_in=300.0, updated_age_s=130.0)
    from agent import restart_soft_stop as rss
    assert rss.restart_record().honoured is True          # deadline bound holds
    assert rss.restart_pending() is False                 # the old expression's freshness check
    assert krp.pause_requested() is True

    # Checkpoint 2: the completed response's tool calls do not run.
    state = SimpleNamespace(messages=[], interrupted=False, _turn_exit_reason="unknown")
    assert krp.pause_after_response(object(), state) is True
    assert state.interrupted is True and state._turn_exit_reason == krp.EXIT_REASON
    assert _card(worker.tid)[1]["outcome"] == "interrupted"


def test_flag_off_latch_keeps_the_120s_freshness_check(worker):
    """Control: with ``restart_ordered`` off, a stale snapshot is today's no-pause."""
    _publish_ordered(worker.home, phase="board", deadline_in=300.0, ordered=False, updated_age_s=130.0)
    assert krp.pause_requested() is False
    state = SimpleNamespace(messages=[], interrupted=False, _turn_exit_reason="unknown")
    assert krp.pause_after_response(object(), state) is False
    assert _card(worker.tid)[0]["status"] == "running"


def test_ordered_latch_still_drops_a_deadline_in_the_past(worker):
    """§5: a phase left behind by a dead gateway must not pause a worker forever."""
    _publish_ordered(worker.home, phase="board", deadline_in=-30.0)
    assert krp.pause_requested() is False


def test_iteration_start_pauses_before_the_next_provider_call(worker):
    _publish(worker.home, "board")
    agent = SimpleNamespace(
        _drain_pending_redirect=lambda: None, _checkpoint_mgr=SimpleNamespace(new_turn=lambda: None),
        _interrupt_requested=False, _restart_soft_stop_eligible=False, quiet_mode=True,
    )
    verdict = begin_iteration(agent, messages=[], conversation_history=[], original_user_message="x",
                              api_call_count=1, interrupted=False, _turn_exit_reason="unknown")
    assert verdict.action == "break" and verdict._turn_exit_reason == krp.EXIT_REASON
    assert _card(worker.tid)[1]["outcome"] == "interrupted"


def test_iteration_start_ignores_the_first_call_and_flag_off(worker):
    agent = SimpleNamespace(
        _drain_pending_redirect=lambda: None, _checkpoint_mgr=SimpleNamespace(new_turn=lambda: None),
        _interrupt_requested=False, _restart_soft_stop_eligible=False, quiet_mode=True,
        iteration_budget=SimpleNamespace(consume=lambda: True, used=0, remaining=5),
        _budget_grace_call=False, max_iterations=9, _tool_interrupt_reason=None,
        _touch_activity=lambda *_a, **_k: None,
    )
    _publish(worker.home, "board")
    first = begin_iteration(agent, messages=[], conversation_history=[], original_user_message="x",
                            api_call_count=0, interrupted=False, _turn_exit_reason="unknown")
    assert first.action == "fallthrough" and first._turn_exit_reason != krp.EXIT_REASON
    _publish(worker.home, None)  # flag off: a restart is pending but no phase is published
    later = begin_iteration(agent, messages=[], conversation_history=[], original_user_message="x",
                            api_call_count=2, interrupted=False, _turn_exit_reason="unknown")
    assert later.action == "fallthrough" and later._turn_exit_reason != krp.EXIT_REASON
    assert _card(worker.tid)[0]["status"] == "running"


def test_a_dangling_tool_call_tail_gets_results_on_replay():
    """Belt: a latch miss that persisted an assistant tool_calls row still replays without orphans."""
    from agent.compaction.assembly import canonicalize_replay_history
    history = [
        {"role": "user", "content": "go"},
        {"role": "assistant", "content": "", "tool_calls": [
            {"id": "c1", "type": "function", "function": {"name": "terminal", "arguments": "{}"}}]},
    ]
    out = canonicalize_replay_history(history)
    call_ids = {tc["id"] for m in out if m.get("role") == "assistant" for tc in m.get("tool_calls") or []}
    result_ids = {m.get("tool_call_id") for m in out if m.get("role") == "tool"}
    assert call_ids <= result_ids


def test_worker_killed_mid_request_is_parked_from_files_no_retry(worker):
    """A worker that is mid model request when the deadline force starts is cut: the gateway parks it
    from files (handoff first, then signal) and the card respawns with no retry spent."""
    from hermes_cli import kanban_db_connect as kbc
    from hermes_cli.kanban_shutdown_park import park_owned_runs, signal_parked
    child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
    conn = kbc.connect()
    try:
        conn.execute("UPDATE tasks SET worker_pid=? WHERE id=?", (child.pid, worker.tid))
        conn.commit()
    finally:
        conn.close()
    try:
        parked = park_owned_runs("gateway restart", owner_pid=os.getpid(), handoff="parked by the deadline test")
        assert [p["task_id"] for p in parked] == [worker.tid]
        row, run, comments, _ = _card(worker.tid)
        assert row["status"] in ("ready", "todo") and row["consecutive_failures"] == worker.fails
        assert run["outcome"] == "interrupted" and "parked by the deadline test" in comments[0]["body"]
        assert child.poll() is None          # the park came BEFORE any signal
        signal_parked(parked)
        child.wait(timeout=10)
        assert child.returncode == -signal.SIGTERM
    finally:
        if child.poll() is None:
            child.kill()


def test_loop_helper_pauses_a_worker_and_skips_non_workers(worker, monkeypatch):
    from agent.conversation_loop import _kanban_pause_after_response
    _publish(worker.home, "board")
    state = SimpleNamespace(messages=[], interrupted=False, _turn_exit_reason="unknown")
    assert _kanban_pause_after_response(object(), state) is True
    assert state._turn_exit_reason == krp.EXIT_REASON
    monkeypatch.delenv("HERMES_KANBAN_TASK")
    fresh = SimpleNamespace(messages=[], interrupted=False, _turn_exit_reason="unknown")
    assert _kanban_pause_after_response(object(), fresh) is False


def test_loop_checks_the_latch_after_the_response_and_before_the_tool_round():
    """Structural: the hook sits between response intake and the tool round, so no tool call runs."""
    import inspect
    from agent import conversation_loop
    src = inspect.getsource(conversation_loop)
    hook = src.index("_kanban_pause_after_response(agent, s):\n                break")
    assert src.index("_run_phase(normalize_model_response, agent, s)") < hook < src.index(
        "run_tool_round if s.assistant_message.tool_calls else finish_text_response")
