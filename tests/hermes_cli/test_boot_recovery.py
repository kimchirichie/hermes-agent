"""Boot recovery: restart casualties return to work, idempotently, on throwaway boards only."""
from __future__ import annotations

import json
import subprocess
import sys
import time
from pathlib import Path

import pytest

from hermes_cli import boot_recovery as br
from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_connect as kbc
from hermes_cli import kanban_shutdown_park as park

STALE = "pid 4242 exited rate-limited (quota wall) — requeued without counting a failure"


@pytest.fixture
def home(tmp_path, monkeypatch):
    h = tmp_path / ".hermes"
    h.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(h))
    monkeypatch.setenv("HERMES_KANBAN_HOME", str(h))
    monkeypatch.delenv("HERMES_KANBAN_DB", raising=False)
    monkeypatch.delenv("HERMES_KANBAN_BOARD", raising=False)
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    kb._INITIALIZED_PATHS.clear()
    kb.init_db()
    return h


def _mk_board(home: Path, slug: str) -> Path:
    d = home / "kanban" / "boards" / slug
    d.mkdir(parents=True)
    (d / "board.json").write_text(json.dumps({"slug": slug}))
    kb._INITIALIZED_PATHS.clear()
    conn = kbc.connect(board=slug)
    conn.close()
    return d / "kanban.db"


def _dead_pid() -> int:
    p = subprocess.Popen([sys.executable, "-c", "pass"])
    p.wait()
    return p.pid


def _parked_card(conn, *, title="plain work", body="body text", stale=True) -> str:
    """A card a shutdown parked: ready, newest run ``interrupted``, quota note stamped."""
    tid = kb.create_task(conn, title=title, body=body, assignee="worker")
    kb.claim_task(conn, tid)
    row = conn.execute("SELECT claim_lock, current_run_id FROM tasks WHERE id=?", (tid,)).fetchone()
    assert park.park_run(conn, tid, claim_lock=row["claim_lock"], pid=1, run_id=row["current_run_id"],
                         reason="gateway restart") is not None
    if stale:
        conn.execute("UPDATE tasks SET last_failure_error=? WHERE id=?", (STALE, tid))
        conn.execute("UPDATE task_runs SET error=? WHERE task_id=?", (STALE, tid))
        conn.commit()
    return tid


def _running_card(conn, pid: int) -> str:
    tid = kb.create_task(conn, title="in flight", assignee="worker")
    kb.claim_task(conn, tid)
    conn.execute("UPDATE tasks SET worker_pid=? WHERE id=?", (pid, tid))
    conn.commit()
    return tid


def _run(home, **kw):
    return br.run(state_dir=home / "state", log_dir=home / "logs", file_card=False, **kw)


def _row(path: Path, tid: str):
    conn = kbc.connect(db_path=path)
    try:
        return dict(conn.execute("SELECT * FROM tasks WHERE id=?", (tid,)).fetchone())
    finally:
        conn.close()


def _events(path: Path, tid: str, kind="boot_recovery"):
    conn = kbc.connect(db_path=path)
    try:
        return conn.execute("SELECT payload FROM task_events WHERE task_id=? AND kind=?", (tid, kind)).fetchall()
    finally:
        conn.close()


def test_parked_card_with_stale_note_is_cleared(home):
    db = home / "kanban.db"
    conn = kbc.connect(db_path=db)
    tid = _parked_card(conn)
    from hermes_cli.kanban_db_respawn_guard import check_respawn_guard
    assert check_respawn_guard(conn, tid) == "blocker_auth"
    conn.close()

    res = _run(home)

    row = _row(db, tid)
    assert row["status"] == "ready" and row["last_failure_error"] is None
    assert res["cards"]["resumed"] == 1 and res["unrecovered"] == []
    ev = _events(db, tid)
    assert len(ev) == 1 and "boot recovery" in json.loads(ev[0]["payload"])["reason"]
    conn = kbc.connect(db_path=db)
    assert check_respawn_guard(conn, tid) is None
    conn.close()
    assert (home / "state" / br.RESULT_NAME).is_file()
    assert "cards interrupted=1 resumed=1" in (home / "logs" / br.LOG_NAME).read_text()


