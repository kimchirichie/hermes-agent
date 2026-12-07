"""Park in-flight kanban runs as ``interrupted`` before a shutdown kills their workers.

A gateway restart or signal stop takes every kanban worker subprocess with it: the workers are
children of the dispatch host, and the shutdown's process sweep (``process_registry.kill_all``)
plus the gateway's own death end them mid-turn. Booked by the crash sweep, each of those deaths
became a ``crashed`` run — it charged the card's retry budget and could trip the circuit breaker,
so one gateway restart auto-blocked a dozen cards and re-ran work that was half finished.

Parking writes the honest record while the gateway is still alive to write it: the run ends
``interrupted``, the card returns to its retry lane, and ``consecutive_failures`` is untouched.
This is the kanban analogue of ``cron.scheduler.mark_running_jobs_interrupted``, which already
does exactly this for cron jobs at the same shutdown step.

Only runs THIS process is about to kill are parked: a run whose ``owner_admitted`` receipt names
another (possibly still live) process, or a plain dispatcher worker that is not a child of this
process, belongs to somebody else and is left alone.
"""

from __future__ import annotations

import logging
import os
from typing import Any, Callable, Optional

logger = logging.getLogger("gateway.kanban_shutdown_park")


def _kb():
    from hermes_cli import kanban_db as kb
    return kb


def _board_slugs() -> list[str]:
    """Live boards, default first; falls back to the default board when listing fails."""
    kb = _kb()
    try:
        from hermes_cli.kanban_db_boards import list_boards

        return [b.get("slug") or kb.DEFAULT_BOARD for b in list_boards(include_archived=False)]
    except Exception:
        return [kb.DEFAULT_BOARD]


def _owner_pid(conn, task_id: str, run_id: Optional[int]) -> Optional[int]:
    """The pid the run's ``owner_admitted`` receipt names, or None when the run has no receipt."""
    sql = (
        "SELECT payload FROM task_events WHERE task_id = ? AND kind = 'owner_admitted'"
        + (" AND run_id = ?" if run_id is not None else "")
        + " ORDER BY id DESC LIMIT 1"
    )
    params: tuple = (task_id, int(run_id)) if run_id is not None else (task_id,)
    row = conn.execute(sql, params).fetchone()
    if row is None:
        return None
    import json

    try:
        payload = json.loads(row["payload"])
    except (ValueError, TypeError):
        return None
    if not isinstance(payload, dict):
        return None
    raw = payload.get("pid")
    if raw is None:
        return None
    try:
        return int(raw)
    except (TypeError, ValueError):
        return None


def _is_child_of(pid: int, parent: int) -> bool:
    """True when *pid* is still a direct child of *parent* (a bare dispatcher worker of ours)."""
    try:
        import psutil

        return psutil.Process(pid).ppid() == parent
    except Exception:
        return False


def _owned_by_this_process(conn, row: Any, me: int) -> bool:
    """True when this gateway is the process that will kill the run's worker."""
    pid = _kb()._row_get(row, "worker_pid")
    try:
        worker_pid = int(pid)
    except (TypeError, ValueError):
        return False
    owner = _owner_pid(conn, row["id"], _kb()._row_get(row, "current_run_id"))
    if owner is not None:
        return owner == me
    return _is_child_of(worker_pid, me)


def park_run(
    conn, task_id: str, *, claim_lock: Any, pid: Optional[int], run_id: Optional[int], reason: str,
    expected_run_id: Optional[int] = None, error_text: Optional[str] = None,
    extra_payload: Optional[dict] = None,
) -> Optional[dict]:
    """Return one running card to its retry lane, run ``interrupted``, retry budget untouched.

    The one parking write, shared by the gateway's shutdown sweep and a worker that wraps up on
    its own (``kanban_park``). None when the claim moved on (another writer got there first).
    """
    kb = _kb()
    retry_status = kb._retry_status_for_run(conn, task_id, run_id)
    payload = {"pid": pid, "reason": reason, "retry_status": retry_status, "parked_before_shutdown": True}
    payload.update(extra_payload or {})
    error_text = error_text or (
        f"interrupted by {reason}: the gateway stopped while this run was in flight "
        "— parked before the worker was signalled, retry budget untouched"
    )
    sql = (
        "UPDATE tasks SET status = ?, claim_lock = NULL, claim_expires = NULL, worker_pid = NULL, "
        "worker_started_at = NULL, last_heartbeat_at = NULL "
        "WHERE id = ? AND status = 'running' AND claim_lock IS ?"
    )
    params: list = [retry_status, task_id, claim_lock]
    if expected_run_id is not None:
        sql += " AND current_run_id = ?"
        params.append(int(expected_run_id))
    with kb.write_txn(conn):
        if conn.execute(sql, params).rowcount != 1:
            return None
        ended = kb._end_run(
            conn, task_id, outcome="interrupted", status="interrupted", error=error_text, metadata=payload,
        )
        kb._append_event(conn, task_id, "interrupted", payload, run_id=ended)
    return {"task_id": task_id, "run_id": ended, "pid": pid, "retry_status": retry_status}


