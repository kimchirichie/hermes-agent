"""A pending gateway restart reaches a kanban worker, which parks its card without a retry.

Uses a non-default board slug under its own HERMES_HOME so nothing is tied to the default board.
"""
from __future__ import annotations

import json

import pytest


class _Agent:
    def __init__(self):
        self.steers = []

    def steer(self, text):
        self.steers.append(text)
        return True


@pytest.fixture
def other_board(monkeypatch, tmp_path):
    home = tmp_path / "other-instance-home"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setenv("HERMES_PROFILE", "other-worker")
    monkeypatch.delenv("HERMES_SESSION_ID", raising=False)
    from pathlib import Path as _Path
    monkeypatch.setattr(_Path, "home", lambda: tmp_path)

    from hermes_cli import kanban_db as kb
    from hermes_cli import kanban_db_connect as kbc
    kb._INITIALIZED_PATHS.clear()
    kb.init_db()
    conn = kbc.connect()
    try:
        tid = kb.create_task(conn, title="other-board card", assignee="other-worker")
        kb.claim_task(conn, tid)
        run_id = kb._current_run_id(conn, tid)
        failures = conn.execute("SELECT consecutive_failures FROM tasks WHERE id=?", (tid,)).fetchone()[0]
    finally:
        conn.close()
    monkeypatch.setenv("HERMES_KANBAN_TASK", tid)
    monkeypatch.setenv("HERMES_KANBAN_RUN_ID", str(run_id))
    return tid, home, failures


def _publish(home, restart_requested):
    (home / "gateway_state.json").write_text(json.dumps({"restart_requested": restart_requested}))


def test_cue_only_when_restart_pending_and_only_once(other_board, monkeypatch):
    from tools import kanban_tools as kt
    _tid, home, _ = other_board
    monkeypatch.setattr(kt, "_cue_sent", False)
    agent = _Agent()

    _publish(home, False)
    assert kt.inject_restart_cue_from_env(agent) is False and agent.steers == []

    _publish(home, True)
    assert kt.inject_restart_cue_from_env(agent) is True
    assert kt.inject_restart_cue_from_env(agent) is False  # already sent: no second steer
    assert len(agent.steers) == 1 and "kanban_park" in agent.steers[0]


def test_a_profile_home_worker_reads_the_flag_the_gateway_publishes_at_the_root(tmp_path, monkeypatch):
    """One gateway serves every profile and publishes ``restart_requested`` at the launch root; a
    managed worker runs with ``HERMES_HOME=<root>/profiles/<name>``, where no gateway_state.json is."""
    from tools import kanban_tools as kt
    root = tmp_path / "root"
    profile_home = root / "profiles" / "cs-worker"
    profile_home.mkdir(parents=True)
    monkeypatch.setenv("HERMES_HOME", str(profile_home))
    monkeypatch.setenv("HERMES_PROFILE", "cs-worker")
    monkeypatch.setenv("HERMES_KANBAN_TASK", "t_profile")
    monkeypatch.setattr(kt, "_cue_sent", False)
    monkeypatch.setattr(kt, "_is_dispatcher_owned_worker", lambda: True)
    agent = _Agent()

    _publish(root, True)
    assert not (profile_home / "gateway_state.json").exists()
    assert kt.inject_restart_cue_from_env(agent) is True
    assert len(agent.steers) == 1 and "kanban_park" in agent.steers[0]


def test_cue_skipped_for_non_worker(other_board, monkeypatch):
    from tools import kanban_tools as kt
    _tid, home, _ = other_board
    monkeypatch.setattr(kt, "_cue_sent", False)
    monkeypatch.delenv("HERMES_KANBAN_TASK")
    _publish(home, True)
    agent = _Agent()
    assert kt.inject_restart_cue_from_env(agent) is False and agent.steers == []


def test_park_returns_card_to_ready_with_handoff_and_no_retry_spent(other_board):
    from hermes_cli import kanban_db as kb
    from hermes_cli import kanban_db_connect as kbc
    from tools import kanban_tools as kt
    tid, _home, failures_before = other_board

    out = json.loads(kt._handle_park({"handoff": "done: parser; next: wire CLI flag"}))
    assert "error" not in out, out

    conn = kbc.connect()
    try:
        row = conn.execute(
            "SELECT status, claim_lock, worker_pid, consecutive_failures FROM tasks WHERE id=?", (tid,)).fetchone()
        run = conn.execute("SELECT status, outcome FROM task_runs WHERE task_id=?", (tid,)).fetchone()
        comments = [c.body for c in kb.list_comments_after(conn, tid, after_id=0)]
        ready = [t.id for t in kb.list_tasks(conn, status="ready")]
    finally:
        conn.close()
    assert (row["status"], row["claim_lock"], row["worker_pid"]) == ("ready", None, None)
    assert row["consecutive_failures"] == failures_before
    assert (run["status"], run["outcome"]) == ("interrupted", "interrupted")
    assert any("wire CLI flag" in b for b in comments)
    assert tid in ready  # claimable again: a fresh worker resumes from the handoff comment


def test_stale_worker_cannot_park_a_card_a_successor_owns(other_board, monkeypatch):
    from tools import kanban_tools as kt
    monkeypatch.setenv("HERMES_KANBAN_RUN_ID", "999999")
    out = json.loads(kt._handle_park({"handoff": "x"}))
    assert out.get("error")
