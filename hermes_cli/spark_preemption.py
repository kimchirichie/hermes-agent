"""Ephemeral tool-boundary preemption for Spark Kanban workers.

Spec: /Volumes/Projects/ricks-policies/specs/spark-priority-preemption/SPEC.md

Design invariants:
  1. Never cancel an in-flight model call or running tool call.
  2. Pause only at the clean iteration boundary (``agent/turn_iteration_prep.py::begin_iteration``),
     after tool calls finish and persist and right before the next provider call.
  3. Ephemeral only: once dispatched, a Kanban card sees its run through. Preemption pauses the
     lowest-priority Kanban worker(s) in-place only while Tier 0 (interactive chat) or Tier 1
     (model-calling cron) demand needs a Spark slot; the exact same worker resumes immediately
     once Tier 0/1 clears.
  4. Phased gateway restarts (``agent/kanban_restart_pause.py``) and explicit user interrupts
     always outrank preemption.
  5. Fail-safe: any lock, filesystem, or network error degrades to no-op (never breaks a turn).
"""
from __future__ import annotations

import contextlib
import json
import logging
import os
import sqlite3
import time
import urllib.request
import uuid
from pathlib import Path
from typing import Any, Callable, Mapping, Optional

logger = logging.getLogger(__name__)

SPARK_MODEL_PREFIX = "spark-box:deepseek-flash"
PAIR_CAPACITY = 4
DEMAND_TTL_SECONDS = 300.0
WORKER_TTL_SECONDS = 14400.0
LOCK_WAIT_SECONDS = 2.0
ROUTER_POLL_TTL_SECONDS = 2.0
HEARTBEAT_EVERY_SECONDS = 15.0
DEFAULT_INFLIGHT_URL = "http://100.94.85.47:6710/spark/inflight"

_ROUTER_CACHE: dict[str, Any] = {"ts": 0.0, "healthy_pairs": 2, "external_demand": 0}


def preemption_enabled() -> bool:
    return os.environ.get("HERMES_SPARK_PREEMPTION", "1").strip().lower() not in ("0", "false", "off", "no")


def is_spark_model(model: Any) -> bool:
    return isinstance(model, str) and model.strip().startswith(SPARK_MODEL_PREFIX)


def pair_for_model(model: Any) -> Optional[str]:
    if not isinstance(model, str):
        return None
    m = model.strip()
    if m.endswith("-ab"):
        return "ab"
    if m.endswith("-cd"):
        return "cd"
    return None


def resolve_priority_tier(agent: Any) -> int:
    """0 = interactive session, 1 = model-calling cron, 2 = kanban worker."""
    if os.environ.get("HERMES_KANBAN_TASK"):
        return 2
    platform = str(getattr(agent, "platform", "") or "").strip().lower()
    if platform == "cron" or os.environ.get("HERMES_CRON_JOB_ID"):
        return 1
    return 0


def state_path() -> Path:
    override = os.environ.get("HERMES_SPARK_PREEMPTION_STATE")
    if override:
        return Path(override)
    from hermes_constants import get_default_hermes_root
    return get_default_hermes_root() / "kanban" / "preemption-state.json"


def _pid_alive(pid: Any) -> bool:
    if not isinstance(pid, int) or pid <= 0:
        return False
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False


def _empty_state() -> dict[str, Any]:
    return {"version": 1, "demand": {}, "workers": {}, "updated_at": 0.0}


