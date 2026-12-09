"""Ordered restart, plan steps 2 and 3: admission closure, the drain journal, resume.

Step 2 (§4.1, §4.4.4, §10): the cron and delegation admission gates, every-board worker counting,
owned-only parking with foreign cards left ``running``, ``restart_journal.jsonl`` and ``restart_id``.
Step 3 (§7): handoff rendering and repair, unknown-admission settlement against ``restart_id``, the
durable voice record and its one boot resume. Everything is gated on ``agent.restart_ordered``.
"""
from __future__ import annotations

import json
import logging
import os
import subprocess
import sys
import time
from types import SimpleNamespace

import pytest

import gateway.run  # (bootstrap import must precede the home I/O guard)
from gateway import restart_journal, restart_phases as rp, restart_resume as rr, restart_voice
from tests.gateway.restart_test_helpers import make_restart_runner


@pytest.fixture
def home(monkeypatch, tmp_path):
    root = tmp_path / "root"
    root.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(root))
    monkeypatch.setattr("hermes_constants.get_default_hermes_root", lambda *a, **k: root)
    monkeypatch.setattr(restart_voice, "_last_write", {})
    return root


def _ordered_runner(**kw):
    runner = make_restart_runner()[0]
    runner._restart_phased = True
    runner._restart_phase_settings = rp.PhaseSettings(600.0, 45.0, 360.0, 90.0, kw.get("ordered", True), 120.0)
    runner._restart_deadline_at = None
    runner._restart_sessions_at = None
    runner._scale_to_zero_status = lambda *a, **k: None
    return runner


# ── §10: the journal ────────────────────────────────────────────────────────────────────────

def test_journal_appends_one_json_line_per_event(home):
    restart_journal.record("request", "r1", pid=7)
    restart_journal.record("phase", "r1", phase="sessions")
    rows = [json.loads(line) for line in (home / "state" / restart_journal.NAME).read_text().splitlines()]
    assert [r["event"] for r in rows] == ["request", "phase"]
    assert all(r["restart_id"] == "r1" for r in rows)


def test_journal_rotates_at_1mb_and_keeps_two_files(home, monkeypatch):
    monkeypatch.setattr(restart_journal, "MAX_BYTES", 400)
    for i in range(40):
        restart_journal.record("tick", "r1", i=i, pad="x" * 40)
    files = sorted(p.name for p in (home / "state").iterdir())
    assert files == [restart_journal.NAME, restart_journal.NAME + ".1"]
    seen = [r["i"] for r in restart_journal.read_lines()]
    assert seen == sorted(seen) and seen[-1] == 39  # oldest first, newest kept


def test_journal_never_raises_when_the_home_is_unwritable(monkeypatch):
    monkeypatch.setattr(restart_journal, "journal_path", lambda: (_ for _ in ()).throw(OSError("read-only")))
    restart_journal.record("request", "r1")  # must not raise


def test_last_restart_pairs_the_request_with_its_stop_lines(home):
    restart_journal.record("request", "r1")
    restart_journal.record("stop", "r1", epochs={"default": 4})
    restart_journal.record("request", "r2")
    found = restart_journal.last_restart(time.time(), 3600)
    assert found["restart_id"] == "r2" and found["stops"] == [] and found["resumed"] is False


def test_the_request_mints_the_id_and_every_later_line_repeats_it(home):
    runner = _ordered_runner()
    rp.anchor_deadline(runner, 100.0)
    rid = runner._restart_id
    assert rid
    assert rp.anchor_deadline(runner, 130.0) == runner._restart_deadline_at  # a second request mints nothing new
    assert runner._restart_id == rid
    rp.journal_stop(runner, "force", elapsed=1.0)
    rows = restart_journal.read_lines()
    assert [r["event"] for r in rows] == ["request", "force"]
    assert {r["restart_id"] for r in rows} == {rid}
    assert rows[1]["pid"] == os.getpid()


