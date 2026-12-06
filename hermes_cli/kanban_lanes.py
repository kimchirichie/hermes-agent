"""Per-lane limits for a kanban model group (the Spark governor).

A group with ``lanes`` is a map keyed by FULL model name; each lane has its own limit, optional
``until``/``then`` transitions, an optional health signal (``health: {pair: ab}``) and an optional
``absorbs`` list of models whose unstamped cards count against it.

Fail-safe: a lane whose spec cannot be parsed keeps its LAST GOOD spec (kept in a shared state
file so a restart or a one-shot dispatcher sees it too); a lane never seen good is ``held``
(admits nothing, clears nothing, enables no spill).
"""
from __future__ import annotations

import contextlib
import json
import logging
import os
import re
import time
from dataclasses import dataclass
from datetime import datetime, timezone, UTC
from pathlib import Path
from typing import Any, Mapping, Optional

logger = logging.getLogger(__name__)

DEFAULT_PROVIDER = "custom:litellm"
MAX_CHAIN = 8
DEFAULT_COOLDOWN = {"failures": 3, "window_minutes": 10, "minutes": 15}
LOCK_WAIT_SECONDS = 2.0
VANISHED_KEEP_SECONDS = 7 * 86400
_BAD_REPEAT_SECONDS = 600.0

# Upstream failures only: the worker's own words are never matched (callers pass the error head).
UPSTREAM_ERROR_RE = re.compile(
    r"timed out|timeout|\b5\d\d\b|connection (?:error|refused|reset)|cannot connect|rate.?limit|quota|\b429\b|"
    r"apiconnection|upstream|bad gateway|service unavailable|managed worker lost", re.IGNORECASE)
FAILURE_OUTCOMES = ("crashed", "rate_limited", "spawn_failed")
WORKER_OUTPUT_SEP = " Worker's last output: "


class LaneConfigError(ValueError):
    """A lane spec that cannot be used."""


@dataclass(frozen=True)
class Step:
    """``limit`` applies until ``until`` (forever when None); then ``then`` takes over."""
    limit: int
    until: Optional[datetime] = None
    then: Optional[Step] = None

    def effective(self, now: datetime) -> int:
        step = self
        for _ in range(MAX_CHAIN + 1):
            if step.until is None or now < step.until:
                return step.limit
            if step.then is None:
                return 0
            step = step.then
        return 0

    def describe(self) -> str:
        out = f"{self.limit}"
        if self.until is not None:
            out += f" until {self.until.isoformat()} then " + (self.then.describe() if self.then else "0")
        return out


@dataclass(frozen=True)
class Lane:
    model: str
    step: Step
    absorbs: frozenset = frozenset()
    pair: Optional[str] = None
    provider: str = DEFAULT_PROVIDER
    held: bool = False

    def effective(self, now: datetime) -> int:
        return self.step.effective(now)


def _parse_until(raw: Any) -> datetime:
    if isinstance(raw, datetime):
        dt = raw
    elif isinstance(raw, str):
        try:
            dt = datetime.fromisoformat(raw.strip())
        except ValueError as exc:
            raise LaneConfigError(f"until={raw!r} is not an ISO timestamp") from exc
    else:
        raise LaneConfigError(f"until={raw!r} is not a timestamp")
    if dt.tzinfo is None:
        raise LaneConfigError(f"until={raw!r} has no UTC offset")
    return dt


def _parse_limit(raw: Any) -> int:
    if isinstance(raw, bool) or not isinstance(raw, int) or raw < 0:
        raise LaneConfigError(f"limit={raw!r} is not an integer >= 0")
    return raw


def parse_step(raw: Any, depth: int = 0) -> Step:
    if depth > MAX_CHAIN:
        raise LaneConfigError("then chain is too deep")
    if isinstance(raw, Mapping):
        limit = _parse_limit(raw.get("limit"))
        until = _parse_until(raw["until"]) if raw.get("until") is not None else None
        if until is None:
            if raw.get("then") is not None:
                raise LaneConfigError("then without until")
            return Step(limit)
        then = parse_step(raw["then"], depth + 1) if raw.get("then") is not None else None
        return Step(limit, until, then)
    return Step(_parse_limit(raw))


def parse_lane(model: Any, raw: Any) -> Lane:
    if not isinstance(model, str) or not model.strip():
        raise LaneConfigError("lane key is not a model name")
    model = model.strip()
    if not isinstance(raw, Mapping):
        return Lane(model, parse_step(raw))
    absorbs = raw.get("absorbs") or []
    if isinstance(absorbs, str):
        absorbs = [absorbs]
    if not isinstance(absorbs, (list, tuple)) or not all(isinstance(a, str) and a for a in absorbs):
        raise LaneConfigError(f"absorbs={absorbs!r} is not a list of model names")
    health = raw.get("health")
    pair = None
    if health is not None:
        pair = health.get("pair") if isinstance(health, Mapping) else None
        if not isinstance(pair, str) or not pair:
            raise LaneConfigError(f"health={health!r} needs a pair key")
    provider = raw.get("provider") or DEFAULT_PROVIDER
    if not isinstance(provider, str):
        raise LaneConfigError(f"provider={provider!r} is not a string")
    return Lane(model, parse_step(raw), frozenset(absorbs), pair, provider)