def _prune_state(state: dict[str, Any], now: float, *, pid_alive_fn: Callable[[Any], bool] = _pid_alive) -> dict[str, Any]:
    demand = state.get("demand")
    if not isinstance(demand, dict):
        demand = {}
    live_demand = {}
    for lid, rec in demand.items():
        if not isinstance(rec, dict):
            continue
        exp = float(rec.get("expires_at") or 0.0)
        if exp <= now:
            continue
        pid = rec.get("pid")
        if pid is not None and not pid_alive_fn(pid):
            continue
        live_demand[lid] = rec

    workers = state.get("workers")
    if not isinstance(workers, dict):
        workers = {}
    live_workers = {}
    for tid, rec in workers.items():
        if not isinstance(rec, dict):
            continue
        upd = float(rec.get("updated_at") or rec.get("started_at") or 0.0)
        if now - upd > WORKER_TTL_SECONDS:
            continue
        pid = rec.get("pid")
        if pid is not None and not pid_alive_fn(pid):
            continue
        live_workers[tid] = rec

    return {"version": 1, "demand": live_demand, "workers": live_workers, "updated_at": now}


@contextlib.contextmanager
def _state_txn(*, write: bool = True, path: Optional[Path] = None):
    """Load (and optionally atomically save) preemption-state.json under an flock."""
    target = path or state_path()
    lock_f = None
    try:
        import fcntl
        target.parent.mkdir(parents=True, exist_ok=True)
        lock_f = open(str(target) + ".lock", "a+", encoding="utf-8")
        deadline = time.monotonic() + LOCK_WAIT_SECONDS
        mode = fcntl.LOCK_EX if write else fcntl.LOCK_SH
        while True:
            try:
                fcntl.flock(lock_f, mode | fcntl.LOCK_NB)
                break
            except OSError:
                if time.monotonic() > deadline:
                    raise TimeoutError("spark preemption lock busy")
                time.sleep(0.03)
    except Exception as exc:
        logger.debug("spark_preemption: lock unavailable (%s); skipping", exc)
        if lock_f is not None:
            lock_f.close()
        yield None
        return

    try:
        state = _empty_state()
        if target.exists():
            try:
                loaded = json.loads(target.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    state = loaded
            except Exception:
                state = _empty_state()
        state = _prune_state(state, time.time())
        yield state
        if write:
            state["updated_at"] = time.time()
            tmp = target.with_name(f"{target.name}.{os.getpid()}.{uuid.uuid4().hex[:8]}.tmp")
            tmp.write_text(json.dumps(state, sort_keys=True), encoding="utf-8")
            os.replace(tmp, target)
    except Exception as exc:
        logger.debug("spark_preemption: state txn error (%s)", exc)
    finally:
        try:
            import fcntl
            fcntl.flock(lock_f, fcntl.LOCK_UN)
        except Exception:
            pass
        lock_f.close()


def _poll_router_signal(*, now: Optional[float] = None) -> tuple[int, int]:
    """Return ``(healthy_pairs, external_tier01_waiting)`` from ``GET /spark/inflight``, cached."""
    ts = time.monotonic() if now is None else now
    if ts - _ROUTER_CACHE["ts"] < ROUTER_POLL_TTL_SECONDS:
        return int(_ROUTER_CACHE["healthy_pairs"]), int(_ROUTER_CACHE["external_demand"])

    url = os.environ.get("HERMES_SPARK_INFLIGHT_URL", DEFAULT_INFLIGHT_URL).strip()
    healthy = int(_ROUTER_CACHE["healthy_pairs"])
    ext_wait = 0
    if url:
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "hermes-spark-preemption/1.0"})
            with urllib.request.urlopen(req, timeout=1.5) as resp:
                body = json.loads(resp.read().decode("utf-8"))
            pairs = body.get("pairs")
            if isinstance(pairs, Mapping):
                h = sum(1 for k, v in pairs.items() if k != "combined" and isinstance(v, Mapping) and v.get("healthy"))
                if h > 0:
                    healthy = h
            wbt = body.get("waiting_by_tier")
            if isinstance(wbt, Mapping):
                ext_wait = int(wbt.get("0", 0) or 0) + int(wbt.get("1", 0) or 0)
        except Exception:
            pass
    _ROUTER_CACHE.update(ts=ts, healthy_pairs=healthy, external_demand=ext_wait)
    return healthy, ext_wait


