"""Unit tests for ephemeral Spark tool-boundary preemption (hermes_cli/spark_preemption.py)."""
from __future__ import annotations

import os
import threading
import time
from types import SimpleNamespace

from hermes_cli import spark_preemption as sp


def test_compute_yielding_tasks_picks_lowest_priority_then_newest():
    now = 1000.0
    state = {
        "version": 1,
        "demand": {
            "d1": {"tier": 0, "pid": os.getpid(), "created_at": now, "expires_at": now + 60},
        },
        "workers": {
            f"t_{i}": {
                "priority": prio,
                "pid": os.getpid(),
                "started_at": start,
                "updated_at": now,
                "yielding": False,
            }
            for i, (prio, start) in enumerate([
                (5, 100.0),
                (5, 200.0),
                (3, 150.0),
                (1, 100.0),
                (1, 300.0),  # lowest priority AND newest -> victim #1
                (8, 120.0),
                (2, 180.0),
                (4, 190.0),
            ])
        },
    }
    # 8 workers + 1 Tier 0 demand - 8 slots = 1 victim -> t_4 (prio=1, started=300)
    victims = sp.compute_yielding_tasks(state, now=now, healthy_pairs=2, pair_capacity=4, pid_alive_fn=lambda _: True)
    assert victims == {"t_4"}

    # Add a 2nd Tier 1 demand -> 2 victims: t_4 (prio=1, 300) and t_3 (prio=1, 100)
    state["demand"]["d2"] = {"tier": 1, "pid": os.getpid(), "created_at": now, "expires_at": now + 60}
    victims2 = sp.compute_yielding_tasks(state, now=now, healthy_pairs=2, pair_capacity=4, pid_alive_fn=lambda _: True)
    assert victims2 == {"t_4", "t_3"}


def test_compute_yielding_tasks_zero_yield_when_free_slot_exists():
    now = 1000.0
    state = {
        "version": 1,
        "demand": {"d1": {"tier": 0, "pid": os.getpid(), "created_at": now, "expires_at": now + 60}},
        "workers": {
            f"t_{i}": {"priority": 0, "pid": os.getpid(), "started_at": float(i), "updated_at": now}
            for i in range(7)  # 7 workers + 1 chat = 8 <= 8 slots -> 0 yields needed!
        },
    }
    assert sp.compute_yielding_tasks(state, now=now, healthy_pairs=2, pair_capacity=4, pid_alive_fn=lambda _: True) == set()


def test_prune_removes_expired_and_dead_pid_leases():
    now = 1000.0
    state = {
        "version": 1,
        "demand": {
            "expired": {"tier": 0, "pid": 100, "expires_at": now - 1},
            "dead": {"tier": 0, "pid": 999999, "expires_at": now + 60},
        },
        "workers": {
            f"t_{i}": {"priority": 0, "pid": 100, "started_at": float(i), "updated_at": now}
            for i in range(8)
        },
    }
    victims = sp.compute_yielding_tasks(
        state, now=now, healthy_pairs=2, pair_capacity=4, pid_alive_fn=lambda p: p == 100
    )
    assert victims == set()


def test_wait_if_yielding_resumes_immediately_when_demand_clears(tmp_path, monkeypatch):
    state_file = tmp_path / "preemption-state.json"
    monkeypatch.setenv("HERMES_SPARK_PREEMPTION", "1")
    monkeypatch.setattr("agent.kanban_restart_pause.pause_requested", lambda agent=None: False)

    # Fill 8 workers so t_low (prio -5) is selected when Tier 0 demand arrives.
    for i in range(7):
        sp.register_worker(f"t_hi_{i}", board="personal", pair="ab", priority=5, path=state_file)
    sp.register_worker("t_low", board="personal", pair="cd", priority=-5, path=state_file)
    lease = sp.register_demand(0, "telegram:rick", path=state_file)

    agent = SimpleNamespace(model="spark-box:deepseek-flash-cd", _interrupt_requested=False)

    def release_soon():
        time.sleep(0.15)
        sp.release_demand(lease, path=state_file)

    t = threading.Thread(target=release_soon, daemon=True)
    t.start()
    outcome = sp.wait_if_yielding(agent, "t_low", poll_interval=0.03, path=state_file, use_router=False)
    t.join(timeout=2.0)

    assert outcome == "continue"
    assert getattr(agent, "_spark_paused_seconds", 0.0) >= 0.1
    assert not sp.should_yield("t_low", path=state_file, use_router=False)


def test_wait_if_yielding_honors_restart_pause_over_preemption(tmp_path, monkeypatch):
    state_file = tmp_path / "preemption-state.json"
    monkeypatch.setenv("HERMES_SPARK_PREEMPTION", "1")
    flag = {"restart": False}
    monkeypatch.setattr("agent.kanban_restart_pause.pause_requested", lambda agent=None: flag["restart"])

    for i in range(7):
        sp.register_worker(f"t_hi_{i}", board="personal", pair="ab", priority=5, path=state_file)
    sp.register_worker("t_low", board="personal", pair="ab", priority=0, path=state_file)
    sp.register_demand(0, "desktop:rick", path=state_file)

    agent = SimpleNamespace(model="spark-box:deepseek-flash-ab", _interrupt_requested=False)

    def fire_restart():
        time.sleep(0.1)
        flag["restart"] = True

    t = threading.Thread(target=fire_restart, daemon=True)
    t.start()
    outcome = sp.wait_if_yielding(agent, "t_low", poll_interval=0.03, path=state_file, use_router=False)
    t.join(timeout=2.0)

    assert outcome == "restart_pause"


