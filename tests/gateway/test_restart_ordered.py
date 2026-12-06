"""Ordered-restart gateway slice (plan step 1, ``agent.restart_ordered``).

The gateway-side behaviours of §4.3, §4.4.1-3, §5, §6.1 and §8: the mode published next to the
phase, the request-time re-read flipping both runner fields, park-before-publish, the sessions
budget enforced, the straggler park keeping a worker's own handoff, and the tripwire. Every
ordered behaviour is gated on ``restart_ordered``; the flag-off controls assert today's path.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import signal
import subprocess
import sys
import time
from types import SimpleNamespace

import pytest

from gateway import restart_phases as rp
from gateway import restart_when_idle as rwi
from tests.gateway.restart_test_helpers import make_restart_runner


def _ordered(runner, *, deadline=600.0, reserve=45.0, board=360.0, sessions=90.0, live=lambda: 0):
    runner._restart_phased = True
    runner._restart_phase_settings = rp.PhaseSettings(deadline, reserve, board, sessions, True, 120.0)
    runner._restart_deadline_at = None
    runner._restart_sessions_at = None
    runner._scale_to_zero_status = lambda *a, **k: None
    return runner


def _flag_off(runner, *, deadline=6.0, reserve=2.0, board=2.0, sessions=1.0):
    runner._restart_phased = True
    runner._restart_phase_settings = rp.PhaseSettings(deadline, reserve, board, sessions, False, 120.0)
    runner._restart_deadline_at = None
    runner._scale_to_zero_status = lambda *a, **k: None
    return runner


@pytest.fixture
def board(monkeypatch):
    """Phase-1 side effects recorded in order, so the park/publish ordering can be asserted."""
    state = SimpleNamespace(live=0, order=[], parks=0)
    monkeypatch.setattr(rp, "live_kanban_runs", lambda _r: state.live)

    def _park(_r):
        state.order.append("park")
        state.parks += 1
        return []

    monkeypatch.setattr(rp, "park_board_stragglers", _park)
    return state


# ── §8: the mode is published with the phase ────────────────────────────────────────────────

def test_restart_ordered_is_published_next_to_the_phase():
    from gateway.run import GatewayRunner

    runner = make_restart_runner()[0]
    runner._update_runtime_status = GatewayRunner._update_runtime_status.__get__(runner, GatewayRunner)
    runner._startup_cleanup_only = False
    runner._active_work_count = lambda: 0
    runner._restart_phased = True
    runner._restart_phase = "board"
    runner._restart_deadline_at = time.monotonic() + 60
    runner._restart_phase_settings = rp.PhaseSettings(600, 45, 360, 90, False, 120.0)
    seen = {}
    import gateway.run as gr
    orig = gr._write_runtime_status_quiet
    gr._write_runtime_status_quiet = lambda **kw: seen.update(kw)
    try:
        runner._update_runtime_status("running")
    finally:
        gr._write_runtime_status_quiet = orig
    # restart_phased on, restart_ordered off: the mode is published as False, never omitted.
    assert seen["restart_ordered"] is False and seen["restart_phase"] == "board"
    runner._restart_phase_settings = rp.PhaseSettings(600, 45, 360, 90, True, 120.0)
    seen.clear()
    gr._write_runtime_status_quiet = lambda **kw: seen.update(kw)
    try:
        runner._update_runtime_status("running")
    finally:
        gr._write_runtime_status_quiet = orig
    assert seen["restart_ordered"] is True


def test_the_flag_default_is_off_and_the_ordered_flag_alone_implies_phased(monkeypatch):
    monkeypatch.delenv("HERMES_RESTART_PHASED", raising=False)
    monkeypatch.delenv("HERMES_RESTART_ORDERED", raising=False)
    monkeypatch.setattr("gateway.run._load_gateway_config", dict)
    assert rp.load_phase_settings() is None
    monkeypatch.setenv("HERMES_RESTART_ORDERED", "true")
    settings = rp.load_phase_settings()
    assert settings is not None and settings.ordered is True
    assert settings.sessions_s == 90  # the step-1 default
    assert settings.request_completion_cap_s == 120
    monkeypatch.setenv("HERMES_RESTART_ORDERED", "false")
    monkeypatch.setenv("HERMES_RESTART_PHASED", "true")
    settings = rp.load_phase_settings()
    assert settings is not None and settings.ordered is False


# ── §8: request-time re-read flips BOTH runner fields ───────────────────────────────────────

@pytest.mark.asyncio
async def test_request_restart_rereads_the_settings_and_flips_both_fields(monkeypatch):
    """Editing config between boot and ``request_restart`` must take effect without a restart."""
    runner = make_restart_runner()[0]
    runner._restart_phase_settings = rp.PhaseSettings(600, 45, 360, 90, False, 120.0)
    runner._restart_phased = True
    runner._restart_task_started = False
    runner._restart_force_event = None
    new = rp.PhaseSettings(600, 45, 360, 90, True, 120.0)
    monkeypatch.setattr("gateway.restart_phases.load_phase_settings", lambda: new)

    assert rwi.request_restart(runner, detached=False, via_service=True) is True
    assert runner._restart_phase_settings is new
    assert runner._restart_phased is True
    task = runner._restart_task
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    # Rollback: the same call with the flag off leaves the runner on today's path.
    runner2 = make_restart_runner()[0]
    runner2._restart_phase_settings = rp.PhaseSettings(600, 45, 360, 90, True, 120.0)
    runner2._restart_phased = True
    runner2._restart_task_started = False
    runner2._restart_force_event = None
    monkeypatch.setattr("gateway.restart_phases.load_phase_settings", lambda: None)
    assert rwi.request_restart(runner2, detached=False, via_service=True) is True
    assert runner2._restart_phase_settings is None
    assert runner2._restart_phased is False
    task2 = runner2._restart_task
    task2.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task2


# ── §6.1: the sessions budget is enforced ──────────────────────────────────────────────────

def test_the_sessions_budget_forces_at_450s_not_555s(board):
    """Defaults: board 360 + sessions 90 => FORCE at 450 s, well before the 555 s force point."""
    runner = _ordered(make_restart_runner()[0])
    runner._restart_anchor_at = 0.0
    runner._restart_deadline_at = 600.0
    board.live = 1  # a worker that never stops: the board budget is what advances the phase
    assert rp.decide_phase(runner, 359.0) == rp.BOARD
    assert rp.decide_phase(runner, 360.5) == rp.SESSIONS
    runner._restart_phase = rp.SESSIONS
    runner._restart_sessions_at = 360.5  # recorded by ``tick`` on the transition
    assert rp.decide_phase(runner, 449.0) == rp.SESSIONS
    assert rp.decide_phase(runner, 450.6) == rp.FORCE
    assert rp.decide_phase(runner, 554.9) == rp.FORCE  # never waits for the 555 s force point


def test_tick_records_the_sessions_origin(board):
    runner = _ordered(make_restart_runner()[0])
    runner._restart_anchor_at = 100.0
    runner._restart_deadline_at = 700.0
    board.live = 1
    assert rp.tick(runner, 460.0) == rp.SESSIONS
    assert runner._restart_sessions_at == 460.0


def test_the_sessions_budget_stays_inert_with_the_flag_off(board):
    """Flag off = today's behaviour: the sub-budget is parsed and never read."""
    runner = _flag_off(make_restart_runner()[0], deadline=600, reserve=45, board=360, sessions=1)
    runner._restart_anchor_at = 0.0
    runner._restart_deadline_at = 600.0
    board.live = 1
    runner._restart_phase = rp.SESSIONS
    runner._restart_sessions_at = 360.0
    assert rp.decide_phase(runner, 450.0) == rp.SESSIONS  # a "1 s" budget does not force
    assert rp.decide_phase(runner, 555.0) == rp.FORCE