def test_the_stop_line_also_writes_the_voice_intent_with_this_restart_id(home):
    (home / "state").mkdir(exist_ok=True)
    (home / "state" / restart_voice.LAST_NAME).write_text(json.dumps({"default": {
        "profile": "default", "session_key": "k", "session_id": "s", "platform": "local",
        "last_voice_at": time.time() - 3600, "process_pid": os.getpid()}}))
    runner = _ordered_runner()
    rp.anchor_deadline(runner, 100.0)
    rp.journal_stop(runner, "force")
    (intent,) = json.loads((home / "state" / restart_voice.INTENT_NAME).read_text())
    assert intent["restart_id"] == runner._restart_id and intent["session_key"] == "k"


def test_flag_off_writes_no_voice_intent(home):
    (home / "state").mkdir(exist_ok=True)
    (home / "state" / restart_voice.LAST_NAME).write_text(json.dumps({"default": {
        "profile": "default", "session_key": "k", "session_id": "s", "platform": "local",
        "last_voice_at": time.time(), "process_pid": os.getpid()}}))
    rp.journal_stop(_ordered_runner(ordered=False), "force")
    assert not (home / "state" / restart_voice.INTENT_NAME).exists()


def test_flag_off_writes_no_journal(home):
    runner = _ordered_runner(ordered=False)
    rp.anchor_deadline(runner, 100.0)
    rp.journal_stop(runner, "force")
    assert not (home / "state" / restart_journal.NAME).exists()


def test_tick_journals_the_phase_change_and_the_park(home, monkeypatch):
    runner = _ordered_runner()
    runner._restart_anchor_at = 0.0
    runner._restart_deadline_at = 600.0
    runner._restart_id = "r9"
    monkeypatch.setattr(rp, "live_kanban_runs", lambda _r: 0)
    monkeypatch.setattr(rp, "live_owned_runs", lambda: 0)
    assert rp.tick(runner, 1.0) == rp.SESSIONS
    events = [r["event"] for r in restart_journal.read_lines()]
    assert "phase" in events


# ── §4.4.4: every-board counting, foreign cards left running ─────────────────────────────────

@pytest.fixture
def two_boards(monkeypatch, home):
    monkeypatch.delenv("HERMES_SESSION_ID", raising=False)
    from hermes_cli import kanban_db as kb
    from hermes_cli import kanban_db_connect as kbc
    from hermes_cli.kanban_db_boards import create_board

    kb._INITIALIZED_PATHS.clear()
    kb.init_db()
    create_board("second")
    children: list = []

    def card(board, *, owner_pid=None):
        child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(120)"])
        children.append(child)
        conn = kbc.connect(board=board)
        try:
            tid = kb.create_task(conn, title=f"card-{board}", assignee="x")
            kb.claim_task(conn, tid)
            run_id = kb._current_run_id(conn, tid)
            conn.execute("UPDATE tasks SET worker_pid=? WHERE id=?", (child.pid, tid))
            if owner_pid is not None:
                kb._append_event(conn, tid, "owner_admitted", {"pid": owner_pid}, run_id=run_id)
            conn.commit()
        finally:
            conn.close()
        return SimpleNamespace(tid=tid, board=board, pid=child.pid)

    yield SimpleNamespace(card=card, kb=kb, kbc=kbc, boards=[kb.DEFAULT_BOARD, "second"])
    for child in children:
        if child.poll() is None:
            child.kill()
            child.wait(timeout=10)


def test_census_counts_every_board_and_splits_owned_from_foreign(two_boards, monkeypatch):
    from hermes_cli import kanban_shutdown_park as ksp
    monkeypatch.setattr(ksp, "_board_slugs", lambda: two_boards.boards)
    mine = two_boards.card("default")                       # a direct child of this process: owned
    foreign = two_boards.card("second", owner_pid=1)        # another process admitted it: foreign
    census = ksp.live_worker_census()
    assert [c["task_id"] for c in census["owned"]] == [mine.tid]
    assert [c["task_id"] for c in census["foreign"]] == [foreign.tid]
    assert census["foreign"][0]["board"] == "second"


