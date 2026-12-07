"""Phased restart (C2): one deadline, board before sessions, flag-off identical, no log-only error."""
from __future__ import annotations

import asyncio
import time
from types import SimpleNamespace

import pytest

from gateway import restart_phases as rp
from gateway import restart_when_idle as rwi
from tests.gateway.restart_test_helpers import make_restart_runner


def _phased(runner, *, deadline=6.0, reserve=2.0, board=2.0, sessions=1.0, live=lambda: 0):
    runner._restart_phased = True
    runner._restart_phase_settings = rp.PhaseSettings(deadline, reserve, board, sessions)
    runner._restart_deadline_at = None
    runner._scale_to_zero_status = lambda *a, **k: None
    return runner


@pytest.fixture
def board(monkeypatch):
    state = SimpleNamespace(live=0, parks=0)
    monkeypatch.setattr(rp, "live_kanban_runs", lambda _r: state.live)
    monkeypatch.setattr(rp, "park_board_stragglers", lambda _r: setattr(state, "parks", state.parks + 1) or [])
    return state


def test_clamp_keeps_subbudgets_inside_the_deadline():
    s = rp.clamp_settings(600, 45, 500, 500)
    assert s.board_s + s.sessions_s <= s.deadline_s - s.reserve_s - 10
    assert s.force_at_s == 555


def test_flag_default_is_off(monkeypatch):
    monkeypatch.delenv("HERMES_RESTART_PHASED", raising=False)
    monkeypatch.setattr("gateway.run._load_gateway_config", dict)
    assert rp.load_phase_settings() is None
    monkeypatch.setenv("HERMES_RESTART_PHASED", "true")
    assert rp.load_phase_settings().deadline_s == 600


def test_board_before_sessions_then_force(board):
    runner = _phased(make_restart_runner()[0])
    runner._restart_anchor_at = 100.0
    runner._restart_deadline_at = 106.0
    board.live = 2
    assert rp.decide_phase(runner, 100.5) == rp.BOARD
    runner._restart_phase = rp.BOARD
    board.live = 0
    assert rp.decide_phase(runner, 101.0) == rp.SESSIONS       # board quiet: sessions start
    runner._restart_phase = rp.SESSIONS
    board.live = 3
    assert rp.decide_phase(runner, 101.5) == rp.SESSIONS       # never goes back to board
    assert rp.decide_phase(runner, 104.0) == rp.FORCE          # D - reserve


def test_board_budget_ends_board_phase_even_with_live_workers(board):
    runner = _phased(make_restart_runner()[0])
    runner._restart_anchor_at = 0.0
    runner._restart_deadline_at = 6.0
    board.live = 5
    assert rp.decide_phase(runner, 2.1) == rp.SESSIONS


def test_second_request_cannot_reset_the_deadline():
    runner = _phased(make_restart_runner()[0], deadline=600)
    first = rp.anchor_deadline(runner, 1000.0)
    assert rp.anchor_deadline(runner, 1300.0) == first == 1600.0
    assert runner._restart_anchor_at == 1000.0


@pytest.mark.asyncio
async def test_wait_forces_at_deadline_minus_reserve_with_cron_delegation_and_deaf_worker(board, monkeypatch):
    """A live cron, a live delegation and a worker that never stops: the wait still ends at D - E."""
    runner = _phased(make_restart_runner()[0], deadline=3.0, reserve=1.0, board=0.5, sessions=0.5)
    board.live = 1                                             # worker ignores the latch
    monkeypatch.setattr(rwi, "_idle", lambda r: False)         # cron + delegation + worker hold idle forever
    t0 = asyncio.get_running_loop().time()
    idle = await rwi.await_idle(runner)
    took = asyncio.get_running_loop().time() - t0
    assert idle is False
    assert 1.9 <= took <= 2.6                                  # D - E = 2.0, well before D = 3.0
    assert runner._restart_phase == rp.FORCE
    assert board.parks >= 1                                    # board stragglers parked at the board budget