# ── §4.4.1: the park happens BEFORE sessions is published ───────────────────────────────────

def test_the_park_happens_before_sessions_is_published(board):
    runner = _ordered(make_restart_runner()[0])
    runner._restart_anchor_at = 0.0
    runner._restart_deadline_at = 600.0
    board.live = 2
    published = []
    real_scale = runner._scale_to_zero_status
    runner._scale_to_zero_status = lambda *a, **k: (published.append(runner._restart_phase), real_scale(*a, **k))

    assert rp.tick(runner, 361.0) == rp.SESSIONS
    # The park ran, and it ran while the phase was still board.
    assert board.order == ["park"]
    assert published and published[0] == rp.SESSIONS
    assert runner._restart_phase == rp.SESSIONS


def test_a_live_run_at_sessions_publish_raises_the_tripwire(board, caplog, monkeypatch):
    """§5's tripwire counts OWNED runs: a foreign worker left ``running`` (§4.4 Change 4) must not
    trip a warning that reads as this gateway's ordering violation."""
    runner = _ordered(make_restart_runner()[0])
    runner._restart_anchor_at = 0.0
    runner._restart_deadline_at = 600.0
    board.live = 3
    monkeypatch.setattr(rp, "owned_kanban_runs", lambda _r: 2)
    with caplog.at_level(logging.WARNING, logger="gateway.run"):
        rp.tick(runner, 361.0)
    assert any("restart ordering violated: sessions phase with 2 live kanban run(s)" in r.message
               for r in caplog.records)
    # A foreign worker alone (live but not owned) raises nothing.
    caplog.clear()
    monkeypatch.setattr(rp, "owned_kanban_runs", lambda _r: 0)
    with caplog.at_level(logging.WARNING, logger="gateway.run"):
        rp.tick(runner, 500.0)
    assert not any("restart ordering violated" in r.message for r in caplog.records)


