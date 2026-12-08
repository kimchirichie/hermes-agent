"""Lane governor: each lane has its own limit, transitions, health, cooldown and sticky stamp."""
from __future__ import annotations

import json
import time
from datetime import datetime, timedelta, timezone, UTC

import pytest

from tests.hermes_cli.test_kanban_group_caps import _mark_running, kbenv

MODEL = "spark-box:deepseek-flash"
AB, CD, CLOUD = f"{MODEL}-ab", f"{MODEL}-cd", "deepseek:deepseek-flash"
URL = "http://router.invalid/spark/inflight"
T0 = datetime(2026, 12, 5, 12, 0, tzinfo=UTC)


def _caps(ab=3, cd=3, cloud=0, extra=None, cooldown=None):
    lanes = {
        AB: {"limit": ab, "absorbs": [MODEL], "health": {"pair": "ab"}},
        CD: cd if isinstance(cd, dict) else {"limit": cd, "health": {"pair": "cd"}},
        CLOUD: {"limit": cloud},
    }
    if isinstance(cd, dict):
        lanes[CD].setdefault("health", {"pair": "cd"})
    lanes.update(extra or {})
    spec = {"model": MODEL, "router_seed": {"url": URL, "model": MODEL}, "lanes": lanes}
    if cooldown:
        spec["cooldown"] = cooldown
    return {"spark": spec}


def _state(ab=(True, 0, 0), cd=(True, 0, 0)):
    return {p: {"healthy": h, "running": r, "waiting": w} for p, (h, r, w) in (("ab", ab), ("cd", cd))}


@pytest.fixture()
def run(kbenv, monkeypatch):
    kb, kbc, kbd = kbenv
    import hermes_cli.kanban_router_seed as rs
    import hermes_cli.kanban_lanes as kl
    import hermes_cli.kanban_lane_routing as klr
    monkeypatch.setattr(kbd, "_profile_default_model", lambda profile: MODEL if profile != "gamma" else "dario:opus")
    klr._rr[0] = 0
    clock = {"v": T0}
    monkeypatch.setattr(kl, "now_utc", lambda: clock["v"])
    state = {"v": _state()}
    monkeypatch.setattr(rs, "read_pair_state", lambda url, **k: state["v"])

    def go(n=1, caps=None, board="default", assignee="alpha", dry=False, **kw):
        with kbc.connect_closing(board=board) as conn:
            ids = [kb.create_task(conn, title=f"t{i}", assignee=assignee, **kw) for i in range(n)]
        return tick(caps, board, dry), ids

    def tick(caps=None, board="default", dry=False):
        with kbc.connect_closing(board=board) as conn:
            return kbd.dispatch_once(conn, spawn_fn=lambda *a, **k: 12345, dry_run=dry, board=board,
                                     group_caps=caps if caps is not None else _caps())

    def stamped(board="default"):
        with kbc.connect_closing(board=board) as conn:
            return {r["id"]: r["model_override"] for r in conn.execute("SELECT id, model_override FROM tasks")}

    def card(task_id, board="default"):
        with kbc.connect_closing(board=board) as conn:
            return dict(conn.execute("SELECT * FROM tasks WHERE id=?", (task_id,)).fetchone())

    def events(task_id, board="default"):
        with kbc.connect_closing(board=board) as conn:
            return [(r["kind"], r["payload"]) for r in conn.execute("SELECT kind, payload FROM task_events WHERE task_id=?", (task_id,))]

    def fail_run(task_id, error, outcome="crashed", ended=None, board="default"):
        with kbc.connect_closing(board=board) as conn:
            with kb.write_txn(conn):
                conn.execute("INSERT INTO task_runs (task_id, status, started_at, ended_at, outcome, error) "
                             "VALUES (?, 'failed', ?, ?, ?, ?)",
                             (task_id, int(time.time()) - 60, ended or int(time.time()), outcome, error))

    for name, fn in dict(tick=tick, stamped=stamped, card=card, events=events, fail_run=fail_run,
                         state=state, clock=clock, kb=kb, kbc=kbc, kl=kl, kbd=kbd, rs=rs, klr=klr).items():
        setattr(go, name, fn)
    return go


def _count(run, ids, alias):
    s = run.stamped()
    return sum(1 for i in ids if s[i] == alias)


