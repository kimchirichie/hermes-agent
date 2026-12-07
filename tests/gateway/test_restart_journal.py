"""The drain journal (§10): append-only JSONL, restart_id, rotation, foreign-worker hold.

The journal is the evidence the rollout is measured from, and §7.2 settles an ``unknown`` admission
only against a line carrying a ``restart_id``. Written only under ``agent.restart_ordered``, so a
flag-off gateway writes nothing at all.
"""
from __future__ import annotations

import json
import time
from types import SimpleNamespace

import pytest

from gateway import restart_journal as journal
from gateway import restart_phases as rp
from tests.gateway.restart_test_helpers import make_restart_runner


@pytest.fixture
def home(tmp_path, monkeypatch):
    h = tmp_path / "home"
    h.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(h))
    monkeypatch.setattr("hermes_constants.get_default_hermes_root", lambda *a, **k: h)
    from pathlib import Path as _Path
    monkeypatch.setattr(_Path, "home", lambda: tmp_path)
    return h


def _lines(home):
    path = home / "state" / journal.JOURNAL_NAME
    if not path.is_file():
        return []
    return [json.loads(line) for line in path.read_text().splitlines() if line.strip()]


def _ordered(runner, *, deadline=600.0, reserve=45.0, board=360.0, sessions=90.0):
    runner._restart_phased = True
    runner._restart_phase_settings = rp.PhaseSettings(deadline, reserve, board, sessions, True, 120.0)
    runner._restart_deadline_at = None
    runner._restart_sessions_at = None
    runner._scale_to_zero_status = lambda *a, **k: None
    return runner


def test_the_request_mints_a_restart_id_and_writes_one_line(home):
    runner = _ordered(make_restart_runner()[0])
    rp.anchor_deadline(runner, 100.0)
    lines = _lines(home)
    assert len(lines) == 1
    record = lines[0]
    assert record["kind"] == "request"
    assert record["restart_id"] == runner._restart_restart_id
    assert record["deadline_s"] == 600.0 and record["board_s"] == 360.0
    assert journal.latest_restart_id() == record["restart_id"]
    assert journal.has_line(record["restart_id"], ("request",))
    # A second request never moves the deadline and never mints a second id.
    rp.anchor_deadline(runner, 200.0)
    assert len(_lines(home)) == 1 and journal.latest_restart_id() == record["restart_id"]


def test_a_flag_off_request_writes_nothing(home):
    runner = make_restart_runner()[0]
    runner._restart_phased = True
    runner._restart_phase_settings = rp.PhaseSettings(600, 45, 360, 90, False, 120.0)
    runner._restart_deadline_at = None
    runner._scale_to_zero_status = lambda *a, **k: None
    rp.tick(runner, 100.0)
    assert _lines(home) == []
    assert journal.latest_restart_id() is None


def test_rotation_keeps_two_files(home, monkeypatch):
    monkeypatch.setattr(journal, "ROTATE_BYTES", 400)
    path = home / "state" / journal.JOURNAL_NAME
    path.parent.mkdir(parents=True, exist_ok=True)
    for i in range(40):
        journal.write("phase", "rid", phase="board", elapsed_s=i)
    assert path.is_file() and (home / "state" / journal.ROTATED_NAME).is_file()
    # The older file keeps the earlier lines; the newest line is in the current file.
    old = [json.loads(line) for line in (home / "state" / journal.ROTATED_NAME).read_text().splitlines()]
    new = [json.loads(line) for line in path.read_text().splitlines()]
    assert old and new and new[-1]["elapsed_s"] == 39
    assert len(list(journal.records())) == len(old) + len(new)


def test_phase_ticks_and_force_carry_the_restart_id(home, monkeypatch):
    runner = _ordered(make_restart_runner()[0])
    monkeypatch.setattr(rp, "live_kanban_runs", lambda _r: 1)
    monkeypatch.setattr(rp, "park_board_stragglers", lambda _r: [])
    rp.tick(runner, 100.0)                       # board, first tick
    rp.tick(runner, 101.5)                       # board, republished (>1 s)
    rp.tick(runner, 470.0)                       # board budget spent -> sessions
    rp.tick(runner, 560.0)                       # force
    lines = _lines(home)
    kinds = [r["kind"] for r in lines]
    assert kinds[0] == "request"
    assert kinds.count("phase") >= 3
    assert kinds[-1] == "force"
    assert all(r["restart_id"] == runner._restart_restart_id for r in lines)


def test_the_foreign_worker_hold_is_recorded_once(home, monkeypatch):
    """A foreign worker in a long tool run is WHY phase 1 runs to its budget: one ``hold`` line."""
    runner = _ordered(make_restart_runner()[0])
    monkeypatch.setattr(rp, "live_kanban_runs", lambda _r: 2)
    monkeypatch.setattr(rp, "park_board_stragglers", lambda _r: [])
    monkeypatch.setattr("hermes_cli.kanban_shutdown_park.count_live_runs",
                        lambda *a, **k: {"owned": 1, "live": 2, "union": 2})
    rp.tick(runner, 100.0)
    rp.tick(runner, 102.0)
    holds = [r for r in _lines(home) if r["kind"] == "hold"]
    assert len(holds) == 1
    assert holds[0]["foreign_live"] == 1 and holds[0]["reason"] == "foreign worker long tool run"
    assert holds[0]["restart_id"] == runner._restart_restart_id
    assert holds[0]["held_elapsed_s"] == 0.0  # the first tick of the hold


def test_the_hold_is_one_line_per_restart_not_per_count(home, monkeypatch):
    """The dedup key is the restart, not the live count: a changing census still writes one line."""
    runner = _ordered(make_restart_runner()[0])
    census = {"owned": 1, "live": 2, "union": 2}
    monkeypatch.setattr(rp, "live_kanban_runs", lambda _r: 2)
    monkeypatch.setattr(rp, "park_board_stragglers", lambda _r: [])
    monkeypatch.setattr("hermes_cli.kanban_shutdown_park.count_live_runs", lambda *a, **k: dict(census))
    rp.tick(runner, 100.0)
    census["live"] = 3                      # another foreign worker appears mid-phase
    monkeypatch.setattr(rp, "live_kanban_runs", lambda _r: 3)
    rp.tick(runner, 102.0)
    holds = [r for r in _lines(home) if r["kind"] == "hold"]
    assert len(holds) == 1, f"hold dedup keyed on the count, not the restart: {len(holds)} lines"
    assert holds[0]["restart_id"] == runner._restart_restart_id


def test_a_journal_write_failure_never_breaks_the_tick(home, monkeypatch):
    runner = _ordered(make_restart_runner()[0])

    def _boom(*a, **k):
        raise OSError("disk full")

    monkeypatch.setattr(journal, "append", _boom)
    monkeypatch.setattr(rp, "live_kanban_runs", lambda _r: 1)
    monkeypatch.setattr(rp, "park_board_stragglers", lambda _r: [])
    assert rp.tick(runner, 100.0) == rp.BOARD  # no raise, phase still advances