@pytest.mark.asyncio
async def test_wait_returns_true_when_idle_inside_deadline(board, monkeypatch):
    runner = _phased(make_restart_runner()[0])
    calls = {"n": 0}

    def idle(_r):
        calls["n"] += 1
        return calls["n"] > 3

    monkeypatch.setattr(rwi, "_idle", idle)
    assert await rwi.await_idle(runner) is True


@pytest.mark.asyncio
async def test_cancelled_wait_clears_phase_and_deadline(board, monkeypatch):
    runner = _phased(make_restart_runner()[0], deadline=60, reserve=5, board=20, sessions=20)
    board.live = 1
    monkeypatch.setattr(rwi, "_idle", lambda r: False)
    task = asyncio.create_task(rwi.await_idle(runner))
    await asyncio.sleep(0.4)
    assert runner._restart_phase == rp.BOARD and runner._restart_deadline_at is not None
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert runner._restart_deadline_at is None and runner._restart_phase is None


def test_status_publishes_and_clears_phase(tmp_path, monkeypatch):
    from gateway import status
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    _path, payload, _ = status._prepare_runtime_status_update(load_existing=False, restart_requested=True,
                                                             restart_phase="board", restart_deadline_at=123.0,
                                                             restart_ordered=True)
    assert payload["restart_phase"] == "board" and payload["restart_deadline_at"] == 123.0
    assert payload["restart_ordered"] is True  # the mode travels with the phase
    status._runtime_status_state = payload
    _, cleared, _ = status._prepare_runtime_status_update(restart_requested=False, restart_phase=None,
                                                          restart_deadline_at=None)
    assert "restart_phase" not in cleared and "restart_deadline_at" not in cleared and cleared["restart_requested"] is False
    # "phase without mode" is never observable: clearing the phase clears the mode too.
    assert "restart_ordered" not in cleared


def test_soft_stop_waits_for_sessions_phase(monkeypatch):
    from agent import restart_soft_stop as rss
    agent = SimpleNamespace(_restart_soft_stop_eligible=True)
    monkeypatch.setattr(rss, "restart_pending", lambda: True)
    monkeypatch.setattr(rss, "enabled", lambda: True)
    for phase, expected in ((None, True), ("board", False), ("sessions", True), ("force", True)):
        monkeypatch.setattr(rss, "restart_phase", lambda p=phase: p)
        assert rss.soft_stop_requested(agent) is expected


def test_park_log_line_does_not_raise_before_started_at():
    """Finding D: ctx.elapsed() before _stop_begin_teardown set started_at was 'float - NoneType'."""
    from gateway.run_shutdown import GatewayShutdownMixin
    ctx = GatewayShutdownMixin._StopContext(deferred_count=lambda: 0)
    assert ctx.started_at is None
    assert ctx.elapsed() == 0.0
    ctx.started_at = time.monotonic() - 2
    assert ctx.elapsed() >= 2


def test_stop_drain_is_clamped_to_the_remaining_deadline():
    from gateway.restart import effective_stop_drain_timeout
    runner = _phased(make_restart_runner()[0])
    runner._restart_drain_timeout = 900.0
    runner._restart_deadline_at = time.monotonic() + 30
    assert effective_stop_drain_timeout(runner) <= 30
    runner._restart_phased = False
    assert effective_stop_drain_timeout(runner) == 900.0


@pytest.mark.asyncio
async def test_flag_off_wait_is_the_old_path(monkeypatch):
    """Flag off: await_idle never touches the phase code and behaves exactly as before."""
    runner = make_restart_runner()[0]
    assert runner._restart_phased is False
    monkeypatch.setattr(rp, "tick", lambda *a: pytest.fail("phase code ran with the flag off"))
    n = {"i": 0}

    def idle(_r):
        n["i"] += 1
        return n["i"] > 3

    monkeypatch.setattr(rwi, "_idle", idle)
    runner._scale_to_zero_status = lambda *a, **k: None
    assert await rwi.await_idle(runner) is True
    assert getattr(runner, "_restart_phase", None) is None
    assert runner._restart_deadline_at is None