def test_cd_fills_to_three_while_ab_is_busy_and_router_total_is_eight(run, monkeypatch):
    monkeypatch.setattr(run.rs, "read_router_count", lambda url, model, **k: 8)
    assert run.rs.group_seeds(_caps()) == {"spark": 0}
    run.state["v"] = _state(ab=(True, 4, 2), cd=(True, 0, 0))
    for _ in range(3):
        res, ids = run(1, model_override=AB)
        _mark_running(run.kb, run.kbc, "default", ids[0])
    res, ids = run(5)
    assert len(res.spawned) == 3 and _count(run, ids, CD) == 3


def test_each_lane_is_judged_on_its_own_limit(run):
    res, ids = run(8, caps=_caps(ab=2, cd=4))
    assert len(res.spawned) == 6 and _count(run, ids, AB) == 2 and _count(run, ids, CD) == 4


def test_lower_engine_load_wins_and_ties_round_robin(run):
    run.state["v"] = _state(ab=(True, 2, 3), cd=(True, 0, 1))
    _res, ids = run(1)
    assert run.stamped()[ids[0]] == CD
    run.state["v"] = _state()
    _res, ids = run(5, caps=_caps(ab=2, cd=2))
    assert sorted(x for x in (run.stamped()[i] for i in ids) if x) == [AB, AB, CD]


def test_limit_zero_stops_new_cards_clears_ready_stamps_not_running(run):
    _res, running = run(1, model_override=CD)
    _mark_running(run.kb, run.kbc, "default", running[0])
    with run.kbc.connect_closing() as conn:
        ready = run.kb.create_task(conn, title="r", assignee="alpha", model_override=CD, provider_override="custom:litellm")
        run.kb.create_task(conn, title="rv", assignee="alpha", model_override=CD, provider_override="custom:litellm")
        with run.kb.write_txn(conn):
            conn.execute("UPDATE tasks SET status='ready' WHERE id=?", (ready,))
    res = run.tick(_caps(cd=0, ab=0))
    s = run.stamped()
    assert s[running[0]] == CD
    assert s[ready] is None and run.card(ready)["provider_override"] is None
    assert res.spawned == []
    ev = [e for e in run.events(ready) if e[0] == "model_override_set"]
    assert ev and json.loads(ev[-1][1])["model"] is None
    n = len(run.events(ready))
    run.tick(_caps(cd=0, ab=0))
    assert len(run.events(ready)) == n


def test_cleared_cards_repick_next_tick_on_an_open_lane(run):
    with run.kbc.connect_closing() as conn:
        t = run.kb.create_task(conn, title="r", assignee="alpha", model_override=CD, provider_override="custom:litellm")
    run.tick(_caps(cd=0))
    assert run.stamped()[t] in (AB,) or run.stamped()[t] is None
    run.tick(_caps(cd=0))
    assert run.stamped()[t] == AB


def test_until_then_and_chain(run):
    until = (T0 + timedelta(hours=1)).isoformat()
    later = (T0 + timedelta(hours=2)).isoformat()
    cd = {"limit": 3, "until": until, "then": {"limit": 1, "until": later, "then": 2}}
    lanes = run.kl.parse_lanes("g", {CD: cd}, {}, T0.timestamp())
    step = lanes[CD].step
    assert step.effective(T0) == 3
    assert step.effective(T0 + timedelta(hours=1)) == 1
    assert step.effective(T0 + timedelta(hours=2)) == 2
    assert run.kl.parse_lanes("g", {CD: {"limit": 3, "until": until}}, {}, 0)[CD].step.effective(T0 + timedelta(hours=1)) == 0
    assert run.kl.parse_lanes("g", {CD: {"limit": 3, "until": until, "then": 2}}, {}, 0)[CD].step.effective(T0 + timedelta(hours=3)) == 2


def test_transition_applies_on_a_later_tick_without_restart(run):
    cd = {"limit": 3, "until": (T0 + timedelta(minutes=30)).isoformat(), "then": 0}
    res, _ids = run(6, caps=_caps(ab=0, cd=cd))
    assert len(res.spawned) == 3
    run.clock["v"] = T0 + timedelta(minutes=31)
    with run.kbc.connect_closing() as conn:
        t = run.kb.create_task(conn, title="late", assignee="alpha", model_override=CD)
    run.tick(_caps(ab=0, cd=cd))
    assert run.stamped()[t] is None


