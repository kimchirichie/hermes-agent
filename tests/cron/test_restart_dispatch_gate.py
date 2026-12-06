"""The cron door is closed during an ordered restart (§4.1), and the scope limit is pinned.

Plan §9: ``can_dispatch`` is False while ``restart_ordered`` and a request is pending; a due
one-shot keeps its grace and fires once after boot (``cron/dispatch_hold.py``); and the gate is
installed on the **in-process** scheduler only — asserted here, so the stated scope limit cannot
silently become an assumption.
"""
from __future__ import annotations

import inspect
import threading
import time
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest

from agent.restart_admission import restart_admission_closed
from cron.dispatch_hold import read as read_hold
from cron.jobs import get_due_jobs, load_jobs, save_jobs
from cron.scheduler_provider import InProcessCronScheduler
from gateway import restart_phases as rp


def _runner(*, ordered: bool, requested: bool = True, draining: bool = False) -> SimpleNamespace:
    return SimpleNamespace(
        _restart_phase_settings=rp.PhaseSettings(600, 45, 360, 90, ordered, 120.0),
        _restart_requested=requested,
        _draining=draining,
        _external_drain_active=False,
    )


def test_the_predicate_is_false_with_the_flag_off():
    """Flag off — including ``restart_phased`` alone — keeps today's gate: no admission closure."""
    assert restart_admission_closed(_runner(ordered=False, requested=True)) is False
    assert restart_admission_closed(_runner(ordered=False, requested=True, draining=True)) is False
    assert restart_admission_closed(SimpleNamespace()) is False  # a runner without settings


def test_the_predicate_is_true_from_the_request_until_the_stop():
    assert restart_admission_closed(_runner(ordered=True, requested=True)) is True
    assert restart_admission_closed(_runner(ordered=True, requested=False, draining=True)) is True
    assert restart_admission_closed(_runner(ordered=True, requested=False)) is False


@pytest.fixture()
def cron_store(tmp_path, monkeypatch):
    monkeypatch.setattr("cron.jobs.CRON_DIR", tmp_path / "cron")
    monkeypatch.setattr("cron.jobs.JOBS_FILE", tmp_path / "cron" / "jobs.json")
    monkeypatch.setattr("cron.jobs.OUTPUT_DIR", tmp_path / "cron" / "output")
    (tmp_path / "cron").mkdir()
    return tmp_path


def _oneshot(jid, run_at):
    return {
        "id": jid, "name": jid, "prompt": "x",
        "schedule": {"kind": "once", "run_at": run_at.isoformat()},
        "next_run_at": run_at.isoformat(), "last_run_at": None,
        "enabled": True, "state": "scheduled", "repeat": {"times": 1, "completed": 0},
        "deliver": "local", "run_claim": None, "fire_claim": None,
    }


def test_a_due_oneshot_keeps_its_grace_through_the_ordered_hold(cron_store, monkeypatch):
    """One held tick under the real in-process ticker, then the next boot's tick admits it."""
    runner = _runner(ordered=True)
    stop = threading.Event()

    def gate():
        stop.set()
        return not restart_admission_closed(runner)

    InProcessCronScheduler().start(stop, interval=1, can_dispatch=gate)
    # The held tick stamped the hold: dispatch_hold carries it across the restart.
    held = read_hold(cron_store / "cron")
    assert held is not None and held["last"] >= held["since"]

    t0 = time.time()
    start = datetime.fromtimestamp(t0, UTC)
    save_jobs([_oneshot("reminder", start - timedelta(seconds=90))])
    # 190 s after its due time, past the 120 s grace: the hold still extends it exactly once.
    monkeypatch.setattr("cron.jobs._hermes_now", lambda: start + timedelta(seconds=100))
    assert [d["id"] for d in get_due_jobs()] == ["reminder"]
    assert [j["id"] for j in load_jobs()] == ["reminder"]  # not retired as missed


def test_the_gate_is_installed_only_for_the_in_process_scheduler():
    """§4.1's scope limit, asserted rather than assumed: only ``InProcessCronScheduler`` is gated.

    A profile whose cron runs under a separate provider (a standalone ``hermes cron``, a systemd
    timer) never receives ``can_dispatch`` from this gateway, so it is not gated by this plan.
    """
    from gateway import run_bootstrap

    src = inspect.getsource(run_bootstrap._start_gateway_start_cron_and_housekeeping)
    guard = src.index("if isinstance(cron_provider, InProcessCronScheduler):\n        from agent.restart_admission import restart_admission_closed")
    assign = src.index('cron_start_kwargs["can_dispatch"] = lambda: not (')
    # The assignment sits INSIDE the isinstance guard, and the predicate it calls is ours.
    assert guard < assign
    assert "restart_admission_closed(runner)" in src[assign:assign + 400]
    # Every other can_dispatch assignment in the function is the same guarded one.
    assert src.count('cron_start_kwargs["can_dispatch"]') == 1
