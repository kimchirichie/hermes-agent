"""Boot-side recovery for a phased restart (C4): cron refire and one self-check line.

Runs after every boot when ``agent.restart_phased`` is on, once the new gateway is up and BEFORE
the kanban dispatcher opens (``_start_spawn_background_watchers``).

* Cards and chat sessions: ``hermes_cli.boot_recovery.run`` (C1), called once, in a thread.
* Local voice sessions are deliberately untouched: no marker at stop, no settle or continuation at
  boot. A lost voice turn behaves exactly as it did before this feature.
* Cron: jobs whose last run died to the shutdown are refired, staggered, capped, once. Capacity
  failures are never refired.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import time
from pathlib import Path
from typing import Any, Optional

logger = logging.getLogger("gateway.run")

REFIRED_NAME = "restart_cron_refired.json"
CRON_STAGGER_S = 90.0
CRON_CAP = 6
CRON_SOON_S = 600.0


def _state_dir() -> Path:
    from hermes_constants import get_default_hermes_root
    path = get_default_hermes_root() / "state"
    path.mkdir(parents=True, exist_ok=True)
    return path


def _read_json(path: Path) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return None


def _write_json(path: Path, payload: Any) -> None:
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(payload, indent=2, sort_keys=True), encoding="utf-8")
    tmp.replace(path)


def _profile_home(root: Path, profile: str) -> Path:
    return root if profile == "default" else root / "profiles" / profile


def _ro_connect(db: Path):
    """A tracked read-only connection to *db*, or None when it is absent or unopenable."""
    import sqlite3

    from hermes_cli.sqlite_safe_read import connect_tracked
    from sqlite_support import read_only_db_uri

    if not db.is_file():
        return None
    try:
        return connect_tracked(read_only_db_uri(db), uri=True, timeout=5, tracking_path=db)
    except sqlite3.Error:
        return None


def _attempting_cron_targets(home: Path, since: float) -> set[str]:
    """``session_key``s of cron deliveries that were mid-send (state ``attempting``) since *since*.

    The delivery ledger's ``attempting`` state means "the send was started and its acknowledgement
    never arrived", so the platform MAY have the message. Cron rows carry ``cron:<platform>:<chat>``
    as their session key, which is exactly the target a refire would send to again. *home* is the
    profile home whose ``state.db`` holds that ledger (the launch root for the default profile).
    Read-only, and best-effort: an unreadable store answers "no evidence" — the other checks apply.
    """
    import sqlite3

    conn = _ro_connect(home / "state.db")
    if conn is None:
        return set()
    try:
        rows = conn.execute(
            "SELECT session_key FROM delivery_obligations WHERE state = 'attempting' "
            "AND session_key LIKE 'cron:%' AND updated_at >= ?", (float(since),)).fetchall()
        return {str(row[0]) for row in rows if row and row[0]}
    except sqlite3.Error:  # no ledger in this store yet, or a shape this build does not know
        logger.debug("delivery ledger read failed", exc_info=True)
        return set()
    finally:
        conn.close()


def _last_execution_delivery(home: Path, job_id: str) -> Optional[dict]:
    """The job's newest attempt as ``{"execution_id", "delivery_outcome"}``, or None.

    ``delivery_outcome`` is the firer's own record of what it did with the outward send; the
    shutdown tail books ``not_attempted`` when no send was ever started (see
    ``cron.scheduler_bookkeeping.finish_interrupted_run``). Best-effort: an unreadable ledger
    answers None, which is "no proof" and therefore no refire.
    """
    import sqlite3

    conn = _ro_connect(home / "cron" / "executions.db")
    if conn is None:
        return None
    try:
        # A ``missed`` row is the due scan's note about slots it skipped, not an attempt
        # (``cron.executions.live_inflight_execution`` makes the same exclusion): it must not
        # mask the run the shutdown actually cut.
        row = conn.execute(
            "SELECT id, delivery_outcome FROM executions WHERE job_id=? AND status != 'missed' "
            "ORDER BY julianday(claimed_at) DESC, claimed_at DESC, id DESC LIMIT 1",
            (str(job_id),)).fetchone()
        if row is None:
            return None
        return {"execution_id": str(row[0]), "delivery_outcome": row[1]}
    except sqlite3.Error:
        logger.debug("cron executions ledger read failed", exc_info=True)
        return None
    finally:
        conn.close()


def _queued_delivery_status(home: Path, execution_id: str) -> Optional[str]:
    """The delivery queue's status for *execution_id* (live row or tombstone), else None.

    A restart-safe worker hands its send to ``cron.delivery_queue`` under the execution id; the
    replacement gateway's drain performs it after boot. Any row — ``pending`` included — is a
    durable send for this run, never proof that nothing went out.
    """
    import sqlite3

    conn = _ro_connect(home / "cron" / "deliveries.db")
    if conn is None:
        return None
    try:
        row = conn.execute(
            "SELECT status FROM deliveries WHERE execution_id=?", (str(execution_id),)).fetchone()
        if row is None:
            row = conn.execute(
                "SELECT terminal_status FROM delivery_tombstones WHERE execution_id=?",
                (str(execution_id),)).fetchone()
        return None if row is None else str(row[0])
    except sqlite3.Error:
        logger.debug("cron delivery queue read failed", exc_info=True)
        return None
    finally:
        conn.close()


def _lane_is_local(job: dict) -> bool:
    """True when NEITHER delivery lane of the job names an outward destination.

    Both lanes matter: the interrupted run's notice goes out through ``failure_deliver`` when the
    job sets one, so ``deliver: local`` alone is not proof that nothing could be sent. Only a job
    whose normal AND failure lanes are ``local`` cannot duplicate a message. A lane that NAMES a
    destination (``origin``, ``all``, ``telegram:<chat>``) whose targets do not resolve here is not
    the same fact: the platform may have been loaded, or the origin present, when the run fired, so
    an empty resolution is "no proof", never "nothing was sent".
    """
    try:
        from cron.scheduler_delivery import _delivery_lane_value, _normalize_deliver_value

        return all(_normalize_deliver_value(_delivery_lane_value(job, for_failure=for_failure))
                   == "local" for for_failure in (False, True))
    except Exception:  # an unreadable lane is not proof either
        logger.debug("cron delivery lane read failed", exc_info=True)
        return False


def _deliver_session_keys(job: dict) -> set[str]:
    """The ledger session keys a job's ``deliver`` targets would use (``cron:<platform>:<chat>[:thread]``)."""
    try:
        from cron.scheduler_delivery import _resolve_delivery_targets

        targets = _resolve_delivery_targets(job)
    except Exception:  # an unresolvable target is no evidence of a landed send
        logger.debug("cron delivery target resolution failed", exc_info=True)
        return set()
    keys = set()
    for target in targets:
        platform = str(target.get("platform") or "").strip().lower()
        chat = str(target.get("chat_id") or "").strip()
        if not platform or not chat:
            continue
        key = f"cron:{platform}:{chat}"
        if target.get("thread_id"):
            key += f":{target['thread_id']}"
        keys.add(key)
    return keys