@pytest.mark.parametrize("bad", [{"limit": 3, "until": "tomorrow-ish"}, {"limit": "three"}, {"limit": -1},
                                 {"limit": 3, "until": "2026-12-06 18:00:00"}, {"limit": True}])
def test_bad_value_keeps_last_good(run, bad):
    gstate: dict = {}
    good = run.kl.parse_lanes("g", {CD: {"limit": 2}}, gstate, 1.0)
    assert good[CD].effective(T0) == 2
    kept = run.kl.parse_lanes("g", {CD: bad}, gstate, 2.0)
    assert kept[CD].effective(T0) == 2 and not kept[CD].held


def test_first_ever_bad_value_is_held_and_admits_nothing(run):
    lanes = run.kl.parse_lanes("g", {CD: {"limit": "x"}}, {}, 1.0)
    assert lanes[CD].held and lanes[CD].effective(T0) == 0
    res, ids = run(3, caps=_caps(cd={"limit": "x"}, ab=0))
    assert res.spawned == [] and _count(run, ids, CD) == 0


def test_bad_value_in_a_fresh_process_uses_the_state_file(run):
    caps = _caps(cd=2, ab=0)
    run.tick(caps)
    run.kl._MEM.clear()
    res, ids = run(4, caps=_caps(cd={"limit": "oops"}, ab=0))
    assert len(res.spawned) == 2 and _count(run, ids, CD) == 2


def test_naive_and_date_timestamps_are_rejected(run):
    for raw in ("2026-12-06T18:00:00", datetime(2026, 12, 6, 18), "2026-12-06"):
        with pytest.raises(run.kl.LaneConfigError):
            run.kl.parse_step({"limit": 1, "until": raw})


def test_cloud_takes_cards_only_when_spark_lanes_are_full(run):
    caps = _caps(ab=1, cd=1, cloud=2)
    res, ids = run(5, caps=caps)
    s = run.stamped()
    assert [s[i] for i in ids].count(AB) == 1 and [s[i] for i in ids].count(CD) == 1
    assert [s[i] for i in ids].count(CLOUD) == 2 and len(res.spawned) == 4
    with run.kbc.connect_closing() as conn:
        assert conn.execute("SELECT provider_override FROM tasks WHERE model_override=?", (CLOUD,)).fetchone()[0] == "custom:litellm"


def test_cloud_gets_nothing_while_a_spark_lane_has_room(run):
    res, ids = run(3, caps=_caps(ab=2, cd=2, cloud=5))
    assert _count(run, ids, CLOUD) == 0 and len(res.spawned) == 3


def test_cloud_never_takes_cards_when_a_spark_pair_is_unhealthy_or_router_unreadable(run):
    run.state["v"] = _state(ab=(False, 0, 0), cd=(True, 0, 0))
    res, ids = run(6, caps=_caps(ab=3, cd=1, cloud=5))
    assert _count(run, ids, CLOUD) == 0 and _count(run, ids, CD) == 1
    run.state["v"] = None
    res, ids = run(3, caps=_caps(cloud=5))
    assert res.spawned == [] and _count(run, ids, CLOUD) == 0


def test_cloud_takes_cards_when_both_spark_lanes_are_zero(run):
    res, ids = run(4, caps=_caps(ab=0, cd=0, cloud=3))
    assert _count(run, ids, CLOUD) == 3 and len(res.spawned) == 3


def test_cooldown_after_three_failed_cards_in_ten_minutes(run):
    run.clock["v"] = datetime.now(UTC)
    caps = _caps(ab=0, cd=0, cloud=5)
    res, ids = run(3, caps=caps)
    now = int(time.time())
    for i, t in enumerate(ids):
        run.fail_run(t, "http 503 service unavailable from upstream", ended=now - 120 + i * 30)
    with run.kbc.connect_closing() as conn:
        with run.kb.write_txn(conn):
            conn.execute("UPDATE tasks SET status='ready', claim_lock=NULL WHERE model_override=?", (CLOUD,))
    res, _more = run(2, caps=caps)
    assert res.spawned == []
    assert all(run.stamped()[t] is None for t in ids)
    gstate = next(iter(run.kl._MEM["groups"].values()))
    assert gstate["cooldown"][CLOUD]["until"] > now
    run.tick(caps)
    assert all(run.stamped()[t] is None for t in ids)


