"""Boot-side recovery for a phased restart (C4): cron refire, self-check line, wiring, voice untouched."""
from __future__ import annotations

import itertools
import json
import time
from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest

import gateway.run  # (bootstrap import must precede the home I/O guard)
from gateway import restart_resume as rr


@pytest.fixture
def state(monkeypatch, tmp_path):
    root = tmp_path / "root"
    root.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(root))
    monkeypatch.setattr("hermes_constants.get_default_hermes_root", lambda *a, **k: root)
    return root


def _job(root, profile, job_id, *, next_run=None, enabled=True):
    home = root if profile == "default" else root / "profiles" / profile
    cron = home / "cron"
    cron.mkdir(parents=True, exist_ok=True)
    path = cron / "jobs.json"
    jobs = json.loads(path.read_text())["jobs"] if path.exists() else []
    jobs.append({"id": job_id, "name": job_id, "enabled": enabled, "state": "scheduled", "schedule": {"kind": "interval", "minutes": 600},
                 "next_run_at": next_run or (datetime.now().astimezone() + timedelta(hours=5)).isoformat(),
                 "prompt": "x"})
    path.write_text(json.dumps({"jobs": jobs}))


def _casualty(profile, job_id):
    return {"profile": profile, "job_id": job_id, "name": job_id, "last_run_at": datetime.now().astimezone().isoformat()}


# ── §6.3 / r1 I5: refire respects delivery evidence, and a bare `interrupted` is not a match ──

def _delivered_job(root, job_id, *, unverified=None, delivery_error=None, deliver="telegram:42"):
    home = root / "cron"
    home.mkdir(parents=True, exist_ok=True)
    path = home / "jobs.json"
    jobs = json.loads(path.read_text())["jobs"] if path.exists() else []
    jobs.append({
        "id": job_id, "name": job_id, "enabled": True, "state": "scheduled",
        "schedule": {"kind": "interval", "minutes": 600},
        "next_run_at": (datetime.now().astimezone() + timedelta(hours=5)).isoformat(),
        "prompt": "x", "deliver": deliver,
        "last_delivery_unverified": unverified, "last_delivery_error": delivery_error,
    })
    path.write_text(json.dumps({"jobs": jobs}))


def _attempting_ledger(root, session_key):
    """A delivery_obligations row left mid-send to *session_key* (the platform MAY have it)."""
    import sqlite3

    conn = sqlite3.connect(root / "state.db")
    try:
        conn.execute(
            "CREATE TABLE IF NOT EXISTS delivery_obligations (obligation_id TEXT PRIMARY KEY, "
            "session_key TEXT, platform TEXT, chat_id TEXT, thread_id TEXT, content TEXT, "
            "state TEXT, attempts INTEGER, created_at REAL, updated_at REAL, owner_pid INTEGER, "
            "owner_started_at INTEGER, last_error TEXT, adapter_profile TEXT)")
        conn.execute(
            "INSERT INTO delivery_obligations (obligation_id, session_key, platform, chat_id, content, "
            "state, attempts, created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?)",
            ("ob1", session_key, "telegram", "42", "text", "attempting", 1, time.time(), time.time()))
        conn.commit()
    finally:
        conn.close()


def test_an_unverified_delivery_is_reported_not_refired(state):
    """A target acked with no delivery proof may already have the message: never refire it."""
    _delivered_job(state, "unverified", unverified=["telegram:42"])
    plan = rr.refire_cron_casualties([_casualty("default", "unverified")], root=state, ordered=True)
    assert plan["refire"] == []
    assert plan["skipped"]["default/unverified"].startswith("delivery may have landed")


def test_a_recorded_delivery_error_blocks_a_refire(state):
    _delivered_job(state, "errored", delivery_error="telegram: 400 Bad Request")
    plan = rr.refire_cron_casualties([_casualty("default", "errored")], root=state, ordered=True)
    assert plan["refire"] == []
    assert "delivery error recorded" in plan["skipped"]["default/errored"]


def test_an_attempting_ledger_row_blocks_a_refire(state):
    """The ledger's ``attempting`` state means the send started and never acked."""
    _delivered_job(state, "inflight")
    _attempting_ledger(state, "cron:telegram:42")
    plan = rr.refire_cron_casualties([_casualty("default", "inflight")], root=state, ordered=True)
    assert plan["refire"] == []
    assert "mid-flight" in plan["skipped"]["default/inflight"]