def _delivery_evidence(job: dict, attempting: set[str], *, home: Path) -> str:
    """Why this casualty may have delivered already, or '' when it is PROVEN nothing was sent.

    §6.3 / I5: a refire may only happen on positive proof that nothing left the process, because
    the send that did land looks exactly like one that never ran — the job's
    ``last_delivery_unverified``/``last_delivery_error`` are empty for a verified send
    (``cron/scheduler_delivery.py``), and the stop books every casualty ``error`` regardless.

    Signals, any one of which blocks the refire:

    * a target acked with no delivery proof (``last_delivery_unverified``);
    * a recorded delivery error (``last_delivery_error``);
    * a ledger row that was mid-send to one of this job's own targets (``attempting``);
    * a ``cron.delivery_queue`` row for the last execution — a restart-safe worker's send is
      durable and the replacement gateway's drain performs it after boot;
    * a last execution whose own ``delivery_outcome`` is not ``not_attempted``, which the shutdown
      tail (``cron.scheduler_bookkeeping.finish_interrupted_run``) books from the run's
      ``delivery_attempted``. No execution row at all is no proof either.

    The early "nothing to send" answer needs the job's lanes to BE ``local``, not merely to resolve
    to no target here: an ``origin``/``all``/platform target that does not resolve in this process
    may have resolved when the run fired, so it falls through to the execution record instead of
    being read as proof. That record is authoritative either way — it is the firer's own account.
    """
    if job.get("last_delivery_unverified"):
        return "delivery may have landed (unverified target)"
    if str(job.get("last_delivery_error") or "").strip():
        return "delivery may have landed (delivery error recorded)"
    keys = _deliver_session_keys(job)
    if keys & attempting:
        return "delivery may have landed (send was mid-flight)"
    if _lane_is_local(job):
        return ""  # no outward destination in either lane: a refire cannot duplicate a message
    from cron.scheduler_bookkeeping import NOT_ATTEMPTED

    last = _last_execution_delivery(home, str(job.get("id") or ""))
    if last is None:
        return "delivery may have landed (no execution record)"
    queued = _queued_delivery_status(home, last["execution_id"])
    if queued is not None:
        return f"delivery may have landed (queued send {queued})"
    if last.get("delivery_outcome") != NOT_ATTEMPTED:
        return "delivery may have landed (no proof the send never started)"
    return ""