def test_cooldown_evidence_survives_a_stamp_clear_and_ends(run, monkeypatch):
    run.clock["v"] = datetime.now(UTC)
    caps = _caps(ab=0, cd=0, cloud=5, cooldown={"minutes": 1})
    _res, ids = run(3, caps=caps)
    now = int(time.time())
    for t in ids:
        run.fail_run(t, "connection refused", ended=now - 300)
    run.tick(caps)
    gstate = next(iter(run.kl._MEM["groups"].values()))
    assert gstate["cooldown"][CLOUD]["until"] <= now - 300 + 60 + 1
    res, _ = run(1, caps=caps)
    assert len(res.spawned) == 1


@pytest.mark.parametrize("outcome,error", [
    ("timed_out", "exceeded max_runtime_seconds timeout"),
    ("crashed", "pid 1 exited with code 1 Worker's last output: 'got HTTP 503 from upstream timeout'"),
    ("crashed", "pid 2 exited with code 1 [owner admission settled failed]"),
    ("interrupted", "worker paused for a gateway restart"),
])
def test_cooldown_ignores_cards_own_faults(run, outcome, error):
    run.clock["v"] = datetime.now(UTC)
    caps = _caps(ab=0, cd=0, cloud=9)
    _res, ids = run(3, caps=caps)
    for t in ids:
        run.fail_run(t, error, outcome=outcome)
    res, _more = run(1, caps=caps)
    assert len(res.spawned) == 1


def test_one_card_retrying_cannot_trip_the_cooldown(run):
    run.clock["v"] = datetime.now(UTC)
    caps = _caps(ab=0, cd=0, cloud=9)
    _res, ids = run(1, caps=caps)
    now = int(time.time())
    for i in range(5):
        run.fail_run(ids[0], "http 502 bad gateway", ended=now - 100 + i)
    res, _ = run(1, caps=caps)
    assert len(res.spawned) == 1


def test_unstamped_combined_cards_count_on_ab(run):
    _res, ids = run(1, model_override=MODEL)
    _mark_running(run.kb, run.kbc, "default", ids[0])
    _res, ids2 = run(6)
    assert _count(run, ids2, AB) == 2 and _count(run, ids2, CD) == 3


def test_default_model_card_without_a_stamp_counts_against_ab(run):
    _res, ids = run(1)
    with run.kbc.connect_closing() as conn:
        conn.execute("UPDATE tasks SET model_override = NULL, status = 'running' WHERE id = ?", (ids[0],))
    _res, ids2 = run(6)
    assert _count(run, ids2, AB) == 2


def test_absent_lane_is_zero(run):
    caps = _caps()
    del caps["spark"]["lanes"][CD]
    res, ids = run(6, caps=caps)
    assert _count(run, ids, CD) == 0 and len(res.spawned) == 3
    with run.kbc.connect_closing() as conn:
        t = run.kb.create_task(conn, title="x", assignee="alpha", model_override=CD)
    run.tick(caps)
    assert run.stamped()[t] == CD  # a lane never configured is not governed; a vanished one is, see next test


def test_a_lane_that_vanishes_from_config_becomes_zero_and_is_cleared(run):
    _res, ids = run(3, caps=_caps(ab=0, cd=3))
    with run.kbc.connect_closing() as conn:
        with run.kb.write_txn(conn):
            conn.execute("UPDATE tasks SET status='ready', claim_lock=NULL WHERE model_override=?", (CD,))
    caps = _caps(ab=3)
    del caps["spark"]["lanes"][CD]
    run.tick(caps)
    assert all(run.stamped()[i] != CD for i in ids)


def test_sticky_stamp_survives_a_retry_while_the_lane_is_open(run):
    _res, ids = run(1)
    first = run.stamped()[ids[0]]
    with run.kbc.connect_closing() as conn:
        with run.kb.write_txn(conn):
            conn.execute("UPDATE tasks SET status='ready', claim_lock=NULL WHERE id=?", (ids[0],))
    run.state["v"] = _state(ab=(True, 9, 9), cd=(True, 9, 9))
    run.tick(_caps(ab=1, cd=1))
    assert run.stamped()[ids[0]] == first


def test_stamped_card_for_an_unhealthy_pair_waits_and_is_not_rerouted(run):
    run.state["v"] = _state(ab=(False, 0, 0))
    res, ids = run(1, model_override=AB)
    assert res.spawned == [] and run.stamped()[ids[0]] == AB