def test_a_job_with_empty_delivery_fields_is_refired(state):
    _delivered_job(state, "clean")
    plan = rr.refire_cron_casualties([_casualty("default", "clean")], root=state, ordered=True)
    assert [j["job_id"] for j in plan["refire"]] == ["clean"]


def test_the_flag_off_plan_ignores_delivery_evidence(state):
    """Control: today's refire plan is unchanged — the evidence rule is ordered-only."""
    _delivered_job(state, "unverified2", unverified=["telegram:42"])
    plan = rr.refire_cron_casualties([_casualty("default", "unverified2")], root=state)
    assert [j["job_id"] for j in plan["refire"]] == ["unverified2"]


def test_a_bare_interrupted_is_no_longer_a_shutdown_match_under_the_flag(state):
    """§6.3 rule 1: ``CRON_SHUTDOWN_NARROW_RE`` drops the bare word; the flag-off scan keeps it."""
    from hermes_cli import boot_recovery as br
    cron = state / "cron"
    cron.mkdir(parents=True, exist_ok=True)
    now = datetime.now().astimezone().isoformat()
    (cron / "jobs.json").write_text(json.dumps({"jobs": [
        {"id": "bare", "name": "bare", "last_status": "error", "last_error": "Operation interrupted",
         "last_run_at": now, "enabled": True, "state": "scheduled",
         "schedule": {"kind": "interval", "minutes": 600}},
        {"id": "shutdown", "name": "shutdown", "last_status": "error",
         "last_error": "Gateway shutdown (restart) killed the job's tool subprocess before the run finished.",
         "last_run_at": now, "enabled": True, "state": "scheduled",
         "schedule": {"kind": "interval", "minutes": 600}},
    ]}))
    since = int(time.time()) - 3600
    assert sorted(c["job_id"] for c in br.scan_cron(state, since)) == ["bare", "shutdown"]
    assert sorted(c["job_id"] for c in br.scan_cron(state, since, ordered=True)) == ["shutdown"]


def test_the_boot_resume_line_carries_the_stopped_restarts_id(state):
    """§10: the boot writes one ``boot-resume`` line repeating the id the request minted."""
    from gateway import restart_journal as journal

    journal.write("request", "rid-123", board_s=360.0)
    journal.write("force", "rid-123", reason="gateway restart")
    result = {"cards": {"resumed": 2, "left_alone_live_worker": 1}}
    rr._journal_boot_resume(result, fired=1, plan={"skipped": {"default/x": "cap per boot"}})
    lines = [r for r in journal.records() if r["kind"] == "boot-resume"]
    assert len(lines) == 1
    assert lines[0]["restart_id"] == "rid-123"
    assert lines[0]["cron_refired"] == 1 and lines[0]["cron_skipped"] == 1
    assert journal.has_line("rid-123", ("force", "boot-resume"))


def test_cron_refire_plan_caps_skips_capacity_and_loop_guard(state):
    for i in range(8):
        _job(state, "default", f"j{i}")
    plan = rr.refire_cron_casualties([_casualty("default", f"j{i}") for i in range(8)], root=state)
    assert len(plan["refire"]) == rr.CRON_CAP
    assert sum(1 for v in plan["skipped"].values() if v == "cap per boot") == 2
    # the next boot: the same jobs died again, so they are reported and not refired a second time
    again = rr.refire_cron_casualties([_casualty("default", j["job_id"]) for j in plan["refire"]], root=state)
    assert again["refire"] == [] and all("twice" in v for v in again["skipped"].values())


def test_cron_refire_skips_paused_and_due_soon(state):
    _job(state, "default", "paused", enabled=False)
    _job(state, "default", "soon", next_run=(datetime.now().astimezone() + timedelta(minutes=3)).isoformat())
    _job(state, "default", "later")
    plan = rr.refire_cron_casualties([_casualty("default", n) for n in ("paused", "soon", "later")], root=state)
    assert [j["job_id"] for j in plan["refire"]] == ["later"]
    assert plan["skipped"]["default/soon"].startswith("due within")