def test_ordered_live_runs_include_a_foreign_worker_flag_off_does_not(two_boards, monkeypatch):
    from hermes_cli import kanban_shutdown_park as ksp
    monkeypatch.setattr(ksp, "_board_slugs", lambda: two_boards.boards)
    two_boards.card("default")
    two_boards.card("second", owner_pid=1)
    assert rp.live_kanban_runs(_ordered_runner()) == 2
    assert rp.live_kanban_runs(_ordered_runner(ordered=False)) == 1
    assert rp.live_owned_runs() == 1  # the §5 tripwire never counts what this process cannot end


def test_a_dead_pid_is_not_a_live_worker(two_boards, monkeypatch):
    from hermes_cli import kanban_shutdown_park as ksp
    monkeypatch.setattr(ksp, "_board_slugs", lambda: two_boards.boards)
    card = two_boards.card("default")
    os.kill(card.pid, 9)
    time.sleep(0.3)
    assert ksp.live_worker_census()["owned"] == []


def test_the_straggler_park_leaves_a_foreign_card_running_and_journals_it(two_boards, home, monkeypatch, caplog):
    from hermes_cli import kanban_shutdown_park as ksp
    monkeypatch.setattr(ksp, "_board_slugs", lambda: two_boards.boards)
    monkeypatch.setattr(ksp, "signal_parked", lambda parked: None)  # never SIGTERM the test process
    mine = two_boards.card("default")
    foreign = two_boards.card("second", owner_pid=1)
    runner = _ordered_runner()
    runner._restart_id = "r5"
    with caplog.at_level(logging.WARNING, logger="gateway.run"):
        parked = rp.park_board_stragglers(runner)
    assert [p["task_id"] for p in parked] == [mine.tid]
    conn = two_boards.kbc.connect(board="second")
    try:
        row = conn.execute("SELECT status, worker_pid FROM tasks WHERE id=?", (foreign.tid,)).fetchone()
        assert row["status"] == "running" and row["worker_pid"] == foreign.pid
        assert conn.execute("SELECT COUNT(*) FROM task_events WHERE task_id=? AND kind='interrupted'",
                            (foreign.tid,)).fetchone()[0] == 0
    finally:
        conn.close()
    assert any(f"foreign worker {foreign.pid} on second/{foreign.tid} cannot be signalled; left running" in r.message
               for r in caplog.records)
    park_line = next(r for r in restart_journal.read_lines() if r["event"] == "park")
    assert park_line["foreign_left_running"] == [f"second/{foreign.tid}"]
    assert park_line["parked"] == [f"default/{mine.tid}"]


# ── §4.1: admission closure ─────────────────────────────────────────────────────────────────

def test_admission_closes_only_for_an_ordered_request():
    runner = _ordered_runner()
    assert rp.restart_admission_closed(runner) is False  # no request yet
    runner._restart_requested = True
    assert rp.restart_admission_closed(runner) is True
    assert rp.restart_admission_closed(_ordered_runner(ordered=False)) is False


def test_the_cron_gate_is_wired_into_the_in_process_scheduler_only():
    import inspect
    from gateway import run_bootstrap
    src = inspect.getsource(run_bootstrap._start_cron_ticker)
    gate = src.index("restart_admission_closed(runner)")
    assert "isinstance(cron_provider, InProcessCronScheduler)" in src[gate - 400:gate]


def test_delegation_spawn_is_refused_during_an_ordered_restart_but_control_actions_work(monkeypatch):
    from agent.restart_soft_stop import RestartRecord
    from agent.subagents import spawn
    monkeypatch.setattr(spawn, "restart_record", lambda now=None: RestartRecord("board", 9e9, True, True))
    out = json.loads(spawn.delegate_task(goal="do a thing", parent_agent=SimpleNamespace()))
    assert "gateway restart is in progress" in out["error"]
    monkeypatch.setattr(spawn, "restart_record", lambda now=None: RestartRecord(None, None, False, False))
    assert "gateway restart is in progress" not in spawn.delegate_task(
        action="list", parent_agent=SimpleNamespace())