def compute_yielding_tasks(
    state: Mapping[str, Any],
    *,
    now: Optional[float] = None,
    external_demand: int = 0,
    healthy_pairs: int = 2,
    pair_capacity: int = PAIR_CAPACITY,
    pid_alive_fn: Callable[[Any], bool] = _pid_alive,
) -> set[str]:
    """Pure victim-selection rule for ephemeral Tier 0/1 preemption over Tier 2 Kanban workers.

    Only yields when ``tier01_demand > 0`` AND ``len(workers) + tier01_demand > slot_budget``.
    Lowest-priority workers yield first (tie-break: newest started, then task_id).
    """
    ts = time.time() if now is None else now
    pruned = _prune_state(dict(state), ts, pid_alive_fn=pid_alive_fn)
    workers: dict[str, dict[str, Any]] = pruned["workers"]
    local_demand = sum(
        1 for rec in pruned["demand"].values()
        if int(rec.get("tier", 2)) < 2
    )
    tier01_demand = max(local_demand, int(external_demand or 0))
    if tier01_demand <= 0 or not workers:
        return set()

    slot_budget = max(1, int(healthy_pairs)) * max(1, int(pair_capacity))
    needed = len(workers) + tier01_demand - slot_budget
    if needed <= 0:
        return set()

    ranked = sorted(
        workers.items(),
        key=lambda item: (
            int(item[1].get("priority", 0)),
            -float(item[1].get("started_at", 0.0)),
            str(item[0]),
        ),
    )
    return {tid for tid, _rec in ranked[:needed]}


def _resolve_task_priority(task_id: str) -> int:
    raw = os.environ.get("HERMES_KANBAN_PRIORITY")
    if raw is not None:
        try:
            return int(raw)
        except ValueError:
            pass
    db_path = os.environ.get("HERMES_KANBAN_DB")
    if db_path and os.path.exists(db_path):
        try:
            con = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=1.0)
            try:
                row = con.execute("SELECT priority FROM tasks WHERE id = ?", (task_id,)).fetchone()
                if row and row[0] is not None:
                    return int(row[0])
            finally:
                con.close()
        except Exception:
            pass
    return 0


def register_demand(tier: int, source: str, *, pair: Optional[str] = None, ttl: float = DEMAND_TTL_SECONDS, path: Optional[Path] = None) -> str:
    lease_id = f"d_{os.getpid()}_{uuid.uuid4().hex[:8]}"
    now = time.time()
    with _state_txn(write=True, path=path) as state:
        if state is not None:
            state["demand"][lease_id] = {
                "tier": int(tier),
                "source": str(source)[:120],
                "pair": pair,
                "pid": os.getpid(),
                "created_at": now,
                "expires_at": now + float(ttl),
            }
    return lease_id


def release_demand(lease_id: str, *, path: Optional[Path] = None) -> None:
    if not lease_id:
        return
    with _state_txn(write=True, path=path) as state:
        if state is not None:
            state["demand"].pop(lease_id, None)


def register_worker(task_id: str, *, board: str, pair: Optional[str], priority: int, path: Optional[Path] = None) -> None:
    now = time.time()
    with _state_txn(write=True, path=path) as state:
        if state is not None:
            prev = state["workers"].get(task_id) or {}
            state["workers"][task_id] = {
                "board": board,
                "pair": pair,
                "priority": int(priority),
                "pid": os.getpid(),
                "started_at": float(prev.get("started_at") or now),
                "yielding": False,
                "updated_at": now,
            }


def set_worker_yielding(task_id: str, yielding: bool, *, path: Optional[Path] = None) -> None:
    with _state_txn(write=True, path=path) as state:
        if state is not None and task_id in state["workers"]:
            state["workers"][task_id]["yielding"] = bool(yielding)
            state["workers"][task_id]["updated_at"] = time.time()


def unregister_worker(task_id: str, *, path: Optional[Path] = None) -> None:
    if not task_id:
        return
    with _state_txn(write=True, path=path) as state:
        if state is not None:
            state["workers"].pop(task_id, None)


