"""A detached/foreign worker is counted, never parked (I7, §4.4 Change 4).

Plan §9: a ``running`` card whose ``worker_pid`` is alive but not owned by this process keeps the
phase-1 census non-zero, so ``sessions`` is not published early; at the budget the card is **still
``running`` with its ``worker_pid`` intact**, no ``interrupted`` event was written for it, and the
``restart: foreign worker <pid> … left running`` log line was emitted. A simulated boot
(``plan_board``) then reports it ``left_alone``. Owned pids are parked and signalled in the same
test. Flag off: today's park, unchanged.
"""
from __future__ import annotations

import json
import logging
import os
import signal
import sqlite3
import subprocess
import sys
import time
from types import SimpleNamespace

import pytest

from gateway import restart_phases as rp
from tests.gateway.restart_test_helpers import make_restart_runner


def _ordered(runner, *, deadline=600.0, reserve=45.0, board=360.0, sessions=90.0):
    runner._restart_phased = True
    runner._restart_phase_settings = rp.PhaseSettings(deadline, reserve, board, sessions, True, 120.0)
    runner._restart_deadline_at = None
    runner._restart_sessions_at = None
    runner._restart_restart_id = None
    runner._restart_journal_foreign = set()
    runner._restart_journal_hold_keys = set()
    runner._scale_to_zero_status = lambda *a, **k: None
    return runner


@pytest.fixture
def home(tmp_path, monkeypatch):
    h = tmp_path / "home"
    h.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(h))
    monkeypatch.setenv("HERMES_PROFILE", "foreign-census")
    monkeypatch.delenv("HERMES_SESSION_ID", raising=False)
    monkeypatch.delenv("HERMES_KANBAN_DB", raising=False)
    monkeypatch.delenv("HERMES_KANBAN_BOARD", raising=False)
    monkeypatch.setenv("HERMES_KANBAN_HOME", str(h))
    from pathlib import Path as _Path
    monkeypatch.setattr(_Path, "home", lambda: tmp_path)
    from hermes_cli import kanban_db as kb
    kb._INITIALIZED_PATHS.clear()
    kb.init_db()
    return h


@pytest.fixture
def workers():
    """Live worker processes: one this test owns (a direct child) and one that is provably foreign."""
    from tests.waiting import wait_until

    procs = [subprocess.Popen([sys.executable, "-c", "import time; time.sleep(120)"]) for _ in range(2)]
    wait_until(lambda: all(p.poll() is None for p in procs), what="both worker processes alive")
    yield procs
    for proc in procs:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=10)


def _make_card(title: str, *, pid: int, owner_pid: int | None) -> str:
    """One claimed ``running`` card with a live ``worker_pid`` and an ``owner_admitted`` receipt.

    Returns the task id (``create_task``'s id, never the title).
    """
    from hermes_cli import kanban_db as kb
    from hermes_cli import kanban_db_connect as kbc

    conn = kbc.connect()
    try:
        tid = kb.create_task(conn, title=title, assignee="foreign-census")
        kb.claim_task(conn, tid)
        run_id = kb._current_run_id(conn, tid)
        assert run_id is not None, "claim did not open a run"
        conn.execute("UPDATE tasks SET worker_pid=?, worker_started_at=? WHERE id=?",
                     (pid, "unverified", tid))
        if owner_pid is not None:
            kb._append_event(conn, tid, "owner_admitted", {"pid": owner_pid}, run_id=run_id)
        conn.commit()
    finally:
        conn.close()
    return tid


def _row(tid):
    from hermes_cli import kanban_db_connect as kbc

    conn = kbc.connect()
    try:
        return conn.execute("SELECT status, worker_pid, current_run_id FROM tasks WHERE id=?", (tid,)).fetchone()
    finally:
        conn.close()


def _events(tid, kind):
    from hermes_cli import kanban_db_connect as kbc

    conn = kbc.connect()
    try:
        return conn.execute("SELECT payload FROM task_events WHERE task_id=? AND kind=?", (tid, kind)).fetchall()
    finally:
        conn.close()