# ── §7.1: handoff rendering and repair ───────────────────────────────────────────────────────

def test_the_newest_handoff_renders_in_full_outside_the_comment_window():
    from hermes_cli import kanban_db_context as ctx
    from hermes_cli.kanban_db import Comment
    big = "[handoff] " + "x" * 12816
    comments = [Comment(id=1, task_id="t", author="gateway", body=big, created_at=1)]
    comments += [Comment(id=i + 2, task_id="t", author="a", body=f"note {i}", created_at=2 + i) for i in range(40)]
    lines: list[str] = []
    ctx._ctx_comments(lines, comments, task_id="t", now=1000, capped=True)
    text = "\n".join(lines)
    assert "## Handoff from the previous run" in text
    assert text.count("x") >= 8000  # the old 2 KB cap would keep a sixth of it
    assert text.count("x") < 12816 and "truncated" in text
    assert "note 39" in text and "note 0" not in text  # the 30-window still applies to ordinary comments
    assert text.count("[handoff]") == 1                  # rendered once, not again in the thread


def test_other_comments_keep_the_2kb_cap():
    from hermes_cli import kanban_db_context as ctx
    from hermes_cli.kanban_db import Comment
    lines: list[str] = []
    ctx._ctx_comments(lines, [Comment(id=1, task_id="t", author="a", body="y" * 5000, created_at=1)], task_id="t", now=1000, capped=True)
    assert "## Handoff from the previous run" not in "\n".join(lines)
    assert "y" * 2049 not in "\n".join(lines)


def test_repair_writes_the_forced_handoff_for_a_park_whose_comment_failed(two_boards, monkeypatch):
    from hermes_cli import boot_recovery as br
    card = two_boards.card("default")
    conn = two_boards.kbc.connect()
    try:
        two_boards.kb._append_event(conn, card.tid, "interrupted", {"handoff_missing": True, "reason": "gateway restart"})
        conn.commit()
    finally:
        conn.close()
    path = two_boards.kb.kanban_db_path(board="default")
    monkeypatch.setattr(br, "discover_boards", lambda only="all": [("default", path)])
    since = int(time.time()) - 60
    assert rr.count_handoff_missing(since) == 1
    assert rr.repair_handoff_missing(since) == (1, 0)
    conn = two_boards.kbc.connect()
    try:
        bodies = [r["body"] for r in conn.execute("SELECT body FROM task_comments WHERE task_id=?", (card.tid,))]
    finally:
        conn.close()
    assert bodies and bodies[-1].startswith("[handoff] Parked by the gateway restart deadline")
    assert rr.repair_handoff_missing(since) == (0, 0)  # repaired once, not again


# ── §7.3: the durable voice record and its intent ────────────────────────────────────────────

def _flag(monkeypatch, on=True):
    monkeypatch.setattr(restart_voice, "_ordered_enabled", lambda: on)


def test_stamp_writes_one_record_per_profile_and_throttles_to_a_minute(home, monkeypatch):
    _flag(monkeypatch)
    assert restart_voice.stamp("sid1", "key1", now=1000.0) is True
    assert restart_voice.stamp("sid1", "key1", now=1030.0) is False  # inside the 60 s throttle
    assert restart_voice.stamp("sid1", "key1", now=1061.0) is True
    (record,) = json.loads((home / "state" / restart_voice.LAST_NAME).read_text()).values()
    assert record["session_id"] == "sid1" and record["platform"] == "local" and record["process_pid"] == os.getpid()
    assert record["last_voice_at"] == 1061.0


def test_stamp_does_nothing_with_the_flag_off_or_no_session(home, monkeypatch):
    _flag(monkeypatch, on=False)
    assert restart_voice.stamp("sid1", "key1", now=1000.0) is False
    assert restart_voice.stamp("", "", now=2000.0) is False
    assert not (home / "state" / restart_voice.LAST_NAME).exists()