def should_yield(task_id: str, *, path: Optional[Path] = None, use_router: bool = True) -> bool:
    if not task_id or not preemption_enabled():
        return False
    healthy_pairs, ext_demand = _poll_router_signal() if use_router else (2, 0)
    with _state_txn(write=False, path=path) as state:
        if state is None:
            return False
        victims = compute_yielding_tasks(
            state,
            external_demand=ext_demand,
            healthy_pairs=healthy_pairs,
        )
        return task_id in victims


def _touch_kanban_heartbeat(task_id: str) -> None:
    claim_lock = os.environ.get("HERMES_KANBAN_CLAIM_LOCK")
    board = os.environ.get("HERMES_KANBAN_BOARD")
    if not task_id or not claim_lock:
        return
    try:
        from hermes_cli import kanban_db as kb
        kb.heartbeat(task_id, claim_lock=claim_lock, board=board)
    except Exception:
        pass


def wait_if_yielding(
    agent: Any,
    task_id: str,
    *,
    poll_interval: float = 0.5,
    path: Optional[Path] = None,
    use_router: bool = True,
) -> str:
    """Pause a Kanban worker in-place at ``begin_iteration`` while preempted by Tier 0/1.

    Returns ``"continue"``, ``"restart_pause"``, or ``"interrupted"``.
    """
    if not task_id or not preemption_enabled() or not is_spark_model(getattr(agent, "model", None)):
        return "continue"
    if not should_yield(task_id, path=path, use_router=use_router):
        return "continue"

    from agent.kanban_restart_pause import pause_requested

    started = time.monotonic()
    last_hb = started
    set_worker_yielding(task_id, True, path=path)
    logger.info("spark_preemption: kanban worker %s yielding at iteration boundary", task_id)
    try:
        while should_yield(task_id, path=path, use_router=use_router):
            if getattr(agent, "_interrupt_requested", False):
                return "interrupted"
            if pause_requested(agent):
                return "restart_pause"
            now_m = time.monotonic()
            if now_m - last_hb >= HEARTBEAT_EVERY_SECONDS:
                if hasattr(agent, "_touch_activity"):
                    agent._touch_activity("yielding to higher-priority Spark session")
                _touch_kanban_heartbeat(task_id)
                set_worker_yielding(task_id, True, path=path)
                last_hb = now_m
            time.sleep(poll_interval)
        return "continue"
    finally:
        elapsed = time.monotonic() - started
        prev_paused = float(getattr(agent, "_spark_paused_seconds", 0.0) or 0.0)
        try:
            agent._spark_paused_seconds = prev_paused + elapsed
        except Exception:
            pass
        set_worker_yielding(task_id, False, path=path)
        logger.info("spark_preemption: kanban worker %s resumed after %.1fs", task_id, elapsed)


@contextlib.contextmanager
def spark_turn_lease(agent: Any, *, path: Optional[Path] = None):
    """Register this turn's Spark demand (Tier 0/1) or worker slot (Tier 2) for its duration."""
    model = getattr(agent, "model", None)
    if not preemption_enabled() or not is_spark_model(model):
        yield
        return

    tier = resolve_priority_tier(agent)
    if tier < 2:
        source = f"{getattr(agent, 'platform', '') or 'cli'}:{getattr(agent, 'session_id', '') or 'turn'}"
        lease_id = register_demand(tier, source, pair=pair_for_model(model), path=path)
        try:
            yield
        finally:
            release_demand(lease_id, path=path)
    else:
        task_id = os.environ.get("HERMES_KANBAN_TASK", "").strip()
        if not task_id:
            yield
            return
        board = os.environ.get("HERMES_KANBAN_BOARD", "default").strip() or "default"
        priority = _resolve_task_priority(task_id)
        register_worker(task_id, board=board, pair=pair_for_model(model), priority=priority, path=path)
        try:
            yield
        finally:
            unregister_worker(task_id, path=path)