def test_a_foreign_worker_is_counted_not_parked_and_owned_ones_are_parked(home, workers, monkeypatch, caplog):
    """The whole I7 contract in one test: census, log line, untouched row, boot ``left_alone``."""
    from hermes_cli import kanban_shutdown_park as ksp

    owned_proc, foreign_proc = workers
    foreign_owner = 3_610_000  # provably absent: nobody owns the foreign card
    while True:
        try:
            os.kill(foreign_owner, 0)
        except OSError:
            break
        foreign_owner += 1

    owned_tid = _make_card("t_owned", pid=owned_proc.pid, owner_pid=os.getpid())
    foreign_tid = _make_card("t_foreign", pid=foreign_proc.pid, owner_pid=foreign_owner)

    census = ksp.count_live_runs()
    assert census["live"] >= 2 and census["owned"] >= 1 and census["union"] >= 2

    # The phase-1 census must see the foreign worker: sessions is NOT published early.
    runner = _ordered(make_restart_runner()[0])
    runner._restart_anchor_at = 0.0
    runner._restart_deadline_at = 600.0
    assert rp.live_kanban_runs(runner) >= 2

    signalled: list[int] = []
    monkeypatch.setattr(ksp, "signal_parked", lambda parked: signalled.extend(p["pid"] for p in parked))
    monkeypatch.setattr(ksp, "_board_slugs", lambda: ["default"])

    with caplog.at_level(logging.WARNING, logger="gateway.kanban_shutdown_park"):
        parked = rp.park_board_stragglers(runner)

    assert [p["task_id"] for p in parked] == [owned_tid]
    assert signalled == [owned_proc.pid]
    # The foreign card: still running, pid intact, no interrupted event.
    foreign_row = _row(foreign_tid)
    assert foreign_row["status"] == "running" and int(foreign_row["worker_pid"]) == foreign_proc.pid
    assert _events(foreign_tid, "interrupted") == []
    assert any(f"restart: foreign worker {foreign_proc.pid} on default/{foreign_tid} cannot be signalled; "
               "left running" in r.message for r in caplog.records)
    # The owned card was parked the usual way.
    owned_row = _row(owned_tid)
    assert owned_row["status"] in ("ready", "review") and owned_row["worker_pid"] is None
    assert _events(owned_tid, "interrupted")

    # The journal recorded the foreign hold, with the restart id.
    journal = (home / "state" / "restart_journal.jsonl").read_text().splitlines()
    records = [json.loads(line) for line in journal]
    assert any(r["kind"] == "park" and r.get("foreign") for r in records)
    assert any(r["kind"] == "signal" for r in records)

    # A simulated boot leaves it alone and spawns nothing beside it.
    from hermes_cli import boot_recovery as br
    from hermes_cli import kanban_db as kb

    db_path = kb.kanban_db_path()
    assert db_path.is_file(), f"board db missing at {db_path}"
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    try:
        plan = br.plan_board(conn, int(time.time()) - 3600, set())
    finally:
        conn.close()
    assert foreign_tid in plan["left_alone"]
    assert not any(a["task_id"] == foreign_tid for a in plan["actions"])


def test_an_owned_card_on_a_dead_pid_is_parked_without_a_signal(home, workers, monkeypatch, caplog):
    """An OWNED row is parked even when its worker is gone, and nothing is SIGTERMed.

    Today's ``_park_board`` parks owned rows regardless of liveness; ordered must not leave one
    ``running`` on a dead pid, because that only reaches a reclaim at boot with no handoff. The
    ``signal`` flag is what keeps ``signal_parked`` off a recycled pid.
    """
    from hermes_cli import kanban_shutdown_park as ksp

    dead_pid = workers[0].pid
    workers[0].kill()
    workers[0].wait(timeout=10)
    tid = _make_card("t_owned_dead", pid=dead_pid, owner_pid=os.getpid())

    monkeypatch.setattr(ksp, "_board_slugs", lambda: ["default"])
    result = ksp.park_all_running("gateway restart")
    parked = [p for p in result["parked"] if p["task_id"] == tid]
    assert len(parked) == 1, f"owned card on a dead pid was not parked: {result}"
    assert parked[0]["signal"] is False
    assert _row(tid)["status"] in ("ready", "review") and _row(tid)["worker_pid"] is None
    assert _events(tid, "interrupted")

    # signal_parked must skip a parked item whose worker was already gone. A live process is the
    # witness: if the skip were broken it would be SIGTERMed here.
    live_proc = workers[1]
    ksp.signal_parked([{**parked[0], "pid": live_proc.pid, "signal": False}])
    assert live_proc.poll() is None, "signal_parked SIGTERMed a worker whose park was flagged no-signal"
    # And the dead pid itself is skipped for the same reason.
    ksp.signal_parked(parked)


def test_the_flag_off_park_still_skips_foreign_cards_silently(home, workers, monkeypatch, caplog):
    """Control: today's ``park_owned_runs`` path parks only owned runs and logs no foreign line."""
    from hermes_cli import kanban_shutdown_park as ksp

    owned_proc, foreign_proc = workers
    foreign_owner = 3_620_000
    while True:
        try:
            os.kill(foreign_owner, 0)
        except OSError:
            break
        foreign_owner += 1
    owned_tid = _make_card("t_owned2", pid=owned_proc.pid, owner_pid=os.getpid())
    foreign_tid = _make_card("t_foreign2", pid=foreign_proc.pid, owner_pid=foreign_owner)

    runner = make_restart_runner()[0]
    runner._restart_phased = True
    runner._restart_phase_settings = rp.PhaseSettings(600, 45, 360, 90, False, 120.0)
    runner._restart_deadline_at = None
    runner._scale_to_zero_status = lambda *a, **k: None
    monkeypatch.setattr(ksp, "signal_parked", lambda parked: None)
    monkeypatch.setattr(ksp, "_board_slugs", lambda: ["default"])

    with caplog.at_level(logging.WARNING, logger="gateway.kanban_shutdown_park"):
        parked = rp.park_board_stragglers(runner)

    assert [p["task_id"] for p in parked] == [owned_tid]
    assert _row(foreign_tid)["status"] == "running"
    assert not any("foreign worker" in r.message for r in caplog.records)