def test_live_pid_is_left_alone(home):
    db = home / "kanban.db"
    worker = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
    try:
        conn = kbc.connect(db_path=db)
        tid = _running_card(conn, worker.pid)
        conn.close()
        before = _row(db, tid)

        res = _run(home)

        assert _row(db, tid) == before
    finally:
        worker.kill()
        worker.wait()
    assert res["cards"]["left_alone_live_worker"] == 1 and res["cards"]["resumed"] == 0


def test_dead_pid_running_card_returns_to_ready(home):
    db = home / "kanban.db"
    conn = kbc.connect(db_path=db)
    tid = _running_card(conn, _dead_pid())
    conn.close()

    res = _run(home)

    assert _row(db, tid)["status"] == "ready"
    assert [a["action"] for a in res["cards"]["actions"]] == ["reclaim"]
    assert len(_events(db, tid)) == 1


def test_money_card_resumes_with_title_and_body_untouched(home):
    db = home / "kanban.db"
    conn = kbc.connect(db_path=db)
    title, body = "Refund $1,200 to customer for order 5531", "Issue the Stripe refund and email the customer."
    tid = _parked_card(conn, title=title, body=body)
    conn.close()

    _run(home)

    row = _row(db, tid)
    assert (row["title"], row["body"]) == (title, body)
    assert row["status"] == "ready" and row["last_failure_error"] is None


def test_second_run_changes_nothing(home):
    db = home / "kanban.db"
    conn = kbc.connect(db_path=db)
    tid = _parked_card(conn)
    dead = _running_card(conn, _dead_pid())
    conn.close()

    first = _run(home)
    snap = (_row(db, tid), _row(db, dead), len(_events(db, tid)), len(_events(db, dead)))
    second = _run(home)

    assert first["cards"]["resumed"] == 2
    assert second["cards"]["resumed"] == 0
    assert (_row(db, tid), _row(db, dead), len(_events(db, tid)), len(_events(db, dead))) == snap


def test_dry_run_writes_nothing(home):
    db = home / "kanban.db"
    conn = kbc.connect(db_path=db)
    tid = _parked_card(conn)
    dead = _running_card(conn, _dead_pid())
    conn.close()
    before = (_row(db, tid), _row(db, dead))

    res = br.run(dry_run=True, state_dir=home / "state", log_dir=home / "logs", file_card=False)

    assert res["cards"]["resumed"] == 2 and res["dry_run"] is True
    assert (_row(db, tid), _row(db, dead)) == before
    assert _events(db, tid) == [] and _events(db, dead) == []
    assert not (home / "state" / br.RESULT_NAME).exists() and not (home / "logs" / br.LOG_NAME).exists()


def test_proof_boards_are_skipped_real_boards_are_not(home):
    real = _mk_board(home, "didi")
    proof = _mk_board(home, "treeproof")
    probe = _mk_board(home, "prioprobe2")
    ids = {}
    for path in (real, proof, probe):
        conn = kbc.connect(db_path=path)
        ids[path] = _parked_card(conn)
        conn.close()
    proof_before = _row(proof, ids[proof])

    res = _run(home)

    assert _row(real, ids[real])["last_failure_error"] is None
    assert _row(proof, ids[proof]) == proof_before
    assert _row(probe, ids[probe])["last_failure_error"] == STALE
    assert res["boards"] == ["default", "didi"]


def test_typed_block_waits_with_reason(home):
    db = home / "kanban.db"
    conn = kbc.connect(db_path=db)
    tid = _parked_card(conn, stale=False)
    kb.claim_task(conn, tid)
    kb.block_task(conn, tid, reason="needs a human", kind="needs_input")
    conn.close()
    res = _run(home)
    assert _row(db, tid)["status"] == "blocked"
    assert res["cards"]["waiting"] in ({}, {"blocked_needs_input": 1})