def refire_cron_casualties(casualties: list[dict], *, root: Path, stagger_s: float = CRON_STAGGER_S,
                           cap: int = CRON_CAP, now: Optional[float] = None,
                           ordered: bool = False, since: Optional[float] = None) -> dict[str, Any]:
    """Pick the casualties that may refire now. Returns ``{refire: [...], skipped: {job: why}}``; the
    caller fires them staggered. A job that already refired for a previous boot and died again is
    reported, not refired (loop guard).

    ``ordered`` (``agent.restart_ordered``) adds the delivery-evidence rule (§6.3, r1 I5): a job
    whose own delivery record cannot prove that nothing landed is reported, never refired, so a
    partial outward send cannot be delivered twice. Flag off keeps today's plan exactly.
    """
    from datetime import datetime
    now = time.time() if now is None else now
    since = float(since) if since is not None else now - 6 * 3600
    previous = set(_read_json(_state_dir() / REFIRED_NAME) or [])
    attempting_by_home: dict[Path, set[str]] = {}
    refire: list[dict] = []
    skipped: dict[str, str] = {}
    for job in casualties:
        key = f"{job['profile']}/{job['job_id']}"
        if key in previous:
            skipped[key] = "died to a restart twice in a row"
            continue
        if len(refire) >= cap:
            skipped[key] = "cap per boot"
            continue
        home = _profile_home(root, job["profile"])
        try:
            from cron.jobs import get_job, use_cron_store
            with use_cron_store(home):
                live = get_job(job["job_id"])
        except Exception as exc:
            skipped[key] = f"unreadable: {type(exc).__name__}"
            continue
        if not live or not live.get("enabled", True) or live.get("state") in ("paused", "completed"):
            skipped[key] = "paused or gone"
            continue
        if ordered:
            if home not in attempting_by_home:
                attempting_by_home[home] = _attempting_cron_targets(home, since)
            why = _delivery_evidence(live, attempting_by_home[home], home=home)
            if why:
                skipped[key] = why
                continue
        nxt = live.get("next_run_at")
        try:
            if nxt and 0 <= datetime.fromisoformat(str(nxt)).timestamp() - now < CRON_SOON_S:
                skipped[key] = "due within 10 minutes anyway"
                continue
        except ValueError:
            pass
        refire.append(job)
    _write_json(_state_dir() / REFIRED_NAME, sorted(f"{j['profile']}/{j['job_id']}" for j in refire))
    return {"refire": refire, "skipped": skipped}


async def fire_staggered(plan: dict[str, Any], *, root: Path, stagger_s: float = CRON_STAGGER_S) -> int:
    from cron.jobs import trigger_job, use_cron_store
    fired = 0
    for i, job in enumerate(plan["refire"]):
        if i:
            await asyncio.sleep(stagger_s)
        try:
            with use_cron_store(_profile_home(root, job["profile"])):
                if trigger_job(job["job_id"]) is not None:
                    fired += 1
        except Exception as exc:
            logger.warning("Cron refire of %s/%s failed: %s", job["profile"], job["job_id"], exc)
            plan["skipped"][f"{job['profile']}/{job['job_id']}"] = f"refire failed: {type(exc).__name__}"
    return fired


def count_handoff_missing(since: int) -> int:
    """Interrupted events in the lookback that carry ``handoff_missing`` (a park whose comment failed)."""
    from hermes_cli.boot_recovery import _open_ro, discover_boards
    total = 0
    for _slug, path in discover_boards("all"):
        try:
            conn = _open_ro(path)
        except Exception:
            continue
        try:
            total += sum(1 for r in conn.execute(
                "SELECT payload FROM task_events WHERE kind='interrupted' AND created_at >= ?", (since,))
                if '"handoff_missing": true' in str(r[0]).lower() or '"handoff_missing":true' in str(r[0]).lower())
        except Exception:
            pass
        finally:
            conn.close()
    return total


def self_check_line(result: dict[str, Any], cron_fired: int, handoff_missing: int,
                    guard: str) -> str:
    c = result["cards"]
    waiting = ",".join(f"{k}:{v}" for k, v in sorted(c["waiting"].items())) or "none"
    return (f"boot-recovery: cards interrupted={c['interrupted']} resumed={c['resumed']} waiting={sum(c['waiting'].values())}({waiting}) "
            f"sessions resumed={result['sessions']['resumed']} crons refired={cron_fired} "
            f"handoff_missing={handoff_missing} guard={guard}")