def _load_main_rick(path, name):
    """The module as it was BEFORE this slice, for old-vs-new runs.

    The baseline is the merge-base with ``main-rick``, not ``main-rick``'s tip: the ordered-restart
    work is itself on ``main-rick`` now, so the tip would compare the new code with the new code and
    the flag-off control would assert nothing. The merge-base is the last commit that predates the
    phased restart, which is exactly what these controls mean.

    Registered in ``sys.modules`` before ``exec``: a module executed with no import machinery
    resolves ``from __future__ import annotations`` dataclass fields through
    ``sys.modules[cls.__module__]``, so an unregistered one raises AttributeError on any dataclass.
    """
    import importlib.util
    import subprocess
    import sys

    def _git(*args):
        return subprocess.run(["git", *args], capture_output=True, text=True, check=True).stdout.strip()

    root = _git("rev-parse", "--show-toplevel")
    base = _git("-C", root, "merge-base", "HEAD", "main-rick")
    src = subprocess.run(["git", "-C", root, "show", f"{base}:{path}"],
                         capture_output=True, text=True, check=True).stdout
    spec = importlib.util.spec_from_loader(name, loader=None)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    try:
        exec(compile(src, f"{base}:{path}", "exec"), mod.__dict__)
    except BaseException:
        sys.modules.pop(name, None)
        raise
    return mod


@pytest.mark.asyncio
@pytest.mark.parametrize("scenario", ["idle_after_3", "forced", "idle_at_once"])
async def test_flag_off_await_idle_matches_main_rick(scenario, monkeypatch):
    old = _load_main_rick("gateway/restart_when_idle.py", "old_restart_when_idle")

    async def run(mod):
        runner = make_restart_runner()[0]
        runner._scale_to_zero_status = lambda *a, **k: None
        n = {"i": 0}

        def idle(_r):
            n["i"] += 1
            return {"idle_after_3": n["i"] > 3, "idle_at_once": True, "forced": False}[scenario]

        monkeypatch.setattr(mod, "_idle", idle)
        monkeypatch.setattr(mod, "_describe_unused", None, raising=False)
        if scenario == "forced":
            runner._restart_force_event = asyncio.Event()
            asyncio.get_running_loop().call_later(0.25, runner._restart_force_event.set)
        result = await mod.await_idle(runner)
        return result, n["i"] > 0, runner._restart_requested, getattr(runner, "_restart_phase", None)

    new_res = await run(rwi)
    old_res = await run(old)
    assert new_res[0] == old_res[0] and new_res[2:] == old_res[2:]


def test_flag_off_soft_stop_matches_main_rick(monkeypatch):
    from agent import restart_soft_stop as rss
    old = _load_main_rick("agent/restart_soft_stop.py", "old_restart_soft_stop")
    agent = SimpleNamespace(_restart_soft_stop_eligible=True)
    for pending in (True, False):
        for enabled in (True, False):
            for mod in (rss, old):
                monkeypatch.setattr(mod, "restart_pending", lambda p=pending: p)
                monkeypatch.setattr(mod, "enabled", lambda e=enabled: e)
            monkeypatch.setattr(rss, "restart_phase", lambda: None)  # a flag-off gateway never publishes it
            assert rss.soft_stop_requested(agent) is old.soft_stop_requested(agent)


def test_flag_off_status_write_has_no_phase_fields():
    from gateway.run import GatewayRunner
    runner = make_restart_runner()[0]
    runner._update_runtime_status = GatewayRunner._update_runtime_status.__get__(runner, GatewayRunner)
    runner._startup_cleanup_only = False
    runner._active_work_count = lambda: 0
    seen = {}
    import gateway.run as gr
    orig = gr._write_runtime_status_quiet
    gr._write_runtime_status_quiet = lambda **kw: seen.update(kw)
    try:
        runner._update_runtime_status("running")
    finally:
        gr._write_runtime_status_quiet = orig
    assert "restart_phase" not in seen and "restart_deadline_at" not in seen