def test_non_member_pinned_to_a_lane_key_is_untouched(run):
    with run.kbc.connect_closing() as conn:
        t = run.kb.create_task(conn, title="o", assignee="gamma", model_override=CLOUD)
    res = run.tick(_caps(cloud=0))
    assert run.stamped()[t] == CLOUD and len(res.spawned) == 1


def test_human_pin_on_the_combined_alias_and_other_models_are_left_alone(run):
    res, ids = run(1, model_override=MODEL)
    assert run.stamped()[ids[0]] == MODEL and len(res.spawned) == 1
    res, ids = run(1, model_override="dario:opus")
    assert run.stamped()[ids[0]] == "dario:opus" and len(res.spawned) == 1


def test_group_without_lanes_is_unchanged(run):
    caps = {"spark": {"model": MODEL, "max": 2}}
    res, _ids = run(4, caps=caps)
    assert len(res.spawned) == 2 and set(run.stamped().values()) == {None}


def test_lane_group_needs_no_max_and_per_pair_is_ignored(run, caplog):
    caps = _caps()
    caps["spark"].update(per_pair=3, max=6)
    groups = run.kbd.normalize_group_caps(caps)
    assert len(groups) == 1 and groups[0].lanes is not None and groups[0].max == 0
    res, ids = run(8, caps=caps)
    assert len(res.spawned) == 6 and _count(run, ids, AB) == 3 and _count(run, ids, CD) == 3


def test_dry_run_stamps_and_clears_nothing(run):
    with run.kbc.connect_closing() as conn:
        t = run.kb.create_task(conn, title="r", assignee="alpha", model_override=CD)
    run.tick(_caps(cd=0), dry=True)
    assert run.stamped()[t] == CD
    res, ids = run(2, dry=True, caps=_caps(cd=0, ab=3))
    assert len(res.spawned) == 2 and all(run.stamped()[i] is None for i in ids)


def test_conditional_stamp_never_overwrites_a_human_edit_or_a_claim(run):
    with run.kbc.connect_closing() as conn:
        t = run.kb.create_task(conn, title="r", assignee="alpha", model_override="dario:opus")
        assert run.kb.set_lane_stamp_if_open(conn, t, AB, "custom:litellm", expect=None) is False
        assert run.kb.set_lane_stamp_if_open(conn, t, None, None, expect=CD) is False
        assert run.kb.set_lane_stamp_if_open(conn, t, None, None, expect="dario:opus") is True
        assert run.kb.set_lane_stamp_if_open(conn, t, None, None, expect="dario:opus") is False
    _mark_running(run.kb, run.kbc, "default", t)
    with run.kbc.connect_closing() as conn:
        assert run.kb.set_lane_stamp_if_open(conn, t, AB, "custom:litellm", expect=None) is False


def test_validator_refuses_a_lane_missing_from_the_router_allowlist(run, monkeypatch):
    run.klr._ROUTER_CACHE.clear()
    monkeypatch.setenv(run.klr.DEFAULT_KEY_ENV, "x")
    body = json.dumps({"data": [{"id": AB}, {"id": CLOUD}]}).encode()

    class R:
        def __enter__(self): return self
        def __exit__(self, *a): return False
        def read(self): return body
    monkeypatch.setattr(run.klr.urllib.request, "urlopen", lambda *a, **k: R())
    assert run.klr.router_lacks_models(URL, run.klr.DEFAULT_KEY_ENV, [AB, CD, CLOUD]) == {CD: "router does not serve this model"}
    _res, ids = run(4, caps=_caps(ab=1, cd=3))
    assert _count(run, ids, CD) == 0 and _count(run, ids, AB) == 1


@pytest.mark.parametrize("failure", ["no key", "outage", "empty"])
def test_validator_skips_when_the_router_cannot_answer(run, monkeypatch, failure):
    run.klr._ROUTER_CACHE.clear()
    if failure == "no key":
        monkeypatch.delenv(run.klr.DEFAULT_KEY_ENV, raising=False)
    else:
        monkeypatch.setenv(run.klr.DEFAULT_KEY_ENV, "x")
        def boom(*a, **k): raise OSError("down")
        class R:
            def __enter__(self): return self
            def __exit__(self, *a): return False
            def read(self): return b'{"data": []}'
        monkeypatch.setattr(run.klr.urllib.request, "urlopen", boom if failure == "outage" else (lambda *a, **k: R()))
    assert run.klr.router_lacks_models(URL, run.klr.DEFAULT_KEY_ENV, [AB, CD]) == {}