@pytest.mark.asyncio
async def test_three_killed_one_capacity_failed_three_refired_staggered(state, monkeypatch):
    """The boot scan drops the capacity failure; the three casualties fire in order, spaced by the stagger."""
    from hermes_cli import boot_recovery as br
    now = datetime.now().astimezone().isoformat()
    cron = state / "cron"
    cron.mkdir()
    jobs = [{"id": f"k{i}", "name": f"k{i}", "last_status": "error", "last_error": "Gateway shutdown (restart): interrupted",
             "last_run_at": now, "enabled": True, "state": "scheduled", "schedule": {"kind": "interval", "minutes": 600},
             "next_run_at": (datetime.now().astimezone() + timedelta(hours=5)).isoformat()} for i in range(3)]
    jobs.append({"id": "cap", "name": "cap", "last_status": "error", "last_error": "429 rate limit, overloaded",
                 "last_run_at": now, "enabled": True, "state": "scheduled",
                 "next_run_at": (datetime.now().astimezone() + timedelta(hours=5)).isoformat()})
    (cron / "jobs.json").write_text(json.dumps({"jobs": jobs}))
    casualties = br.scan_cron(state, int(time.time()) - 3600)
    assert sorted(c["job_id"] for c in casualties) == ["k0", "k1", "k2"]
    plan = rr.refire_cron_casualties(casualties, root=state)
    fired_at = []
    import cron.jobs as cj
    monkeypatch.setattr(cj, "trigger_job", lambda jid, *a, **k: fired_at.append((jid, time.monotonic())) or {"id": jid})
    assert await rr.fire_staggered(plan, root=state, stagger_s=0.2) == 3
    ids = [f[0] for f in fired_at]
    assert ids == ["k0", "k1", "k2"]
    assert all(b[1] - a[1] >= 0.19 for a, b in itertools.pairwise(fired_at))


def test_self_check_line_and_failures():
    result = {"cards": {"interrupted": 4, "resumed": 3, "waiting": {"blocker_auth": 1}}, "sessions": {"resumed": 2}}
    ok = rr.self_check_line(result, 2, 0, "ok")
    assert ok == ("boot-recovery: cards interrupted=4 resumed=3 waiting=1(blocker_auth:1) sessions resumed=2 "
                  "crons refired=2 handoff_missing=0 guard=ok")
    plan = {"skipped": {"default/j": "refire failed: OSError"}}
    assert len(rr.failures(result, 1, "tripped", plan)) == 3
    assert rr.failures(result, 0, "ok", {"skipped": {"x": "paused or gone"}}) == []


@pytest.mark.asyncio
async def test_sweep_never_raises_and_files_a_card_when_it_throws(state, monkeypatch):
    from hermes_cli import boot_recovery as br
    filed = []
    monkeypatch.setattr(br, "run", lambda **k: (_ for _ in ()).throw(RuntimeError("boom")))
    monkeypatch.setattr(br, "_file_card", lambda unrec, errs, now: filed.append(errs) or "t_card")
    line = await rr.run_phased_boot_recovery(SimpleNamespace())
    assert "did not run" in line and filed and "boom" in filed[0][0]["error"]


@pytest.mark.asyncio
async def test_clean_sweep_files_no_card_and_writes_one_line(state, monkeypatch):
    from hermes_cli import boot_recovery as br
    filed = []
    result = {"cards": {"interrupted": 0, "resumed": 0, "waiting": {}}, "sessions": {"resumed": 0}, "cron_casualties": [],
              "unrecovered": [], "errors": []}
    monkeypatch.setattr(br, "run", lambda **k: result)
    monkeypatch.setattr(br, "_file_card", lambda *a: filed.append(a))
    monkeypatch.setattr(rr, "count_handoff_missing", lambda since: 0)
    line = await rr.run_phased_boot_recovery(SimpleNamespace())
    assert line.startswith("boot-recovery: cards interrupted=0") and filed == []
    assert (state / "logs" / br.LOG_NAME).read_text().strip().endswith("guard=ok")


def test_wiring_recovery_runs_before_the_dispatcher_and_only_with_the_flag():
    import inspect
    from gateway import run_startup
    src = inspect.getsource(run_startup)
    hook = src.index("run_phased_boot_recovery(self")
    assert hook < src.index("        self._start_spawn_background_watchers()\n")
    assert 'if getattr(self, "_restart_phased", False):' in src[hook - 400:hook]
    # restart_phase and restart_requested are cleared in the boot status write, before any worker reads them
    assert "restart_requested=False, restart_phase=None, restart_deadline_at=None" in src


