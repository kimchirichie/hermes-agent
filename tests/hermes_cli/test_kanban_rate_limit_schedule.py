"""Relative provider reset hints supplement the release rate-limit guard."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_connect as kbc
from hermes_cli import kanban_db_dispatch as kbd


@pytest.fixture
def kanban_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    home = tmp_path / ".hermes"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setenv("HERMES_KANBAN_HOME", str(home))
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    kbd._recent_worker_exits.clear()
    kb.init_db()
    return home


def _exited_status(code: int) -> int:
    return code << 8


@pytest.mark.parametrize(
    "text, expected",
    [
        (
            'Provider said: HTTP 429: {"error":{"message":"All 1 pool seat are over their '
            'rate-limit windows; the earliest resets in 168502s. Nothing was sent upstream."}}',
            168502 + kbd.RATE_LIMIT_RESET_BUFFER_SECONDS,
        ),
        (
            "Rate limit reached. Limit resets at 04:00 (in 46h 49m).",
            46 * 3600 + 49 * 60 + kbd.RATE_LIMIT_RESET_BUFFER_SECONDS,
        ),
        (
            "HTTP 429 Too Many Requests; Retry-After: 420",
            420 + kbd.RATE_LIMIT_RESET_BUFFER_SECONDS,
        ),
        (
            "Quota exceeded, resets in 99999999s",
            kbd.MAX_RATE_LIMIT_RESET_SECONDS,
        ),
        (
            "Finished syncing database in 45m with no issues.",
            None,
        ),
        ("", None),
        (None, None),
    ],
)
def test_parse_rate_limit_reset_seconds(text, expected):
    assert kbd.parse_rate_limit_reset_seconds(text) == expected


def test_provider_reset_parks_scheduled_until_reset_with_zero_guard_spam(kanban_home, monkeypatch):
    monkeypatch.setattr(kb, "_pid_alive", lambda _pid: False)
    monkeypatch.setenv("HERMES_KANBAN_CRASH_GRACE_SECONDS", "0")
    monkeypatch.setenv("HERMES_KANBAN_RATE_LIMIT_COOLDOWN_SECONDS", "300")
    now = 1_800_000_000
    monkeypatch.setattr(kbd.time, "time", lambda: now)

    with kbc.connect() as conn:
        host = kb._claimer_id().split(":", 1)[0]
        tid = kb.create_task(conn, title="parked-seat", assignee="mumu")
        claimed = kb.claim_task(conn, tid, claimer=f"{host}:w1")
        pid = 75001
        conn.execute("UPDATE tasks SET worker_pid=? WHERE id=?", (pid, tid))
        with kb.write_txn(conn):
            kb._append_event(
                conn,
                tid,
                "worker_result",
                {
                    "pid": pid,
                    "claim_lock": claimed.claim_lock,
                    "exit_code": kb.KANBAN_RATE_LIMIT_EXIT_CODE,
                    "last_output": (
                        "HTTP 429: All 1 pool seat are over their rate-limit windows; "
                        "the earliest resets in 3600s. Nothing was sent upstream."
                    ),
                },
                run_id=claimed.current_run_id,
            )
        kbd._record_worker_exit(pid, _exited_status(kb.KANBAN_RATE_LIMIT_EXIT_CODE))

        kbd.detect_crashed_workers(conn)

        task = kb.get_task(conn, tid)
        assert task.status == "scheduled"
        assert task.scheduled_until == now + 3600 + kbd.RATE_LIMIT_RESET_BUFFER_SECONDS
        assert task.consecutive_failures == 0

        ev = conn.execute(
            "SELECT payload FROM task_events WHERE task_id=? AND kind='rate_limited' ORDER BY id DESC LIMIT 1",
            (tid,),
        ).fetchone()
        payload = json.loads(ev["payload"])
        assert payload["backoff_source"] == "provider_reset"
        assert payload["backoff_seconds"] == 3600 + kbd.RATE_LIMIT_RESET_BUFFER_SECONDS

        # Before reset: stays scheduled and accumulates zero respawn_guarded events.
        assert kb.wake_due_scheduled(conn, task.scheduled_until - 1) == 0
        assert kb.get_task(conn, tid).status == "scheduled"
        guard_cnt = conn.execute(
            "SELECT COUNT(*) FROM task_events WHERE task_id=? AND kind='respawn_guarded'",
            (tid,),
        ).fetchone()[0]
        assert guard_cnt == 0

        # At reset deadline: wakes cleanly back to ready.
        assert kb.wake_due_scheduled(conn, task.scheduled_until) == 1
        woken = kb.get_task(conn, tid)
        assert woken.status == "ready"
        assert woken.scheduled_until is None


def test_exponential_backoff_without_reset_hint(kanban_home, monkeypatch):
    monkeypatch.setattr(kb, "_pid_alive", lambda _pid: False)
    monkeypatch.setenv("HERMES_KANBAN_CRASH_GRACE_SECONDS", "0")
    monkeypatch.setenv("HERMES_KANBAN_RATE_LIMIT_COOLDOWN_SECONDS", "300")
    now = 1_800_000_000
    monkeypatch.setattr(kbd.time, "time", lambda: now)

    expected_delays = [300, 600, 1200, 2400, 4800]
    with kbc.connect() as conn:
        host = kb._claimer_id().split(":", 1)[0]
        tid = kb.create_task(conn, title="exp-backoff", assignee="mumu")
        for i, expected in enumerate(expected_delays):
            kb.claim_task(conn, tid, claimer=f"{host}:w{i}")
            pid = 76000 + i
            conn.execute("UPDATE tasks SET worker_pid=? WHERE id=?", (pid, tid))
            conn.commit()
            kbd._record_worker_exit(pid, _exited_status(kb.KANBAN_RATE_LIMIT_EXIT_CODE))

            kbd.detect_crashed_workers(conn)
            task = kb.get_task(conn, tid)
            assert task.status == "ready" and task.scheduled_until is None
            now += expected - 1
            assert kbd.check_respawn_guard(conn, tid) == "rate_limit_cooldown"
            now += 1
            assert kbd.check_respawn_guard(conn, tid) is None


def test_review_lane_rate_limit_wakes_back_to_review(kanban_home, monkeypatch):
    monkeypatch.setattr(kb, "_pid_alive", lambda _pid: False)
    monkeypatch.setenv("HERMES_KANBAN_CRASH_GRACE_SECONDS", "0")
    monkeypatch.setenv("HERMES_KANBAN_RATE_LIMIT_COOLDOWN_SECONDS", "300")
    now = 1_800_000_000
    monkeypatch.setattr(kbd.time, "time", lambda: now)

    with kbc.connect() as conn:
        host = kb._claimer_id().split(":", 1)[0]
        tid = kb.create_task(conn, title="review-rl", assignee="worker")
        impl = kb.claim_task(conn, tid, claimer=f"{host}:impl")
        assert kb.request_review(conn, tid, summary="ready", reviewer="reviewer", expected_run_id=impl.current_run_id)
        assert kb.claim_review_task(conn, tid, claimer=f"{host}:rev") is not None
        with kb.write_txn(conn):
            kb._append_event(conn, tid, "worker_result", {"last_output": "HTTP 429 Retry-After: 250"},
                             run_id=kb.get_task(conn, tid).current_run_id)
        pid = 77001
        conn.execute("UPDATE tasks SET worker_pid=? WHERE id=?", (pid, tid))
        conn.commit()
        kbd._record_worker_exit(pid, _exited_status(kb.KANBAN_RATE_LIMIT_EXIT_CODE))

        kbd.detect_crashed_workers(conn)
        task = kb.get_task(conn, tid)
        assert task.status == "scheduled"
        assert task.scheduled_until == now + 300

        assert kb.wake_due_scheduled(conn, task.scheduled_until) == 1
        woken = kb.get_task(conn, tid)
        assert woken.status == "review"
        assert woken.scheduled_until is None


def test_cooldown_zero_keeps_immediate_requeue(kanban_home, monkeypatch):
    monkeypatch.setattr(kb, "_pid_alive", lambda _pid: False)
    monkeypatch.setenv("HERMES_KANBAN_CRASH_GRACE_SECONDS", "0")
    monkeypatch.setenv("HERMES_KANBAN_RATE_LIMIT_COOLDOWN_SECONDS", "0")

    with kbc.connect() as conn:
        host = kb._claimer_id().split(":", 1)[0]
        tid = kb.create_task(conn, title="no-cooldown", assignee="a")
        kb.claim_task(conn, tid, claimer=f"{host}:w0")
        pid = 78001
        conn.execute("UPDATE tasks SET worker_pid=? WHERE id=?", (pid, tid))
        conn.commit()
        kbd._record_worker_exit(pid, _exited_status(kb.KANBAN_RATE_LIMIT_EXIT_CODE))

        kbd.detect_crashed_workers(conn)
        task = kb.get_task(conn, tid)
        assert task.status == "ready"
        assert task.scheduled_until is None