def test_validator_refuses_a_lane_missing_from_the_profiles_model_table(run, monkeypatch):
    monkeypatch.setattr(run.klr, "profile_lacks_model", lambda profile, model, cache: model == CD)
    _res, ids = run(4, caps=_caps(ab=1, cd=3, cloud=0))
    assert _count(run, ids, CD) == 0 and _count(run, ids, AB) == 1


def test_profile_table_check_reads_custom_providers(run, tmp_path, monkeypatch):
    import hermes_cli.config as cfgmod
    cfg = {"custom_providers": [{"name": "l", "models": {AB: {}, CLOUD: {}}}]}
    monkeypatch.setattr(cfgmod, "read_user_config_raw", lambda path: cfg)
    cache: dict = {}
    assert run.klr.profile_lacks_model("worker", CD, cache=cache) is True
    assert run.klr.profile_lacks_model("worker", AB, cache=cache) is False
    cfg_none = {}
    monkeypatch.setattr(cfgmod, "read_user_config_raw", lambda path: cfg_none)
    assert run.klr.profile_lacks_model("other", CD, cache={}) is False


def test_report_lines_show_limit_effective_cooldown_and_cards(run):
    run.tick(_caps(cd={"limit": 3, "until": (T0 + timedelta(hours=1)).isoformat(), "then": 0}))
    lines = run.kl and [l for l in run.klr.LaneRouting.report_lines(
        run.klr.LaneRouting.build("spark", MODEL, run.kl.parse_lanes("spark", _caps()["spark"]["lanes"], {}, 0), T0,
                                  pairs=_state(), cooling={}, refused={}, held_ages={}), T0)]
    assert any(CD in l and "limit 3" in l and "effective 3" in l for l in lines)


def test_state_file_survives_concurrent_writers(run, tmp_path):
    import multiprocessing as mp
    path = run.kl.state_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    ctx = mp.get_context("fork")

    def worker(tag):
        import hermes_cli.kanban_lanes as kl
        for i in range(10):
            with kl.state_txn() as st:
                st.setdefault("k", {})[f"{tag}{i}"] = i
    procs = [ctx.Process(target=worker, args=(t,)) for t in "ab"]
    [p.start() for p in procs]
    [p.join() for p in procs]
    assert len(json.loads(path.read_text())["k"]) == 20


def test_corrupt_state_file_is_quarantined_and_does_not_fail_the_tick(run):
    path = run.kl.state_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("{not json")
    res, _ids = run(2)
    assert len(res.spawned) == 2
    assert path.with_name(path.name + ".corrupt").exists()


def test_router_seed_is_zero_for_lane_groups_and_never_reads_the_total(monkeypatch, run):
    monkeypatch.setattr(run.rs, "read_router_count", lambda *a, **k: (_ for _ in ()).throw(AssertionError("read")))
    assert run.rs.group_seeds(_caps()) == {"spark": 0}


@pytest.mark.parametrize("body,expect", [
    ({"pairs": {"ab": {"healthy": True, "running": 1, "waiting": 2}, "cd": {"healthy": False, "running": None, "waiting": None}}},
     {"ab": {"healthy": True, "running": 1, "waiting": 2}, "cd": {"healthy": False, "running": 0, "waiting": 0}}),
    ({"pairs": {"ab": {"healthy": True, "running": None, "waiting": 0}, "zz": {"healthy": True, "running": 0, "waiting": 0}}},
     {"ab": {"healthy": False, "running": 0, "waiting": 0}, "zz": {"healthy": True, "running": 0, "waiting": 0}}),
    ({"nope": 1}, None),
])
def test_read_pair_state(monkeypatch, run, body, expect):
    import io
    payload = dict(body, ts=time.time())
    monkeypatch.undo()
    from hermes_cli import kanban_router_seed as rs
    monkeypatch.setattr(rs.urllib.request, "urlopen", lambda *a, **k: io.BytesIO(json.dumps(payload).encode()))
    assert rs.read_pair_state(URL) == expect


def test_stale_pair_state_is_unreadable(monkeypatch, run):
    import io
    monkeypatch.undo()
    from hermes_cli import kanban_router_seed as rs
    monkeypatch.setattr(rs.urllib.request, "urlopen",
                        lambda *a, **k: io.BytesIO(json.dumps({"pairs": {}, "ts": time.time() - 999}).encode()))
    assert rs.read_pair_state(URL) is None
