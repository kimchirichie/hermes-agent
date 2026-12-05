"""Per-pair routing: the governor stamps each Spark card with one pair's alias and caps each pair."""
from __future__ import annotations

import time

import pytest

from hermes_cli import kanban_router_seed as rs
from tests.hermes_cli.test_kanban_group_caps import _mark_running, kbenv

MODEL = "spark-box:deepseek-flash"
AB, CD = f"{MODEL}-ab", f"{MODEL}-cd"
URL = "http://router.invalid/spark/inflight"


def _caps(per_pair=3, mx=6):
    spec = {"model": MODEL, "max": mx, "router_seed": {"url": URL, "model": MODEL}}
    if per_pair is not None:
        spec["per_pair"] = per_pair
    return {"spark": spec}


def _state(ab=(True, 0, 0), cd=(True, 0, 0)):
    return {p: {"healthy": h, "running": r, "waiting": w} for p, (h, r, w) in (("ab", ab), ("cd", cd))}


@pytest.fixture()
def run(kbenv, monkeypatch):
    kb, kbc, kbd = kbenv
    import hermes_cli.kanban_router_seed as fresh_rs
    monkeypatch.setattr(kbd, "_profile_default_model", lambda profile: MODEL)
    kbd._pair_rr[0] = 0
    state = {"v": _state()}
    monkeypatch.setattr(fresh_rs, "read_pair_state", lambda url, **k: state["v"])

    def go(n=1, caps=None, board="default", assignee="alpha", dry=False, **kw):
        with kbc.connect_closing(board=board) as conn:
            ids = [kb.create_task(conn, title=f"t{i}", assignee=assignee, **kw) for i in range(n)]
        with kbc.connect_closing(board=board) as conn:
            res = kbd.dispatch_once(conn, spawn_fn=lambda *a, **k: 12345, dry_run=dry, board=board,
                                    group_caps=caps if caps is not None else _caps())
        return res, ids

    def stamped(board="default"):
        with kbc.connect_closing(board=board) as conn:
            return {r["id"]: r["model_override"] for r in conn.execute("SELECT id, model_override FROM tasks")}

    go.state, go.stamped, go.kb, go.kbc = state, stamped, kb, kbc
    return go


def test_picks_the_pair_with_the_lower_queue(run):
    run.state["v"] = _state(ab=(True, 2, 3), cd=(True, 0, 1))
    res, ids = run(1)
    assert run.stamped()[ids[0]] == CD and len(res.spawned) == 1
    run.state["v"] = _state(ab=(True, 0, 0), cd=(True, 4, 2))
    res, ids = run(1)
    assert run.stamped()[ids[0]] == AB


def test_tie_round_robins(run):
    _res, ids = run(4, caps=_caps(per_pair=3))
    got = [run.stamped()[i] for i in ids]
    assert sorted(got) == [AB, AB, CD, CD]


def test_one_pair_down_sends_everything_to_the_other(run):
    run.state["v"] = _state(ab=(False, 0, 0))
    _res, ids = run(3)
    assert {run.stamped()[i] for i in ids} == {CD}


def test_both_down_spawns_nothing_and_stamps_nothing(run):
    run.state["v"] = _state(ab=(False, 0, 0), cd=(False, 0, 0))
    res, _ids = run(2)
    assert res.spawned == [] and set(run.stamped().values()) == {None}


def test_unreadable_router_spawns_nothing(run):
    run.state["v"] = None
    res, _ids = run(2)
    assert res.spawned == []


def test_per_pair_cap_holds_while_total_is_six(run):
    run.state["v"] = _state(ab=(True, 0, 0), cd=(False, 0, 0))
    res, _ids = run(5)
    assert len(res.spawned) == 3 and list(run.stamped().values()).count(AB) == 3
    run.state["v"] = _state()
    for t, _w, _ws in res.spawned:
        _mark_running(run.kb, run.kbc, "default", t)
    res, _ids = run(5)
    assert len(res.spawned) == 3 and list(run.stamped().values()).count(CD) == 3


def test_stamped_card_is_respected_and_counted_against_its_pair(run):
    res, ids = run(1, model_override=AB)
    assert run.stamped()[ids[0]] == AB and len(res.spawned) == 1
    _mark_running(run.kb, run.kbc, "default", ids[0])
    res, ids2 = run(5, caps=_caps(per_pair=3))
    stamps = [run.stamped()[i] for i in ids2]
    assert stamps.count(AB) == 2 and stamps.count(CD) == 3


def test_stamped_card_for_a_down_pair_waits_and_is_not_rerouted(run):
    run.state["v"] = _state(ab=(False, 0, 0))
    res, ids = run(1, model_override=AB)
    assert res.spawned == [] and run.stamped()[ids[0]] == AB


def test_a_human_stamp_on_the_combined_alias_is_left_alone(run):
    res, ids = run(1, model_override=MODEL)
    assert run.stamped()[ids[0]] == MODEL and len(res.spawned) == 1


def test_other_models_and_profiles_are_untouched(run):
    res, ids = run(1, model_override="dario:opus")
    assert run.stamped()[ids[0]] == "dario:opus" and len(res.spawned) == 1


@pytest.mark.parametrize("caps", [_caps(per_pair=None), _caps(per_pair=0), _caps(per_pair=False)])
def test_off_by_default_is_a_noop(run, caps):
    run.state["v"] = None
    res, _ids = run(2, caps=caps)
    assert len(res.spawned) == 2 and set(run.stamped().values()) == {None}


