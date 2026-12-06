"""Systematic boot recovery: put a gateway restart's casualties back to work, model-free.

Run once after the gateway is up (``hermes kanban boot-recovery --board all``). It

* returns kanban cards a restart interrupted to their retry lane: a ``running`` card whose worker is
  dead is reclaimed, an untyped/transient ``blocked`` card is unblocked, and a ``ready``/``review``
  card keeps its place but loses the stale quota-flavoured ``last_failure_error`` that the
  ``blocker_auth`` respawn guard would otherwise hold it on;
* counts paused chat sessions still marked ``resume_pending`` (the gateway resumes them itself in
  ``_schedule_resume_pending_sessions``; this only reports);
* lists cron jobs whose last run died to the shutdown (never capacity failures) so a human can refire;
* writes one result line to a log plus a JSON file, and files one priority-1 card for mumu only when
  something did not recover.

Idempotent, read-only on everything it does not change, ``--dry-run`` writes nothing. Card titles and
bodies are never read into the result or modified: money, legal, access and customer cards resume like
any other.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Iterable, Optional

SKIP_BOARD_RE = re.compile(r"proof|prioprobe|standuptest|^_|^scratch", re.IGNORECASE)
STALE_NOTE_RE = re.compile(r"rate-limited \(quota wall\)", re.IGNORECASE)
CRON_SHUTDOWN_RE = re.compile(r"interrupted|gateway shutdown|killed the job's tool subprocess", re.IGNORECASE)
# Ordered restarts (§6.3, r1 I5) match the shutdown-specific strings only: a bare ``interrupted``
# can be a partial outward send that was cut after delivery, and refiring it would deliver twice.
# Kept separate from ``CRON_SHUTDOWN_RE`` so the flag-off scan stays byte-for-byte today's.
CRON_SHUTDOWN_NARROW_RE = re.compile(r"gateway shutdown|killed the job's tool subprocess", re.IGNORECASE)
CRON_CAPACITY_RE = re.compile(r"\b(?:429|502|503|524)\b|peer closed|rate[\s_-]?limit|overloaded", re.IGNORECASE)
AUTO_RESUME_REASONS = frozenset({"restart_timeout", "shutdown_timeout", "restart_interrupted"})
RESTART_RUN_OUTCOMES = frozenset({"interrupted", "rate_limited", "crashed"})
UNTYPED_BLOCKS = (None, "transient")
DEFAULT_LOOKBACK_HOURS = 6.0
FRESHNESS_SECS_DEFAULT = 3600.0
RESULT_NAME = "boot_recovery.json"
LOG_NAME = "boot_recovery.log"


def _kb():
    from hermes_cli import kanban_db as kb
    return kb


def discover_boards(only: str = "all") -> list[tuple[str, Path]]:
    """``(slug, kanban.db path)`` of every real board: default first, proof/scratch/archived skipped."""
    kb = _kb()
    found: list[tuple[str, Path]] = []
    default = kb.kanban_home() / "kanban.db"
    if default.is_file():
        found.append((kb.DEFAULT_BOARD, default))
    root = kb.boards_root()
    if root.is_dir():
        for child in sorted(root.iterdir(), key=lambda p: p.name.lower()):
            if child.name == kb.DEFAULT_BOARD or SKIP_BOARD_RE.search(child.name) or not (child / "board.json").is_file():
                continue
            if (child / "kanban.db").is_file():
                found.append((child.name, child / "kanban.db"))
    if only != "all":
        found = [b for b in found if b[0] == only]
    return found


def _open_ro(path: Path) -> sqlite3.Connection:
    kb = _kb()
    conn = sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True, timeout=10)
    conn.row_factory = sqlite3.Row
    conn.text_factory = kb._lossy_text
    return conn


def _open_rw(path: Path) -> sqlite3.Connection:
    from hermes_cli import kanban_db_connect as kbc
    return kbc.connect(db_path=path)


def _newest_ended_run(conn: sqlite3.Connection, task_id: str) -> Optional[sqlite3.Row]:
    return conn.execute(
        "SELECT outcome, ended_at FROM task_runs WHERE task_id = ? AND ended_at IS NOT NULL "
        "ORDER BY ended_at DESC, id DESC LIMIT 1", (task_id,),
    ).fetchone()


def _interrupted_minutes(conns: Iterable[sqlite3.Connection], since: int) -> set[int]:
    """Minute buckets (+-1) in which a shutdown parked runs: the 'restart minute' crashes cluster in."""
    kb = _kb()
    minutes: set[int] = set()
    for conn in conns:
        try:
            rows = conn.execute("SELECT ended_at FROM task_runs WHERE outcome = 'interrupted' AND ended_at IS NOT NULL").fetchall()
        except sqlite3.Error:
            continue  # a schema-less stub is reported per board by recover_cards
        for row in rows:
            ended = kb._to_epoch(row["ended_at"])
            if ended is not None and ended >= since:
                minutes.update((ended // 60 - 1, ended // 60, ended // 60 + 1))
    return minutes


def _run_qualifies(run: Optional[sqlite3.Row], since: int, minutes: set[int]) -> bool:
    if run is None or run["outcome"] not in RESTART_RUN_OUTCOMES:
        return False
    ended = _kb()._to_epoch(run["ended_at"])
    if ended is None or ended < since:
        return False
    return run["outcome"] == "interrupted" or ended // 60 in minutes


def plan_board(conn: sqlite3.Connection, since: int, minutes: set[int]) -> dict[str, Any]:
    """Read-only plan: ``actions`` to apply, ``waiting`` ``{reason: [ids]}``, ``already_ok``, ``left_alone``."""
    from hermes_cli.kanban_db_dispatch import _worker_alive

    actions: list[dict[str, Any]] = []
    waiting: dict[str, list[str]] = {}
    already_ok: list[str] = []
    left_alone: list[str] = []
    rows = conn.execute(
        "SELECT id, status, block_kind, worker_pid, worker_started_at, last_failure_error FROM tasks "
        "WHERE status IN ('running', 'blocked', 'ready', 'review')"
    ).fetchall()
    for row in rows:
        tid, status = row["id"], row["status"]
        if status == "running":
            pid = row["worker_pid"]
            if not pid:
                continue
            if _worker_alive(int(pid), row["worker_started_at"]):
                left_alone.append(tid)
            else:
                actions.append({"task_id": tid, "action": "reclaim", "from": status, "reason": "dead worker pid"})
            continue
        run = _newest_ended_run(conn, tid)
        recent = _run_qualifies(run, since, minutes)
        stale_note = bool(row["last_failure_error"]) and bool(STALE_NOTE_RE.search(row["last_failure_error"]))
        # The stale note on an interrupted/rate-limited run is its own evidence at any age; only that
        # one write is unbounded. Unblocking is limited to the lookback window.
        note_only = (not recent and stale_note and status in ("ready", "review")
                     and run is not None and run["outcome"] in ("interrupted", "rate_limited"))
        if not recent and not note_only:
            continue
        outcome = run["outcome"] if run is not None else None
        if status == "blocked":
            if row["block_kind"] in UNTYPED_BLOCKS:
                actions.append({"task_id": tid, "action": "unblock", "from": status, "reason": f"newest run {outcome}"})
            else:
                waiting.setdefault(f"blocked_{row['block_kind']}", []).append(tid)
        elif stale_note:
            actions.append({"task_id": tid, "action": "clear_note", "from": status,
                            "reason": f"newest run {outcome}, stale quota note"})
        else:
            already_ok.append(tid)
    return {"actions": actions, "waiting": waiting, "already_ok": already_ok, "left_alone": left_alone}


def _apply_action(conn: sqlite3.Connection, act: dict[str, Any], why: str) -> bool:
    kb = _kb()
    tid = act["task_id"]
    if act["action"] == "reclaim":
        done = kb.reclaim_task(conn, tid, reason=why)
    elif act["action"] == "unblock":
        done = kb.unblock_task(conn, tid)
    else:
        with kb.write_txn(conn):
            done = conn.execute(
                "UPDATE tasks SET last_failure_error = NULL WHERE id = ? AND status IN ('ready', 'review') "
                "AND last_failure_error IS NOT NULL", (tid,),
            ).rowcount == 1
    if done:
        with kb.write_txn(conn):
            kb._append_event(conn, tid, "boot_recovery", {"action": act["action"], "from": act["from"], "reason": why})
    return bool(done)


def _verify(conn: sqlite3.Connection, tid: str) -> Optional[str]:
    """Why a recovered card is still held by the respawn guard, or None when it can respawn."""
    from hermes_cli.kanban_db_respawn_guard import check_respawn_guard

    row = conn.execute("SELECT status FROM tasks WHERE id = ?", (tid,)).fetchone()
    if row is None or row["status"] not in ("ready", "review"):
        return f"status {row['status'] if row else 'missing'}"
    guard = check_respawn_guard(conn, tid, lane=row["status"])
    return guard if guard == "blocker_auth" else None


def recover_cards(board: str, path: Path, since: int, minutes: set[int], dry_run: bool) -> dict[str, Any]:
    ro = _open_ro(path)
    try:
        plan = plan_board(ro, since, minutes)
    finally:
        ro.close()
    out = {"board": board, "resumed": [], "would_resume": [], "unrecovered": [], "errors": [],
           "waiting": plan["waiting"], "already_ok": plan["already_ok"], "left_alone": plan["left_alone"]}
    if dry_run:
        out["would_resume"] = plan["actions"]
        return out
    if not plan["actions"]:
        return out
    why = "boot recovery after gateway restart"
    rw = _open_rw(path)
    try:
        for act in plan["actions"]:
            try:
                if not _apply_action(rw, act, why):
                    out["errors"].append({"task_id": act["task_id"], "error": "state moved on before the write"})
                    continue
                out["resumed"].append(act)
                held = _verify(rw, act["task_id"])
                if held:
                    out["unrecovered"].append({"task_id": act["task_id"], "board": board, "reason": held})
            except Exception as exc:  # one bad card must not stop the sweep
                out["errors"].append({"task_id": act["task_id"], "error": f"{type(exc).__name__}: {exc}"})
    finally:
        rw.close()
    return out


def _freshness_window() -> float:
    try:
        return float(os.environ.get("HERMES_AUTO_CONTINUE_FRESHNESS") or FRESHNESS_SECS_DEFAULT)
    except ValueError:
        return FRESHNESS_SECS_DEFAULT


def scan_sessions(root: Path, now: float, previous_ids: set[str]) -> dict[str, Any]:
    """Sessions the gateway still has to resume. ``resumed`` = ids pending at the last run that no longer are."""
    path = root / "sessions" / "sessions.json"
    result: dict[str, Any] = {"pending": 0, "stale": 0, "pending_ids": [], "resumed": 0, "error": None}
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
    except FileNotFoundError:
        return result
    except (OSError, ValueError) as exc:
        result["error"] = f"{type(exc).__name__}: {exc}"
        return result
    window = _freshness_window()
    ids: list[str] = []
    for key, entry in (data.items() if isinstance(data, dict) else ()):
        if not isinstance(entry, dict) or not entry.get("resume_pending"):
            continue
        if entry.get("suspended") or not entry.get("origin") or entry.get("resume_reason") not in AUTO_RESUME_REASONS:
            result["stale"] += 1
            continue
        try:
            marked = datetime.fromisoformat(str(entry.get("last_resume_marked_at") or entry.get("updated_at"))).timestamp()
        except (TypeError, ValueError):
            marked = None
        if marked is None or (window > 0 and now - marked > window):
            result["stale"] += 1
            continue
        ids.append(hashlib.sha1(str(key).encode()).hexdigest()[:10])
    result["pending"] = len(ids)
    result["pending_ids"] = sorted(ids)
    result["resumed"] = len(previous_ids - set(ids))
    return result


def scan_cron(root: Path, since: int, *, ordered: bool = False) -> list[dict[str, str]]:
    """Jobs whose last run died to the shutdown. Capacity failures (429, 524, peer closed) are not casualties.

    ``ordered`` (``agent.restart_ordered``) narrows the match to the shutdown-specific strings only
    (§6.3, r1 I5): a bare ``interrupted`` no longer qualifies, because it can be a partial outward
    send whose delivery evidence must decide the refire (``restart_resume.refire_cron_casualties``).
    Flag off keeps today's scan byte-for-byte.
    """
    pattern = CRON_SHUTDOWN_NARROW_RE if ordered else CRON_SHUTDOWN_RE
    paths = {p.resolve(): p for p in [root / "cron" / "jobs.json", *sorted((root / "profiles").glob("*/cron/jobs.json"))]
             if p.is_file()}
    casualties: list[dict[str, str]] = []
    for resolved, path in sorted(paths.items()):
        try:
            payload = json.loads(resolved.read_text(encoding="utf-8-sig"))
        except (OSError, ValueError):
            continue
        jobs = payload.get("jobs", []) if isinstance(payload, dict) else payload
        profile = path.parent.parent.name if path.parent.parent != root else "default"
        for job in jobs if isinstance(jobs, list) else ():
            err = str(job.get("last_error") or "")
            if job.get("last_status") != "error" or not pattern.search(err) or CRON_CAPACITY_RE.search(err):
                continue
            try:
                ran = datetime.fromisoformat(str(job.get("last_run_at"))).timestamp()
            except ValueError:
                continue
            if ran >= since:
                casualties.append({"profile": profile, "job_id": str(job.get("id")), "name": str(job.get("name")),
                                   "last_run_at": str(job.get("last_run_at"))})
    return casualties


def _file_card(unrecovered: list[dict[str, Any]], errors: list[dict[str, Any]], now: float) -> str:
    kb = _kb()
    lines = [f"- {u['board']}/{u['task_id']}: {u['reason']}" for u in unrecovered]
    lines += [f"- {e['board']}/{e['task_id']}: {e['error']}" for e in errors]
    digest = hashlib.sha1("\n".join(sorted(lines)).encode()).hexdigest()[:10]
    conn = _open_rw(kb.kanban_home() / "kanban.db")
    try:
        return kb.create_task(
            conn, title=f"Boot recovery: {len(lines)} card(s) did not recover", assignee="mumu", priority=1,
            created_by="boot-recovery", idempotency_key=f"boot-recovery:{time.strftime('%Y-%m-%d', time.localtime(now))}:{digest}",
            body="Boot recovery ran after a gateway restart and these cards are still held:\n" + "\n".join(lines)
            + "\n\nRe-run `hermes kanban boot-recovery --board all --dry-run` to see the current state.",
        )
    finally:
        conn.close()


def summary_line(r: dict[str, Any]) -> str:
    c = r["cards"]
    waiting = ",".join(f"{k}:{v}" for k, v in sorted(c["waiting"].items())) or "none"
    return (
        f"boot-recovery {r['at']} {'DRY-RUN ' if r['dry_run'] else ''}cards interrupted={c['interrupted']} "
        f"resumed={c['resumed']} still_waiting={sum(c['waiting'].values())} ({waiting}) "
        f"sessions_pending={r['sessions']['pending']} sessions_resumed={r['sessions']['resumed']} "
        f"cron_casualties={len(r['cron_casualties'])} unrecovered={len(r['unrecovered'])}"
    )


def run(*, board: str = "all", dry_run: bool = False, lookback_hours: float = DEFAULT_LOOKBACK_HOURS,
        state_dir: Optional[Path] = None, log_dir: Optional[Path] = None, file_card: bool = True,
        now: Optional[float] = None) -> dict[str, Any]:
    from hermes_constants import get_default_hermes_root, get_hermes_home

    now = time.time() if now is None else now
    since = int(now - lookback_hours * 3600)
    root = get_default_hermes_root()
    home = get_hermes_home()
    state_dir = Path(state_dir) if state_dir else home / "state"
    log_dir = Path(log_dir) if log_dir else home / "logs"
    result_path = state_dir / RESULT_NAME

    boards = discover_boards(board)
    ro_conns: list[sqlite3.Connection] = []
    try:
        for _slug, path in boards:
            try:
                ro_conns.append(_open_ro(path))
            except sqlite3.Error:
                pass
        minutes = _interrupted_minutes(ro_conns, since)
    finally:
        for conn in ro_conns:
            conn.close()

    per_board, errors, unrecovered = [], [], []
    for slug, path in boards:
        try:
            res = recover_cards(slug, path, since, minutes, dry_run)
        except Exception as exc:
            errors.append({"board": slug, "task_id": "-", "error": f"board unreadable: {type(exc).__name__}: {exc}"})
            continue
        per_board.append(res)
        errors += [{"board": slug, **e} for e in res["errors"]]
        unrecovered += res["unrecovered"]

    waiting: dict[str, int] = {}
    for res in per_board:
        for reason, ids in res["waiting"].items():
            waiting[reason] = waiting.get(reason, 0) + len(ids)
    changed = [a for res in per_board for a in (res["would_resume"] if dry_run else res["resumed"])]
    interrupted = len(changed) + sum(waiting.values()) + sum(len(r["already_ok"]) for r in per_board)
    try:
        previous = set(json.loads(result_path.read_text(encoding="utf-8-sig")).get("sessions", {}).get("pending_ids", []))
    except (OSError, ValueError):
        previous = set()
    result: dict[str, Any] = {
        "at": datetime.fromtimestamp(now).astimezone().isoformat(timespec="seconds"),
        "dry_run": dry_run, "lookback_hours": lookback_hours, "boards": [s for s, _ in boards],
        "cards": {
            "interrupted": interrupted, "resumed": len(changed), "waiting": waiting,
            "already_ok": sum(len(r["already_ok"]) for r in per_board),
            "left_alone_live_worker": sum(len(r["left_alone"]) for r in per_board),
            "actions": [{"board": r["board"], **a} for r in per_board for a in (r["would_resume"] if dry_run else r["resumed"])],
        },
        "sessions": scan_sessions(root, now, previous),
        "cron_casualties": scan_cron(root, since),
        "unrecovered": unrecovered, "errors": errors, "card": None,
    }
    if not dry_run and (unrecovered or errors) and file_card:
        try:
            result["card"] = _file_card(unrecovered, errors, now)
        except Exception as exc:
            result["errors"].append({"board": "default", "task_id": "-", "error": f"card filing failed: {type(exc).__name__}: {exc}"})
    result["line"] = summary_line(result)
    if not dry_run:
        state_dir.mkdir(parents=True, exist_ok=True)
        log_dir.mkdir(parents=True, exist_ok=True)
        tmp = result_path.with_suffix(".tmp")
        tmp.write_text(json.dumps(result, indent=2, sort_keys=True), encoding="utf-8")
        tmp.replace(result_path)
        with open(log_dir / LOG_NAME, "a", encoding="utf-8") as fh:
            fh.write(result["line"] + "\n")
    return result


def cli(args) -> int:
    """``hermes kanban boot-recovery``; exit 1 when something did not recover."""
    result = run(board=args.boot_board, dry_run=args.dry_run, lookback_hours=args.lookback_hours,
                 file_card=not args.no_card)
    if args.json:
        print(json.dumps(result, indent=2, sort_keys=True))
    else:
        print(result["line"])
        verb = "would resume" if result["dry_run"] else "resumed"
        for a in result["cards"]["actions"]:
            print(f"  {verb} {a['board']}/{a['task_id']}: {a['action']} ({a['reason']})")
        for c in result["cron_casualties"]:
            print(f"  cron casualty {c['profile']}/{c['name']} ({c['job_id']}) last ran {c['last_run_at']}")
        for u in result["unrecovered"]:
            print(f"  NOT RECOVERED {u['board']}/{u['task_id']}: {u['reason']}")
        for e in result["errors"]:
            print(f"  error {e['board']}/{e['task_id']}: {e['error']}")
    return 1 if (result["unrecovered"] or result["errors"]) else 0