def _write_handoff(conn, task_id: str, handoff: str, *, run_id: Any = None,
                   keep_current_handoff: Optional[Callable[[str], str]] = None) -> bool:
    """The code-built handoff comment, written BEFORE the park and any signal. False on failure.

    ``keep_current_handoff``: a ``[handoff]`` comment the card's CURRENT run already wrote is kept
    and its body passed through that function, whose result is appended to it — so a gateway park
    adds the budget line instead of overwriting the worker's own account (§4.3). ``task_comments``
    has no run column, so the join is ``created_at >= task_runs.started_at`` for ``run_id``.
    """
    body = handoff
    if keep_current_handoff is not None and run_id is not None:
        existing = _current_run_handoff(conn, task_id, run_id)
        if existing is not None:
            body = keep_current_handoff(existing)
    try:
        _kb().add_comment(conn, task_id, author="gateway", body=f"[handoff] {body}")
        return True
    except Exception as exc:
        logger.warning("kanban park: handoff comment for %s failed (%s); parking anyway", task_id, exc)
        return False


_CURRENT_HANDOFF_SQL = (
    "SELECT c.body FROM task_comments c JOIN task_runs r ON r.id = ? "
    "WHERE c.task_id = ? AND c.created_at >= r.started_at AND c.body LIKE '[handoff]%' "
    "ORDER BY c.id DESC LIMIT 1"
)


def _current_run_handoff(conn, task_id: str, run_id: Any) -> Optional[str]:
    """The newest ``[handoff]`` comment written during run ``run_id``, else None."""
    import sqlite3

    try:
        row = conn.execute(_CURRENT_HANDOFF_SQL, (int(run_id), task_id)).fetchone()
    except (sqlite3.Error, OSError, ValueError, TypeError):  # no such run/table: keep the default
        return None
    if row is None:
        return None
    try:
        body = row["body"]
    except (IndexError, KeyError, TypeError):
        body = row[0]
    return body if isinstance(body, str) and body.strip() else None


def _park_board(conn, slug: str, me: int, reason: str, handoff: Optional[str] = None,
                keep_current_handoff: Optional[Callable[[str], str]] = None) -> list[dict]:
    kb = _kb()
    rows = conn.execute(
        "SELECT id, claim_lock, worker_pid, current_run_id FROM tasks "
        "WHERE status = 'running' AND worker_pid IS NOT NULL"
    ).fetchall()
    parked: list[dict] = []
    for row in rows:
        if not _owned_by_this_process(conn, row, me):
            continue
        run_id = kb._row_get(row, "current_run_id")
        extra = None
        if handoff is not None and not _write_handoff(
                conn, row["id"], handoff, run_id=run_id, keep_current_handoff=keep_current_handoff):
            extra = {"handoff_missing": True}
        done = park_run(
            conn, row["id"], claim_lock=row["claim_lock"], pid=int(kb._row_get(row, "worker_pid")),
            run_id=run_id, reason=reason, extra_payload=extra,
        )
        if done is not None:
            parked.append({"board": slug, **done})
    return parked


def count_owned_runs(owner_pid: Optional[int] = None, boards: Optional[list[str]] = None) -> int:
    """Running kanban runs this process owns, across live boards (what the board phase waits on)."""
    from hermes_cli import kanban_db_connect as kbc

    me = int(owner_pid or os.getpid())
    total = 0
    for slug in boards or _board_slugs():
        conn = None
        try:
            conn = kbc.connect(board=slug)
            rows = conn.execute(
                "SELECT id, worker_pid, current_run_id FROM tasks WHERE status = 'running' AND worker_pid IS NOT NULL"
            ).fetchall()
            total += sum(1 for row in rows if _owned_by_this_process(conn, row, me))
        except Exception as exc:
            logger.warning("kanban park: board %s not counted (%s)", slug, exc)
        finally:
            if conn is not None:
                try:
                    conn.close()
                except Exception:
                    pass
    return total