def test_open_and_touch_session_leave_the_durable_trail(home, monkeypatch):
    from gateway import active_voice
    _flag(monkeypatch)
    active_voice.open_session("sid-open", "key-open")
    (record,) = json.loads((home / "state" / restart_voice.LAST_NAME).read_text()).values()
    assert record["session_key"] == "key-open"
    active_voice.close_session("sid-open", "key-open")


def _record(home, *, age_s, pid, profile="default", now=100000.0):
    (home / "state").mkdir(exist_ok=True)
    (home / "state" / restart_voice.LAST_NAME).write_text(json.dumps({profile: {
        "profile": profile, "session_key": f"k-{profile}", "session_id": f"s-{profile}", "platform": "local",
        "last_voice_at": now - age_s, "process_pid": pid}}))


def test_an_11_hour_old_record_makes_an_intent_a_13_hour_old_one_does_not(home):
    _record(home, age_s=11 * 3600, pid=os.getpid())
    intents = restart_voice.write_resume_intent("r1", now=100000.0)
    assert [i["session_key"] for i in intents] == ["k-default"] and intents[0]["restart_id"] == "r1"
    _record(home, age_s=13 * 3600, pid=os.getpid())
    assert restart_voice.write_resume_intent("r1", now=100000.0) == []


def test_a_record_from_another_live_process_is_not_resumed(home):
    live = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
    try:
        _record(home, age_s=60, pid=live.pid)
        assert restart_voice.write_resume_intent("r1", now=100000.0, stopping_pid=os.getpid()) == []
    finally:
        live.kill()
        live.wait(timeout=10)


def test_a_record_from_a_dead_process_is_resumed(home):
    dead = subprocess.Popen([sys.executable, "-c", "pass"])
    dead.wait(timeout=10)
    _record(home, age_s=60, pid=dead.pid)
    assert len(restart_voice.write_resume_intent("r1", now=100000.0, stopping_pid=os.getpid())) == 1


def test_at_most_four_intents(home):
    (home / "state").mkdir(exist_ok=True)
    (home / "state" / restart_voice.LAST_NAME).write_text(json.dumps({
        f"p{i}": {"profile": f"p{i}", "session_key": f"k{i}", "session_id": f"s{i}", "platform": "local",
                  "last_voice_at": 100000.0 - i, "process_pid": os.getpid()} for i in range(6)}))
    assert len(restart_voice.write_resume_intent("r1", now=100000.0)) == restart_voice.MAX_INTENTS


def test_claiming_the_intent_deletes_it_so_a_second_boot_resumes_nothing(home):
    _record(home, age_s=60, pid=os.getpid())
    restart_voice.write_resume_intent("r1", now=100000.0)
    assert len(restart_voice.claim_intents()) == 1
    assert restart_voice.claim_intents() == []
    assert not (home / "state" / restart_voice.INTENT_NAME).exists()


class _Store:
    def __init__(self):
        self.marked: list[tuple[str, str]] = []

    def mark_resume_pending(self, key, reason):
        self.marked.append((key, reason))
        return True

    def lookup_by_session_id(self, sid):
        return SimpleNamespace(session_key=f"key-of-{sid}")


def test_boot_marks_exactly_one_voice_session_and_never_twice(home, monkeypatch):
    runner = _ordered_runner()
    runner.session_store = _Store()
    _record(home, age_s=11 * 3600, pid=os.getpid())
    restart_journal.record("request", "r1")
    restart_journal.record("stop", "r1", epochs={"default": 4})
    restart_voice.write_resume_intent("r1", now=100000.0)
    monkeypatch.setattr(rr, "settle_unknown_admissions", lambda *a, **k: [])
    first = rr.resume_ordered_sessions(runner)
    assert first["voice"] == 1 and runner.session_store.marked == [("k-default", "restart_interrupted")]
    again = rr.resume_ordered_sessions(runner)  # a second boot of the same restart: journalled boot-resume
    assert again["voice"] == 0 and len(runner.session_store.marked) == 1