def failures(result: dict[str, Any], handoff_missing: int, guard: str, plan: dict[str, Any]) -> list[dict]:
    items: list[dict] = []
    if handoff_missing:
        items.append({"board": "-", "task_id": "handoffs", "reason": f"{handoff_missing} park(s) without a handoff comment"})
    if guard != "ok":
        items.append({"board": "-", "task_id": "restart-loop-guard", "reason": "auto-resume guard tripped"})
    items += [{"board": "-", "task_id": k, "reason": f"cron not refired: {why}"}
              for k, why in plan["skipped"].items() if why.startswith("refire failed")]
    return items


def _append_line(path: Path, line: str) -> None:
    with open(path, "a", encoding="utf-8") as fh:
        fh.write(line + "\n")


async def run_phased_boot_recovery(runner) -> str:
    """The whole boot sweep; never raises (a failing sweep files its own card). Returns the result line."""
    from hermes_cli import boot_recovery as br
    from hermes_constants import get_default_hermes_root
    line = "boot-recovery: sweep did not run"
    ordered = bool(getattr(getattr(runner, "_restart_phase_settings", None), "ordered", False))
    try:
        now = time.time()
        since = int(now - br.DEFAULT_LOOKBACK_HOURS * 3600)
        result = await asyncio.to_thread(br.run, file_card=False)
        root = get_default_hermes_root()
        if ordered:
            # §6.3: the narrow shutdown match and the delivery-evidence refire rule are ordered-only,
            # so the flag-off boot scans and refires exactly as today.
            result["cron_casualties"] = await asyncio.to_thread(br.scan_cron, root, since, ordered=True)
        plan = refire_cron_casualties(result["cron_casualties"], root=root, ordered=ordered, since=since)
        fired = await fire_first_then_stagger(plan, root)
        handoff_missing = await asyncio.to_thread(count_handoff_missing, since)
        guard = "tripped" if getattr(runner, "_restart_loop_guard_tripped", False) else "ok"
        line = self_check_line(result, fired, handoff_missing, guard)
        bad = failures(result, handoff_missing, guard, plan)
        unrecovered = list(result["unrecovered"]) + bad
        if ordered:
            _journal_boot_resume(result, fired, plan)
        if unrecovered or result["errors"]:
            await asyncio.to_thread(br._file_card, unrecovered, result["errors"], now)
        logger.info(line)
        log_dir = Path(os.environ.get("HERMES_HOME", str(root))) / "logs"
        log_dir.mkdir(parents=True, exist_ok=True)
        await asyncio.to_thread(_append_line, log_dir / br.LOG_NAME, line)
    except Exception as exc:
        logger.exception("Boot recovery sweep failed")
        try:
            await asyncio.to_thread(br._file_card, [], [{"board": "-", "task_id": "boot-recovery", "error": f"sweep threw {type(exc).__name__}: {exc}"}], time.time())
        except Exception:
            logger.exception("Boot recovery could not file its failure card")
    return line


def _journal_boot_resume(result: dict[str, Any], fired: int, plan: dict[str, Any]) -> None:
    """One ``boot-resume`` line for the restart that actually stopped this gateway (§10, §7.2).

    The id comes from the journal itself: the ``force`` line the stopping process wrote is the only
    durable link between that restart and this boot. ``latest_restart_id()`` is the newest id EVER
    written, so it is only this boot's restart when that id carries a ``force`` line (the stop
    happened) and no ``boot-resume`` line yet (this is the first boot since it). A boot after a
    crash, after a plain non-restart shutdown, or a second boot of the same restart writes nothing —
    otherwise §7.2's settlement would see a fresh line for an id that never stopped this process.
    """
    try:
        from gateway import restart_journal as journal

        restart_id = journal.latest_restart_id()
        if not restart_id:
            return
        if not journal.has_line(restart_id, ("force",)) or journal.has_line(restart_id, ("boot-resume",)):
            return
        cards = result.get("cards") or {}
        journal.write("boot-resume", restart_id, cron_refired=fired,
                      cron_skipped=len(plan.get("skipped") or {}),
                      cards_resumed=cards.get("resumed"),
                      left_alone=cards.get("left_alone_live_worker"))
    except Exception:
        logger.debug("restart journal boot-resume line failed", exc_info=True)


async def fire_first_then_stagger(plan: dict[str, Any], root: Path) -> int:
    """Fire the first refire now and the rest staggered in the background, so boot is never held."""
    if not plan["refire"]:
        return 0
    asyncio.get_running_loop().create_task(fire_staggered(plan, root=root))
    return len(plan["refire"])