def test_resolve_priority_tier_and_turn_lease(tmp_path, monkeypatch):
    state_file = tmp_path / "preemption-state.json"
    monkeypatch.delenv("HERMES_KANBAN_TASK", raising=False)
    monkeypatch.delenv("HERMES_CRON_JOB_ID", raising=False)

    chat_agent = SimpleNamespace(model="spark-box:deepseek-flash", platform="telegram", session_id="s1")
    cron_agent = SimpleNamespace(model="spark-box:deepseek-flash", platform="cron", session_id="c1")
    assert sp.resolve_priority_tier(chat_agent) == 0
    assert sp.resolve_priority_tier(cron_agent) == 1

    with sp.spark_turn_lease(chat_agent, path=state_file):
        with sp._state_txn(write=False, path=state_file) as st:
            assert len(st["demand"]) == 1
    with sp._state_txn(write=False, path=state_file) as st:
        assert len(st["demand"]) == 0

    monkeypatch.setenv("HERMES_KANBAN_TASK", "t_abc")
    monkeypatch.setenv("HERMES_KANBAN_PRIORITY", "3")
    kb_agent = SimpleNamespace(model="spark-box:deepseek-flash-ab", platform="cli", session_id="k1")
    assert sp.resolve_priority_tier(kb_agent) == 2
    with sp.spark_turn_lease(kb_agent, path=state_file):
        with sp._state_txn(write=False, path=state_file) as st:
            assert "t_abc" in st["workers"]
            assert st["workers"]["t_abc"]["priority"] == 3
    with sp._state_txn(write=False, path=state_file) as st:
        assert "t_abc" not in st["workers"]


def test_pair_hold_yields_only_target_pair_and_respects_ttl(tmp_path):
    state_file = tmp_path / "preemption-state.json"
    sp.register_worker("t_ab1", board="ms", pair="ab", priority=9, path=state_file)
    sp.register_worker("t_cd1", board="personal", pair="cd", priority=9, path=state_file)
    sp.register_worker("t_cd2", board="ms", pair="cd", priority=-5, path=state_file)

    sp.set_pair_hold("cd", reason="recipe v1.4 upgrade", ttl=600, prev_limits={"spark-box:deepseek-flash-cd": 4}, path=state_file)
    assert sp.should_yield("t_cd1", path=state_file, use_router=False) is True
    assert sp.should_yield("t_cd2", path=state_file, use_router=False) is True
    assert sp.should_yield("t_ab1", path=state_file, use_router=False) is False

    # Expired hold auto-prunes and stops yielding
    with sp._state_txn(write=False, path=state_file) as st:
        victims_future = sp.compute_yielding_tasks(st, now=time.time() + 700, pid_alive_fn=lambda _: True)
        assert victims_future == set()

    removed = sp.release_pair_hold("cd", path=state_file)
    assert removed["cd"]["prev_limits"] == {"spark-box:deepseek-flash-cd": 4}
    assert sp.should_yield("t_cd1", path=state_file, use_router=False) is False
    assert sp.should_yield("t_cd2", path=state_file, use_router=False) is False


def test_pair_hold_all_pauses_and_resumes_in_place(tmp_path, monkeypatch):
    state_file = tmp_path / "preemption-state.json"
    monkeypatch.setenv("HERMES_SPARK_PREEMPTION", "1")
    monkeypatch.setattr("agent.kanban_restart_pause.pause_requested", lambda agent=None: False)

    sp.register_worker("t_ab_hi", board="ms", pair="ab", priority=10, path=state_file)
    sp.set_pair_hold("all", reason="rolling cluster ops", ttl=300, path=state_file)

    agent = SimpleNamespace(model="spark-box:deepseek-flash-ab", _interrupt_requested=False)

    def release_later():
        time.sleep(0.15)
        sp.release_pair_hold("all", path=state_file)

    t = threading.Thread(target=release_later, daemon=True)
    t.start()
    outcome = sp.wait_if_yielding(agent, "t_ab_hi", poll_interval=0.03, path=state_file, use_router=False)
    t.join(timeout=2.0)

    assert outcome == "continue"
    assert getattr(agent, "_spark_paused_seconds", 0.0) >= 0.1
    assert sp.active_holds(path=state_file) == {}


def test_pair_hold_shrinks_budget_for_tier0_on_surviving_pair():
    now = 1000.0
    state = {
        "version": 1,
        "holds": {"cd": {"pair": "cd", "reason": "upgrade", "created_at": now, "expires_at": now + 600}},
        "demand": {"d1": {"tier": 0, "pid": 1, "created_at": now, "expires_at": now + 60}},
        "workers": {
            "t_cd1": {"pair": "cd", "priority": 10, "pid": 1, "started_at": 10.0, "updated_at": now},
            "t_ab1": {"pair": "ab", "priority": 5, "pid": 1, "started_at": 10.0, "updated_at": now},
            "t_ab2": {"pair": "ab", "priority": 5, "pid": 1, "started_at": 20.0, "updated_at": now},
            "t_ab3": {"pair": "ab", "priority": 5, "pid": 1, "started_at": 30.0, "updated_at": now},
            "t_ab4": {"pair": "ab", "priority": 1, "pid": 1, "started_at": 40.0, "updated_at": now},
        },
    }
    # cd is held (t_cd1 yields), leaving 1 effective pair (4 slots) for 4 ab workers + 1 chat -> t_ab4 also yields!
    victims = sp.compute_yielding_tasks(state, now=now, healthy_pairs=2, pair_capacity=4, pid_alive_fn=lambda _: True)
    assert victims == {"t_cd1", "t_ab4"}