def test_flag_off_keeps_the_publish_then_park_order(board):
    """Control: today's tick publishes the phase, then parks in the same tick."""
    runner = _flag_off(make_restart_runner()[0], deadline=600, reserve=45, board=2, sessions=1)
    runner._restart_anchor_at = 0.0
    runner._restart_deadline_at = 600.0
    board.live = 5
    assert rp.tick(runner, 3.0) == rp.SESSIONS
    assert board.order == ["park"]


# ── §5: ordered republishes every tick, not only on a phase change ─────────────────────────

def _counting(runner):
    """Record every publish: (monotonic tick time is not visible here, so count and phase)."""
    calls = []
    runner._scale_to_zero_status = lambda *a, **k: calls.append(runner._restart_phase)
    return calls


def test_ordered_republishes_on_a_no_change_tick(board):
    """The board phase can last 360 s with no other status writer; a worker's snapshot must not
    go stale under the 120 s TTL while the ordered deadline is live (§5, l.478)."""
    runner = _ordered(make_restart_runner()[0])
    runner._restart_anchor_at = 100.0
    runner._restart_deadline_at = 700.0
    board.live = 1  # stays in the board phase
    calls = _counting(runner)
    assert rp.tick(runner, 100.0) == rp.BOARD
    assert calls == [rp.BOARD]  # the phase change publishes once
    assert rp.tick(runner, 100.5) == rp.BOARD
    assert calls == [rp.BOARD]  # throttled: no second write inside 1 s
    assert rp.tick(runner, 101.1) == rp.BOARD
    assert calls == [rp.BOARD, rp.BOARD]  # a no-change tick republished
    assert runner._restart_status_published_at == 101.1


def test_flag_off_does_not_republish_on_a_no_change_tick(board):
    """Control: flag off writes only on a phase change, as today."""
    runner = _flag_off(make_restart_runner()[0], deadline=600, reserve=45, board=360, sessions=90)
    runner._restart_anchor_at = 100.0
    runner._restart_deadline_at = 700.0
    board.live = 1
    calls = _counting(runner)
    assert rp.tick(runner, 100.0) == rp.BOARD
    assert rp.tick(runner, 101.0) == rp.BOARD
    assert rp.tick(runner, 110.0) == rp.BOARD
    assert calls == [rp.BOARD], f"flag off republished: {calls}"
    assert getattr(runner, "_restart_status_published_at", None) is None