# ---------------------------------------------------------------- shared state file

_MEM: dict = {}
_BAD_LOGGED: dict = {}


def state_path() -> Path:
    from hermes_constants import get_default_hermes_root
    return get_default_hermes_root() / "kanban" / "lane-state.json"


def _jsonable(obj: Any) -> Any:
    if isinstance(obj, datetime):
        return obj.isoformat()
    if isinstance(obj, Mapping):
        return {str(k): _jsonable(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple, set, frozenset)):
        return [_jsonable(v) for v in obj]
    return obj


@contextlib.contextmanager
def state_txn():
    """Yield the state dict under a non-blocking flock (2 s budget) and write it back; yield the
    in-process copy when the lock or file is unusable, so a tick is never blocked or failed."""
    global _MEM
    path = state_path()
    lock_f = None
    try:
        import fcntl  # POSIX-only: imported here so a Windows import of this module does not fail
        path.parent.mkdir(parents=True, exist_ok=True)
        lock_path = str(path) + ".lock"
        lock_f = open(lock_path, "a+", encoding="utf-8")
        deadline = time.monotonic() + LOCK_WAIT_SECONDS
        while True:
            try:
                fcntl.flock(lock_f, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except OSError:
                if time.monotonic() > deadline:
                    raise TimeoutError("lane-state lock busy")
                time.sleep(0.05)
    except Exception as exc:
        logger.warning("kanban lanes: state file unavailable (%s); using the in-process copy", exc)
        if lock_f is not None:
            lock_f.close()
        yield _MEM
        return
    try:
        state = None
        if path.exists():
            try:
                state = json.loads(path.read_text(encoding="utf-8-sig"))
                if not isinstance(state, dict):
                    raise ValueError("not an object")
            except Exception as exc:
                quarantine = path.with_name(path.name + ".corrupt")
                with contextlib.suppress(OSError):
                    os.replace(path, quarantine)
                logger.error("kanban lanes: %s unreadable (%s); moved to %s, keeping the in-process copy",
                             path, exc, quarantine)
        if state is None:
            state = _MEM
        yield state
        _MEM = state
        tmp = path.with_name(path.name + f".tmp{os.getpid()}")
        try:
            tmp.write_text(json.dumps(_jsonable(state), indent=1, sort_keys=True), encoding="utf-8")
            os.replace(tmp, path)
        except OSError as exc:
            logger.warning("kanban lanes: cannot write %s (%s)", path, exc)
    finally:
        with contextlib.suppress(Exception):
            fcntl.flock(lock_f, fcntl.LOCK_UN)
        lock_f.close()


def group_key(name: str) -> str:
    from hermes_constants import get_default_hermes_root
    return f"{name}@{get_default_hermes_root()}"


def _log_bad(key: tuple, text: str) -> None:
    now = time.monotonic()
    last = _BAD_LOGGED.get(key)
    if last is None or last[0] != text or now - last[1] > _BAD_REPEAT_SECONDS:
        _BAD_LOGGED[key] = (text, now)
        logger.error("kanban lanes: %s: %s", key[0], text)


def parse_lanes(name: str, raw: Any, gstate: dict, now_ts: float) -> dict:
    """``{model: Lane}`` for a group's ``lanes`` mapping, mutating ``gstate['lanes']`` (last good
    raw specs). A bad lane keeps its last good value (loud ERROR); never good = ``held``. A lane
    that left the file stays as limit 0 so cards stamped to it are cleared, not run ungoverned."""
    good = gstate.setdefault("lanes", {})
    out: dict = {}
    if not isinstance(raw, Mapping):
        _log_bad((name, "*"), f"lanes={raw!r} is not a mapping; keeping the last good lanes")
        raw = {k: v["spec"] for k, v in good.items() if v.get("spec") is not None}
    for model, spec in raw.items():
        key = str(model).strip()
        try:
            lane = parse_lane(model, spec)
        except (LaneConfigError, TypeError, KeyError) as exc:
            _log_bad((name, key), f"lane {key!r}: {exc}; keeping the last good value")
            entry = good.get(key)
            lane = None
            if entry and entry.get("spec") is not None:
                with contextlib.suppress(LaneConfigError, TypeError, KeyError):
                    lane = parse_lane(key, entry["spec"])
            if lane is None:
                since = (entry or {}).get("held_since") or now_ts
                good[key] = {"spec": None, "held_since": since}
                lane = Lane(key, Step(0), held=True)
        else:
            good[key] = {"spec": _jsonable(spec)}
            _BAD_LOGGED.pop((name, key), None)
        out[lane.model] = lane
    for model, entry in list(good.items()):
        if model in out:
            continue
        if entry.get("spec") is None:
            good.pop(model, None)
            continue
        entry.setdefault("vanished_at", now_ts)
        if now_ts - entry["vanished_at"] > VANISHED_KEEP_SECONDS:
            good.pop(model, None)
            continue
        with contextlib.suppress(LaneConfigError, TypeError, KeyError):
            old = parse_lane(model, entry["spec"])
            out[model] = Lane(model, Step(0), old.absorbs, old.pair, old.provider)
    return out


def held_age(gstate: dict, model: str, now_ts: float) -> Optional[float]:
    since = (gstate.get("lanes", {}).get(model) or {}).get("held_since")
    return None if since is None else now_ts - since


def parse_cooldown(raw: Any) -> dict:
    out = dict(DEFAULT_COOLDOWN)
    if isinstance(raw, Mapping):
        for key in out:
            v = raw.get(key)
            if isinstance(v, int) and not isinstance(v, bool) and v > 0:
                out[key] = v
    return out


# ---------------------------------------------------------------- cooldown ledger

def failure_head(error: Optional[str]) -> str:
    return (error or "").partition(WORKER_OUTPUT_SEP)[0]


def is_upstream_failure(outcome: Optional[str], error: Optional[str]) -> bool:
    return outcome in FAILURE_OUTCOMES and bool(UPSTREAM_ERROR_RE.search(failure_head(error)))


def lane_failure_rows(conn, models: list, since_ts: float) -> list:
    """``[(model, run_key, card_id, ended_at)]`` upstream failures on this board since
    ``since_ts`` for cards currently stamped to one of ``models``. Stamped ids are selected first
    and runs are read by task id, never scanned."""
    if not models:
        return []
    marks = ",".join("?" * len(models))
    by_id = {r[0]: r[1] for r in conn.execute(
        f"SELECT id, model_override FROM tasks WHERE model_override IN ({marks}) "
        "AND status NOT IN ('done','archived')", tuple(models))}
    keys = list(by_id)
    out: list = []
    for i in range(0, len(keys), 400):
        chunk = keys[i:i + 400]
        q = ",".join("?" * len(chunk))
        for r in conn.execute(
                f"SELECT id, task_id, ended_at, outcome, error FROM task_runs WHERE task_id IN ({q}) "
                "AND ended_at IS NOT NULL AND ended_at >= ?", (*chunk, int(since_ts))):
            if is_upstream_failure(r[3], r[4]):
                out.append((by_id[r[1]], f"{r[1]}:{r[0]}", r[1], int(r[2])))
    return out


def update_cooldown(gstate: dict, model: str, rows: list, cfg: Mapping[str, int], now_ts: float) -> Optional[float]:
    """Merge ``rows`` ``[(run_key, card, ended_at)]`` into the lane's failure ledger, trip the
    cooldown when ``failures`` distinct cards failed inside ``window_minutes``, and return the
    cooldown end (None when not cooling). The ledger lives in the state file, so clearing a
    card's stamp cannot erase the evidence."""
    led = gstate.setdefault("cooldown", {}).setdefault(model, {"runs": [], "until": 0, "since": 0})
    seen = {r[0] for r in led["runs"]}
    for run_key, card, ended in rows:
        if run_key not in seen and ended > led["since"]:
            led["runs"].append([run_key, card, ended])
    window = cfg["window_minutes"] * 60
    led["runs"] = [r for r in led["runs"] if now_ts - r[2] <= window + cfg["minutes"] * 60 and r[2] > led["since"]]
    runs = sorted(led["runs"], key=lambda r: r[2])
    for i in range(len(runs)):
        group = [r for r in runs[i:] if r[2] - runs[i][2] <= window]
        if len({r[1] for r in group}) >= cfg["failures"]:
            end = max(r[2] for r in group)
            until = end + cfg["minutes"] * 60
            if until > led["until"]:
                led["until"], led["since"] = until, end
                led["runs"] = [r for r in led["runs"] if r[2] > end]
                logger.error("kanban lanes: lane %s cooling until %s after %d failed cards in %d min",
                             model, datetime.fromtimestamp(until, UTC).isoformat(),
                             len({r[1] for r in group}), cfg["window_minutes"])
            break
    return led["until"] if led["until"] > now_ts else None


# ---------------------------------------------------------------- status

def evaluate(lane: Lane, now: datetime, *, pairs: Optional[Mapping], cooling: bool,
             refused: Optional[str]) -> tuple[str, str]:
    """``(status, reason)``: ``open`` takes cards, ``zero`` is an operator/expiry/cooldown 0 (ready
    stamps are cleared), ``held`` admits nothing and clears nothing (cannot be trusted right now)."""
    if lane.held:
        return "held", "no good spec"
    if refused:
        return "held", refused
    if lane.effective(now) <= 0:
        return "zero", "limit 0"
    if cooling:
        return "zero", "cooldown"
    if lane.pair is not None:
        if pairs is None:
            return "held", "router unreadable"
        state = pairs.get(lane.pair)
        if not state or not state.get("healthy"):
            return "held", "pair unhealthy"
    return "open", ""


def now_utc() -> datetime:
    return datetime.now(UTC)