def _row_worker_alive(row: Any) -> bool:
    """True when the row's ``worker_pid`` is live AND still the worker that was spawned (§3 clause 2)."""
    from hermes_cli.kanban_db_dispatch import _worker_alive

    kb = _kb()
    try:
        pid = int(kb._row_get(row, "worker_pid"))
    except (TypeError, ValueError):
        return False
    return _worker_alive(pid, kb._row_get(row, "worker_started_at"))


def count_live_runs(owner_pid: Optional[int] = None, boards: Optional[list[str]] = None) -> dict[str, int]:
    """The §3 two-clause census over every live board, one pass: ``owned``, ``live``, ``union``.

    ``owned`` is today's count (``count_owned_runs``); ``live`` is every ``running`` card whose
    ``worker_pid`` passes ``_worker_alive`` — owned or not (r1 I6: kanban workers are detached and
    outlive the gateway that spawned them, so an owned-only count can read zero while a worker from
    a previous generation is mid-request). ``union`` is what phase 1 waits on: every owned run plus
    every live worker (§4.4 Change 2). A board that cannot be read is logged and skipped, never
    counted as zero silently.
    """
    from hermes_cli import kanban_db_connect as kbc

    me = int(owner_pid or os.getpid())
    owned = live = union = 0
    for slug in boards or _board_slugs():
        conn = None
        try:
            conn = kbc.connect(board=slug)
            rows = conn.execute(
                "SELECT id, worker_pid, worker_started_at, current_run_id FROM tasks "
                "WHERE status = 'running' AND worker_pid IS NOT NULL"
            ).fetchall()
            for row in rows:
                is_owned = _owned_by_this_process(conn, row, me)
                is_live = _row_worker_alive(row)
                owned += is_owned
                live += is_live
                union += bool(is_owned or is_live)
        except Exception as exc:
            logger.warning("kanban park: board %s not counted (%s)", slug, exc, exc_info=True)
        finally:
            if conn is not None:
                try:
                    conn.close()
                except Exception:  # closing a read connection we already finished with
                    logger.debug("kanban park: close of board %s failed", slug, exc_info=True)
    return {"owned": owned, "live": live, "union": union}


def signal_parked(parked: list[dict]) -> None:
    """SIGTERM the workers of runs that were just parked (the handoff and the park are already written).

    ``signal: False`` marks a park whose worker was already gone (a dead pid, or one
    ``_row_worker_alive`` proved recycled): the row is parked, but nothing is signalled — killing a
    recycled pid would hit a stranger.
    """
    import signal

    for item in parked:
        pid = item.get("pid")
        if not pid or item.get("signal", True) is False:
            continue
        try:
            os.kill(int(pid), signal.SIGTERM)
        except (ProcessLookupError, PermissionError, ValueError):
            pass


def park_owned_runs(
    reason: str, *, owner_pid: Optional[int] = None, boards: Optional[list[str]] = None,
    handoff: Optional[str] = None, keep_current_handoff: Optional[Callable[[str], str]] = None,
) -> list[dict]:
    """Park every in-flight kanban run this process is about to kill.

    ``reason`` names the stop for the board history ("gateway restart", "gateway shutdown").
    ``keep_current_handoff`` keeps a ``[handoff]`` the run itself wrote (see ``_write_handoff``).
    Returns one dict per parked run (``board``/``task_id``/``run_id``/``pid``/``retry_status``);
    empty when nothing was in flight. Never raises — a parking failure must not block a shutdown.
    """
    from hermes_cli import kanban_db_connect as kbc

    me = int(owner_pid or os.getpid())
    parked: list[dict] = []
    for slug in boards or _board_slugs():
        conn = None
        try:
            conn = kbc.connect(board=slug)
            parked.extend(_park_board(conn, slug, me, reason, handoff, keep_current_handoff))
        except Exception as exc:
            logger.warning("kanban park: board %s skipped (%s)", slug, exc)
        finally:
            if conn is not None:
                try:
                    conn.close()
                except Exception:
                    pass
    return parked