def test_shutdown_forces_handoff_only_when_phased():
    """The shutdown's park moved into ``restart_phases.park_at_stop`` (run_shutdown's FILE_LINES cap).

    The contract is unchanged: no voice marker, and ``FORCE_HANDOFF`` is written only on the phased
    path — the flag-off shutdown still calls ``park_owned_runs_best_effort(reason)`` bare.
    """
    import inspect
    from gateway import restart_phases, run_shutdown

    src = inspect.getsource(run_shutdown)
    assert "write_resume_intent" not in src
    # run_shutdown delegates the phased branch and keeps the bare call for the flag-off branch.
    assert "from gateway.restart_phases import park_at_stop" in src
    assert "return park_owned_runs_best_effort(reason)\n" in src
    park_src = inspect.getsource(restart_phases.park_at_stop)
    assert "handoff=FORCE_HANDOFF" in park_src
    # Ordered-only extras: the stop's journal line and the foreign-safe park.
    assert 'journal.write("force"' in park_src and "park_all_running" in park_src


def test_count_handoff_missing_reads_interrupted_events(state):
    import sqlite3
    from hermes_cli import boot_recovery as br
    kb_dir = state / "kanban"
    kb_dir.mkdir()
    db = kb_dir / "kanban.db"
    conn = sqlite3.connect(db)
    conn.execute("CREATE TABLE task_events (id INTEGER PRIMARY KEY, task_id TEXT, kind TEXT, payload TEXT, created_at INTEGER)")
    now = int(time.time())
    conn.executemany("INSERT INTO task_events (task_id, kind, payload, created_at) VALUES (?,?,?,?)", [
        ("a", "interrupted", json.dumps({"handoff_missing": True}), now),
        ("b", "interrupted", json.dumps({"parked_before_shutdown": True}), now),
        ("c", "interrupted", json.dumps({"handoff_missing": True}), now - 99999)])
    conn.commit()
    conn.close()
    monkey = pytest.MonkeyPatch()
    monkey.setattr(br, "discover_boards", lambda only="all": [("default", db)])
    try:
        assert rr.count_handoff_missing(now - 3600) == 1
    finally:
        monkey.undo()


@pytest.mark.asyncio
async def test_local_voice_session_is_untouched_by_the_stop_and_by_boot_recovery(tmp_path, monkeypatch):
    """A started LOCAL (voice) turn lost across a restart behaves as before the feature, flag on or off:
    no marker file, row stays ``unknown`` for a human, nothing continued."""
    from gateway.config import GatewayConfig
    from gateway.run import GatewayRunner
    from gateway.session_authority import initialize_session_authority
    from persistence_assembly import close_stores_under, open_persistence, profile_scope
    from tests.gateway.test_session_end_delegations import _local
    from tests.gateway.test_unviewed_completion_notes import _human
    monkeypatch.setattr("hermes_constants.get_default_hermes_root", lambda *a, **k: tmp_path)
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    old_runner, authority, ref, _actor = await _local(tmp_path, monkeypatch)
    old_runner._restart_phased = True
    old_runner._restart_requested = True
    row = _human(authority, ref, "voice-turn", "what is on my calendar")
    assert authority.persistence.admissions.claim(epoch=authority.epoch, session_id=ref.session_id).admission_id == row["admission_id"]
    home = authority.persistence.scope.profile_dir
    close_stores_under(home)
    assert not hasattr(rr, "write_resume_intent") and not hasattr(rr, "settle_resume_intent")
    runner = GatewayRunner(GatewayConfig(sessions_dir=tmp_path / "sessions"))
    runner._restart_phased = True
    persistence = open_persistence(profile_scope(home=home))
    runner._session_db = persistence
    monkeypatch.setattr(GatewayRunner, "persistence", persistence)
    new_authority = await initialize_session_authority(runner, profile_id="default", instance_id="after-restart", persistence=persistence)
    try:
        assert "_restart_settled_local" not in runner.__dict__
        turn = next(r for r in new_authority.persistence.admissions.list(session_id=ref.session_id, pending_only=False)
                    if r.request_id == "voice-turn")
        assert turn.status == "unknown"
        assert not (tmp_path / "state").exists() or not list((tmp_path / "state").glob("*resume*"))
    finally:
        close_stores_under(home)