def test_a_stamp_survives_a_respawn(run):
    _res, ids = run(1)
    first = run.stamped()[ids[0]]
    with run.kbc.connect_closing() as conn:
        with run.kb.write_txn(conn):
            conn.execute("UPDATE tasks SET status='ready', claim_lock=NULL WHERE id=?", (ids[0],))
    run.state["v"] = _state(ab=(True, 9, 9), cd=(True, 9, 9))
    run(0)
    assert run.stamped()[ids[0]] == first


def test_pair_cards_count_toward_the_group_total(run):
    res, _ids = run(8, caps=_caps(per_pair=4, mx=6))
    assert len(res.spawned) == 6


def test_dry_run_stamps_nothing(run):
    res, _ids = run(2, dry=True)
    assert len(res.spawned) == 2 and set(run.stamped().values()) == {None}


def test_router_seed_sums_pair_aliases(monkeypatch):
    import json, io
    body = {"in_flight": 5, "groups": {MODEL: 1, AB: 2, CD: 2}, "ts": time.time()}
    monkeypatch.setattr(rs.urllib.request, "urlopen", lambda *a, **k: io.BytesIO(json.dumps(body).encode()))
    assert rs.read_router_count(URL, MODEL) == 5


@pytest.mark.parametrize("body,expect", [
    ({"pairs": {"ab": {"healthy": True, "running": 1, "waiting": 2}, "cd": {"healthy": False, "running": None, "waiting": None}}},
     {"ab": {"healthy": True, "running": 1, "waiting": 2}, "cd": {"healthy": False, "running": 0, "waiting": 0}}),
    ({"pairs": {"ab": {"healthy": True, "running": None, "waiting": 0}, "cd": {"healthy": True, "running": 0, "waiting": 0}}},
     {"ab": {"healthy": False, "running": 0, "waiting": 0}, "cd": {"healthy": True, "running": 0, "waiting": 0}}),
    ({"nope": 1}, None),
])
def test_read_pair_state(monkeypatch, body, expect):
    import json, io
    payload = dict(body, ts=time.time())
    monkeypatch.setattr(rs.urllib.request, "urlopen", lambda *a, **k: io.BytesIO(json.dumps(payload).encode()))
    assert rs.read_pair_state(URL) == expect


def test_stale_pair_state_is_unreadable(monkeypatch):
    import json, io
    payload = {"pairs": {}, "ts": time.time() - 999}
    monkeypatch.setattr(rs.urllib.request, "urlopen", lambda *a, **k: io.BytesIO(json.dumps(payload).encode()))
    assert rs.read_pair_state(URL) is None


def test_per_pair_needs_a_model_and_router_url(kbenv):
    kbd = kbenv[2]
    assert kbd.normalize_group_caps({"s": {"profiles": ["a"], "max": 3, "per_pair": 2}})[0].per_pair == 0
    assert kbd.normalize_group_caps({"s": {"model": "m", "max": 3, "per_pair": 2}})[0].per_pair == 0
    g = kbd.normalize_group_caps(_caps())[0]
    assert (g.per_pair, g.max) == (3, 6)


def test_stamp_carries_the_litellm_provider(run):
    _res, ids = run(1)
    with run.kbc.connect_closing() as conn:
        row = conn.execute("SELECT model_override, provider_override FROM tasks WHERE id=?", (ids[0],)).fetchone()
    assert row["model_override"] in (AB, CD) and row["provider_override"] == "custom:litellm"


def test_running_pair_cards_count_in_the_group_total(run):
    for alias in (AB, AB, AB, CD, CD, CD):
        res, ids = run(1, model_override=alias, caps=_caps(per_pair=3))
        _mark_running(run.kb, run.kbc, "default", ids[0])
    res, ids = run(2, caps=_caps(per_pair=4))
    assert res.spawned == []


def test_unstamped_combined_card_uses_one_of_abs_slots(run):
    _res, ids = run(1, model_override=MODEL)
    _mark_running(run.kb, run.kbc, "default", ids[0])
    _res, ids2 = run(6)
    stamps = [run.stamped()[i] for i in ids2]
    assert stamps.count(AB) == 2 and stamps.count(CD) == 3


def test_default_model_card_without_a_stamp_counts_against_ab(run):
    _res, ids = run(1)
    with run.kbc.connect_closing() as conn:
        conn.execute("UPDATE tasks SET model_override = NULL, status = 'running' WHERE id = ?", (ids[0],))
    _res, ids2 = run(6)
    stamps = [run.stamped()[i] for i in ids2]
    assert stamps.count(AB) == 2 and stamps.count(CD) == 3


def test_cd_fills_to_three_when_router_total_is_high(run, monkeypatch):
    monkeypatch.setattr(rs, "read_router_count", lambda url, model, **k: 8)
    seed = rs.group_seeds(_caps())
    assert seed == {"spark": 0}
    run.state["v"] = _state(ab=(False, 0, 0))
    res, ids = run(5)
    assert len(res.spawned) == 3 and [run.stamped()[i] for i in ids].count(CD) == 3


def test_unreadable_router_still_seeds_a_per_pair_group_full(monkeypatch):
    monkeypatch.setattr(rs, "read_router_count", lambda url, model, **k: None)
    assert rs.group_seeds(_caps()) == {"spark": 6}


def test_no_per_pair_keeps_the_router_total(monkeypatch):
    monkeypatch.setattr(rs, "read_router_count", lambda url, model, **k: 5)
    assert rs.group_seeds(_caps(per_pair=None)) == {"spark": 5}