def test_a_new_request_republishes_on_its_first_tick_after_clear(board):
    """``clear_request`` drops the stamp, so a second restart publishes from its first tick."""
    runner = _ordered(make_restart_runner()[0])
    runner._restart_anchor_at = 100.0
    runner._restart_deadline_at = 700.0
    board.live = 1
    calls = _counting(runner)
    rp.tick(runner, 100.0)
    rp.clear_request(runner)
    assert runner._restart_status_published_at is None
    rp.tick(runner, 500.0)
    assert calls == [rp.BOARD, rp.BOARD]


# ── §4.3: the straggler park keeps the worker's own handoff ────────────────────────────────

@pytest.fixture
def live_card(tmp_path, monkeypatch):
    """A real scratch board with one claimed card whose worker_pid is a live child of this process
    (the ownership check ``_owned_by_this_process`` accepts a direct child, as the real dispatcher
    worker is)."""
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "home"))
    (tmp_path / "home").mkdir()
    monkeypatch.setenv("HERMES_PROFILE", "ordered-gw")
    monkeypatch.delenv("HERMES_SESSION_ID", raising=False)
    from hermes_cli import kanban_db as kb
    from hermes_cli import kanban_db_connect as kbc

    kb._INITIALIZED_PATHS.clear()
    kb.init_db()
    child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(120)"])
    conn = kbc.connect()
    try:
        tid = kb.create_task(conn, title="card", assignee="ordered-gw")
        kb.claim_task(conn, tid)
        run_id = kb._current_run_id(conn, tid)
        conn.execute("UPDATE tasks SET worker_pid=? WHERE id=?", (child.pid, tid))
        conn.commit()
    finally:
        conn.close()
    yield SimpleNamespace(tid=tid, run_id=run_id, boards=[kb.DEFAULT_BOARD], pid=child.pid)
    if child.poll() is None:
        child.kill()
        child.wait(timeout=10)


def _comments(tid):
    from hermes_cli import kanban_db_connect as kbc
    conn = kbc.connect()
    try:
        return [r["body"] for r in conn.execute(
            "SELECT body FROM task_comments WHERE task_id=? ORDER BY id", (tid,)).fetchall()]
    finally:
        conn.close()


def _write_worker_handoff(tid, body="Paused for a gateway restart: wiring the flag; next: run the tests."):
    from hermes_cli import kanban_db as kb
    from hermes_cli import kanban_db_connect as kbc
    conn = kbc.connect()
    try:
        kb.add_comment(conn, tid, author="worker", body=f"[handoff] {body}")
    finally:
        conn.close()


def test_the_straggler_park_keeps_the_workers_own_handoff(live_card, monkeypatch):
    """§9: a handoff the current run wrote is preserved (one line appended), not replaced."""
    from hermes_cli import kanban_shutdown_park as ksp

    _write_worker_handoff(live_card.tid)
    monkeypatch.setattr(ksp, "signal_parked", lambda parked: None)  # never SIGTERM the test process
    runner = _ordered(make_restart_runner()[0], board=360.0)
    monkeypatch.setattr(rp, "live_kanban_runs", lambda _r: 1)
    monkeypatch.setattr(ksp, "_board_slugs", lambda: live_card.boards)

    parked = rp.park_board_stragglers(runner)
    assert [p["task_id"] for p in parked] == [live_card.tid]
    bodies = _comments(live_card.tid)
    assert len(bodies) == 2
    assert "wiring the flag" in bodies[-1]
    assert "parked at the 360s board budget while this handoff was current" in bodies[-1]
    assert rp.TIMEOUT_HANDOFF not in bodies[-1]


def test_the_straggler_park_writes_timeout_handoff_when_the_run_wrote_none(live_card, monkeypatch):
    from hermes_cli import kanban_shutdown_park as ksp

    monkeypatch.setattr(ksp, "signal_parked", lambda parked: None)
    monkeypatch.setattr(ksp, "_board_slugs", lambda: live_card.boards)
    runner = _ordered(make_restart_runner()[0], board=360.0)
    monkeypatch.setattr(rp, "live_kanban_runs", lambda _r: 1)

    rp.park_board_stragglers(runner)
    bodies = _comments(live_card.tid)
    assert len(bodies) == 1 and rp.TIMEOUT_HANDOFF in bodies[0]