def test_an_intent_naming_another_restart_resumes_nothing(home, monkeypatch):
    runner = _ordered_runner()
    runner.session_store = _Store()
    _record(home, age_s=60, pid=os.getpid())
    restart_voice.write_resume_intent("old-restart", now=100000.0)
    restart_journal.record("request", "r2")
    restart_journal.record("stop", "r2", epochs={"default": 4})
    monkeypatch.setattr(rr, "settle_unknown_admissions", lambda *a, **k: [])
    assert rr.resume_ordered_sessions(runner)["voice"] == 0 and runner.session_store.marked == []


def test_boot_resume_is_inert_with_the_flag_off(home):
    runner = _ordered_runner(ordered=False)
    runner.session_store = _Store()
    restart_journal.record("request", "r1")
    restart_journal.record("stop", "r1", epochs={"default": 4})
    assert rr.resume_ordered_sessions(runner) == {"settled": 0, "voice": 0, "restart_id": None}
    assert runner.session_store.marked == []


def test_no_stop_line_means_nothing_is_resumed(home):
    runner = _ordered_runner()
    runner.session_store = _Store()
    restart_journal.record("request", "r1")  # the gateway crashed: nothing journalled a stop for it
    assert rr.resume_ordered_sessions(runner)["restart_id"] is None


# ── §7.2: unknown-admission settlement against restart_id ───────────────────────────────────

def _authority(rows, *, epoch=9, profile="default"):
    settled: list[str] = []

    class _Admissions:
        def list_unknown(self):
            return rows

        def resolve_unknown(self, *, epoch, admission_id, generation, notice=None):
            settled.append(admission_id)

    return SimpleNamespace(profile_id=profile, epoch=epoch, persistence=SimpleNamespace(admissions=_Admissions())), settled


def _admission(aid, owner_epoch, session="s1"):
    return {"admission_id": aid, "owner_epoch": owner_epoch, "generation": 1, "target_session_id": session,
            "status": "unknown", "payload": {}, "principal_id": "u"}


def _settle(monkeypatch, authority, restart, now=1000.0):
    monkeypatch.setattr("gateway.session_authorities.all_authorities", lambda runner: [authority])
    monkeypatch.setattr("gateway.session_authority.admission_row", lambda row: row)
    monkeypatch.setattr(rr, "_freshness_window", lambda: 3600.0)
    runner = SimpleNamespace(session_store=_Store())
    return rr.settle_unknown_admissions(runner, restart, now), runner


def test_an_unknown_admission_of_the_stopping_epoch_settles_and_its_session_resumes(monkeypatch):
    authority, settled = _authority([_admission("a1", owner_epoch=4)])
    restart = {"stops": [{"t": 990.0, "epochs": {"default": 4}}]}
    out, runner = _settle(monkeypatch, authority, restart)
    assert settled == ["a1"] and out[0]["session_id"] == "s1"
    assert runner.session_store.marked == [("key-of-s1", "restart_interrupted")]


def test_a_foreign_epoch_stays_unknown(monkeypatch):
    authority, settled = _authority([_admission("a1", owner_epoch=3)])
    out, _runner = _settle(monkeypatch, authority, {"stops": [{"t": 990.0, "epochs": {"default": 4}}]})
    assert settled == [] and out == []


def test_a_missing_stop_line_settles_nothing(monkeypatch):
    authority, settled = _authority([_admission("a1", owner_epoch=4)])
    out, _runner = _settle(monkeypatch, authority, {"stops": []})
    assert settled == [] and out == []


def test_a_stale_stop_line_settles_nothing(monkeypatch):
    authority, settled = _authority([_admission("a1", owner_epoch=4)])
    out, _runner = _settle(monkeypatch, authority, {"stops": [{"t": 1000.0 - 7200, "epochs": {"default": 4}}]})
    assert settled == [] and out == []


def test_a_profile_the_stop_did_not_journal_is_left_alone(monkeypatch):
    authority, settled = _authority([_admission("a1", owner_epoch=4)], profile="other")
    out, _runner = _settle(monkeypatch, authority, {"stops": [{"t": 990.0, "epochs": {"default": 4}}]})
    assert settled == [] and out == []