def park_owned_runs_best_effort(reason: str, handoff: Optional[str] = None,
                               keep_current_handoff: Optional[Callable[[str], str]] = None) -> list[dict]:
    """``park_owned_runs`` behind a blanket guard for the shutdown path."""
    try:
        return park_owned_runs(reason, handoff=handoff, keep_current_handoff=keep_current_handoff)
    except Exception as exc:
        logger.warning("kanban park: skipped (%s)", exc)
        return []


def park_all_running(reason: str, *, owner_pid: Optional[int] = None, boards: Optional[list[str]] = None,
                     handoff: Optional[str] = None,
                     keep_current_handoff: Optional[Callable[[str], str]] = None) -> dict[str, list[dict]]:
    """Count every live worker; park only the ones this process can signal (§4.4 Change 4).

    Returns ``{"parked": [...], "foreign": [{board, task_id, pid}]}``. A card whose live worker is
    NOT owned by this process is **never parked**: ``park_run`` would clear its ``worker_pid`` and
    set the card ``ready`` while the process is still alive, so the dispatcher would spawn a second
    worker in the same workspace (boot recovery's ``left_alone`` covers only ``status='running'``).
    Such a card is counted and logged, and left ``running`` with its ``worker_pid`` intact; boot
    keeps it ``left_alone``. A foreign card gets no handoff comment, because nothing about its run
    is ending here.

    An OWNED card is parked whether or not its worker is still alive — today's ``_park_board``
    does the same, and leaving an owned card ``running`` on a dead pid only reaches a reclaim at
    boot, without the handoff this sweep writes. Each parked item carries ``signal`` (the
    ``_row_worker_alive`` verdict), so ``signal_parked`` never SIGTERMs a dead or recycled pid.

    Only ordered callers use this; the flag-off shutdown keeps ``park_owned_runs`` (which silently
    skips foreign cards) so today's path is unchanged.
    """
    from hermes_cli import kanban_db_connect as kbc

    me = int(owner_pid or os.getpid())
    parked: list[dict] = []
    foreign: list[dict] = []
    for slug in boards or _board_slugs():
        conn = None
        try:
            conn = kbc.connect(board=slug)
            rows = conn.execute(
                "SELECT id, claim_lock, worker_pid, worker_started_at, current_run_id FROM tasks "
                "WHERE status = 'running' AND worker_pid IS NOT NULL"
            ).fetchall()
            kb = _kb()
            for row in rows:
                pid = kb._row_get(row, "worker_pid")
                alive = _row_worker_alive(row)
                owned = _owned_by_this_process(conn, row, me)
                if not alive and not owned:
                    continue  # a dead foreign pid is boot recovery's reclaim, not this sweep's park
                if not owned:
                    logger.warning(
                        "restart: foreign worker %s on %s/%s cannot be signalled; left running",
                        pid, slug, row["id"])
                    foreign.append({"board": slug, "task_id": row["id"], "pid": pid})
                    continue
                run_id = kb._row_get(row, "current_run_id")
                extra = None
                if handoff is not None and not _write_handoff(
                        conn, row["id"], handoff, run_id=run_id, keep_current_handoff=keep_current_handoff):
                    extra = {"handoff_missing": True}
                done = park_run(
                    conn, row["id"], claim_lock=row["claim_lock"], pid=int(pid),
                    run_id=run_id, reason=reason, extra_payload=extra,
                )
                if done is not None:
                    # An OWNED row is parked whether or not its worker is still alive: today's
                    # ``_park_board`` does the same, and a card left ``running`` on a dead pid only
                    # reaches a reclaim at boot with no handoff. ``signal`` carries liveness so a
                    # recycled pid is never SIGTERMed (``_row_worker_alive`` proves the identity).
                    parked.append({"board": slug, **done, "signal": alive})
        except Exception as exc:
            logger.warning("kanban park: board %s skipped (%s)", slug, exc, exc_info=True)
        finally:
            if conn is not None:
                try:
                    conn.close()
                except Exception:  # closing a write connection the park already finished with
                    logger.debug("kanban park: close of board %s failed", slug, exc_info=True)
    return {"parked": parked, "foreign": foreign}