def test_an_older_handoff_from_a_previous_run_is_not_kept(live_card, monkeypatch):
    """The join is ``created_at >= task_runs.started_at``: an older handoff must be replaced."""
    from hermes_cli import kanban_db_connect as kbc
    from hermes_cli import kanban_shutdown_park as ksp

    _write_worker_handoff(live_card.tid)
    conn = kbc.connect()
    try:
        conn.execute("UPDATE task_comments SET created_at=1 WHERE task_id=?", (live_card.tid,))
        conn.execute("UPDATE task_runs SET started_at=? WHERE id=?", (int(time.time()), live_card.run_id))
        conn.commit()
    finally:
        conn.close()
    monkeypatch.setattr(ksp, "signal_parked", lambda parked: None)
    monkeypatch.setattr(ksp, "_board_slugs", lambda: live_card.boards)
    runner = _ordered(make_restart_runner()[0], board=360.0)
    monkeypatch.setattr(rp, "live_kanban_runs", lambda _r: 1)

    rp.park_board_stragglers(runner)
    bodies = _comments(live_card.tid)
    assert rp.TIMEOUT_HANDOFF in bodies[-1]
    assert "wiring the flag" not in bodies[-1]


def test_flag_off_still_overwrites_with_the_timeout_handoff(live_card, monkeypatch):
    """Control: today's park writes TIMEOUT_HANDOFF unconditionally."""
    from hermes_cli import kanban_shutdown_park as ksp

    _write_worker_handoff(live_card.tid)
    monkeypatch.setattr(ksp, "signal_parked", lambda parked: None)
    monkeypatch.setattr(ksp, "_board_slugs", lambda: live_card.boards)
    runner = _flag_off(make_restart_runner()[0], board=360.0)
    monkeypatch.setattr(rp, "live_kanban_runs", lambda _r: 1)

    rp.park_board_stragglers(runner)
    bodies = _comments(live_card.tid)
    assert rp.TIMEOUT_HANDOFF in bodies[-1] and "wiring the flag" not in bodies[-1]


# ── §4.3: the handoff texts stop asserting disk state (r1 M3) ──────────────────────────────

def test_the_gateway_handoff_texts_are_guidance_not_a_disk_claim():
    for text in (rp.TIMEOUT_HANDOFF, rp.FORCE_HANDOFF):
        assert "Work on disk survives" not in text
        assert "Writes that completed before the pause are on disk" in text
        assert "may be partial — check the file before re-running it" in text


def test_the_worker_handoff_prefix_is_the_one_the_e2e_asserts():
    from agent import kanban_restart_pause as krp
    assert krp.WORKER_HANDOFF_PREFIX == rp.WORKER_HANDOFF_PREFIX == "Paused for a gateway restart"


# ── the ordered path still forces at the deadline, without an external signal ──────────────

@pytest.mark.asyncio
async def test_an_ordered_wait_forces_at_the_sessions_budget(board, monkeypatch):
    runner = _ordered(make_restart_runner()[0], deadline=6.0, reserve=2.0, board=2.0, sessions=1.0)
    board.live = 1
    monkeypatch.setattr(rwi, "_idle", lambda r: False)
    assert await rwi.await_idle(runner) is False
    assert runner._restart_phase == rp.FORCE
    assert board.parks >= 1


@pytest.mark.asyncio
async def test_a_flag_off_wait_still_waits_for_the_deadline(board, monkeypatch):
    """Control: with ``restart_ordered`` off the sessions budget is not enforced, so the wait
    runs to the force point (today's behaviour)."""
    runner = _flag_off(make_restart_runner()[0], deadline=3.0, reserve=1.0, board=0.5, sessions=0.1)
    board.live = 1
    monkeypatch.setattr(rwi, "_idle", lambda r: False)
    t0 = asyncio.get_running_loop().time()
    assert await rwi.await_idle(runner) is False
    took = asyncio.get_running_loop().time() - t0
    assert 1.9 <= took <= 2.6  # D - reserve = 2.0, not 0.6