def test_unrecovered_files_one_priority1_card(home, monkeypatch):
    db = home / "kanban.db"
    conn = kbc.connect(db_path=db)
    tid = _parked_card(conn)
    conn.close()
    monkeypatch.setattr(br, "_verify", lambda conn, tid: "blocker_auth")

    res = br.run(state_dir=home / "state", log_dir=home / "logs", file_card=True)
    again = br.run(state_dir=home / "state", log_dir=home / "logs", file_card=True)

    assert [u["task_id"] for u in res["unrecovered"]] == [tid]
    card = _row(db, res["card"])
    assert card["assignee"] == "mumu" and card["priority"] == 1
    assert again["card"] is None or again["card"] == res["card"]


def test_cron_casualties_exclude_capacity_failures(home):
    now = time.time()
    stamp = time.strftime("%Y-%m-%dT%H:%M:%S-08:00", time.localtime(now - 60))
    jobs = [
        {"id": "a", "name": "shutdown", "last_status": "error", "last_run_at": stamp,
         "last_error": "Gateway shutdown (restart) killed the job's tool subprocess before the run finished."},
        {"id": "b", "name": "capacity", "last_status": "error", "last_run_at": stamp, "last_error": "HTTP 429 rate limit"},
        {"id": "c", "name": "524", "last_status": "error", "last_run_at": stamp, "last_error": "524 peer closed connection"},
        {"id": "d", "name": "ok", "last_status": "ok", "last_run_at": stamp, "last_error": None},
    ]
    (home / "cron").mkdir(exist_ok=True)
    (home / "cron" / "jobs.json").write_text(json.dumps({"jobs": jobs}))
    assert [c["job_id"] for c in br.scan_cron(home, int(now - 3600))] == ["a"]


def test_sessions_pending_and_resumed(home):
    from datetime import datetime
    now = datetime.now().isoformat()
    (home / "sessions").mkdir(exist_ok=True)
    entry = {"resume_pending": True, "resume_reason": "restart_interrupted", "origin": {"p": 1},
             "last_resume_marked_at": now, "suspended": False}
    (home / "sessions" / "sessions.json").write_text(json.dumps({"_README": "x", "k1": entry, "k2": {**entry, "resume_pending": False}}))
    first = br.scan_sessions(home, time.time(), set())
    assert first["pending"] == 1 and first["resumed"] == 0
    (home / "sessions" / "sessions.json").write_text(json.dumps({"k1": {**entry, "resume_pending": False}}))
    second = br.scan_sessions(home, time.time(), set(first["pending_ids"]))
    assert second["pending"] == 0 and second["resumed"] == 1


def test_schemaless_board_is_reported_not_fatal(home):
    import sqlite3
    d = home / "kanban" / "boards" / "husk"
    d.mkdir(parents=True)
    (d / "board.json").write_text("{}")
    sqlite3.connect(d / "kanban.db").close()
    conn = kbc.connect(db_path=home / "kanban.db")
    tid = _parked_card(conn)
    conn.close()

    res = _run(home)

    assert _row(home / "kanban.db", tid)["last_failure_error"] is None
    assert any(e["board"] == "husk" for e in res["errors"])


def test_old_interrupted_card_still_loses_its_stale_note(home):
    db = home / "kanban.db"
    conn = kbc.connect(db_path=db)
    tid = _parked_card(conn)
    conn.execute("UPDATE task_runs SET ended_at = ended_at - 86400 * 3 WHERE task_id = ?", (tid,))
    conn.commit()
    conn.close()

    _run(home)

    assert _row(db, tid)["last_failure_error"] is None


def test_default_board_stub_directory_is_ignored(home):
    d = home / "kanban" / "boards" / "default"
    d.mkdir(parents=True)
    (d / "board.json").write_text("{}")
    (d / "kanban.db").write_bytes(b"")
    assert [s for s, _ in br.discover_boards("all")] == ["default"]
