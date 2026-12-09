"""Boot-side recovery for a phased restart (C4): cron refire and one self-check line.

Runs after every boot when ``agent.restart_phased`` is on, once the new gateway is up and BEFORE
the kanban dispatcher opens (``_start_spawn_background_watchers``).

* Cards and chat sessions: ``hermes_cli.boot_recovery.run`` (C1), called once, in a thread.
* Local voice sessions are untouched with ``agent.restart_ordered`` off: no marker at stop, no settle
  or continuation at boot. With it on (``resume_ordered_sessions``) a lost turn on a session this
  restart stopped is settled and exactly one resume turn is scheduled; an idle overnight voice
  session is resumed from its durable record (``gateway.restart_voice``).
* Cron: jobs whose last run died to the shutdown are refired, staggered, capped, once. Capacity
  failures are never refired.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import sqlite3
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


def refire_cron_casualties(casualties: list[dict], *, root: Path, stagger_s: float = CRON_STAGGER_S,
                           cap: int = CRON_CAP, now: Optional[float] = None) -> dict[str, Any]:
    """Pick the casualties that may refire now. Returns ``{refire: [...], skipped: {job: why}}``; the
    caller fires them staggered. A job that already refired for a previous boot and died again is
    reported, not refired (loop guard)."""
    from datetime import datetime
    now = time.time() if now is None else now
    previous = set(_read_json(_state_dir() / REFIRED_NAME) or [])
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
        try:
            from cron.jobs import get_job, use_cron_store
            with use_cron_store(_profile_home(root, job["profile"])):
                live = get_job(job["job_id"])
        except Exception as exc:
            skipped[key] = f"unreadable: {type(exc).__name__}"
            continue
        if not live or not live.get("enabled", True) or live.get("state") in ("paused", "completed"):
            skipped[key] = "paused or gone"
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


def _ordered(runner) -> bool:
    return bool(getattr(getattr(runner, "_restart_phase_settings", None), "ordered", False))


def repair_handoff_missing(since: int) -> tuple[int, int]:
    """Write the code-built handoff for every park whose comment failed (§7.1 Change 2).

    Returns ``(repaired, still_missing)``. A park is repaired once: a ``[handoff]`` comment on the
    card newer than the park means it already carries an account of where it stopped.
    """
    from gateway.restart_phases import FORCE_HANDOFF
    from hermes_cli import kanban_db as kb
    from hermes_cli.boot_recovery import _open_ro, _open_rw, discover_boards
    repaired = still_missing = 0
    for _slug, path in discover_boards("all"):
        try:
            ro = _open_ro(path)
            try:
                missing = [(r[0], int(r[1])) for r in ro.execute(
                    "SELECT task_id, created_at, payload FROM task_events WHERE kind='interrupted' AND created_at >= ?",
                    (since,)) if '"handoff_missing": true' in str(r[2]).lower() or '"handoff_missing":true' in str(r[2]).lower()]
            finally:
                ro.close()
        except (OSError, sqlite3.Error) as exc:
            logger.warning("handoff repair: board %s unreadable (%s)", path, exc)
            continue
        if not missing:
            continue
        try:
            rw = _open_rw(path)
        except (OSError, sqlite3.Error) as exc:
            logger.warning("handoff repair: board %s not writable (%s)", path, exc)
            still_missing += len(missing)
            continue
        try:
            for task_id, parked_at in missing:
                try:
                    if rw.execute("SELECT 1 FROM task_comments WHERE task_id=? AND created_at>=? AND body LIKE '[handoff]%' LIMIT 1",
                                  (task_id, parked_at)).fetchone():
                        continue
                    kb.add_comment(rw, task_id, author="gateway", body=f"[handoff] {FORCE_HANDOFF}")
                    repaired += 1
                except (OSError, sqlite3.Error, ValueError) as exc:
                    logger.warning("handoff repair for %s failed: %s", task_id, exc)
                    still_missing += 1
        finally:
            rw.close()
    return repaired, still_missing


def settle_unknown_admissions(runner, restart: dict, now: float) -> list[dict]:
    """Settle ``unknown`` admissions the stop of THIS restart left behind (§7.2).

    Settled only when the row's ``owner_epoch`` is the epoch the stopping instance journalled for
    that profile in a ``force``/``stop`` line of this ``restart_id`` and that line is inside the
    auto-continue freshness window. The admission settles ``interrupted`` (never replayed; a
    transcript notice commits with it) and its session is marked ``resume_pending`` so the normal
    boot path schedules ONE turn. Anything else stays ``unknown`` for a human.
    """
    from agent.turn_failure_copy import AUTOMATION_INTERRUPTED_NOTICE
    from gateway.session_authorities import all_authorities
    from gateway.session_authority import admission_row
    from persistence.core.errors import AuthorityRefusal

    window = _freshness_window()
    stopped: dict[str, set[int]] = {}
    for stop in restart.get("stops", []):
        if window > 0 and now - float(stop.get("t") or 0) > window:
            continue
        for profile, epoch in (stop.get("epochs") or {}).items():
            stopped.setdefault(str(profile), set()).add(int(epoch))
    settled: list[dict] = []
    for authority in all_authorities(runner):
        epochs = stopped.get(str(authority.profile_id))
        if not epochs:
            continue
        store = authority.persistence
        for row in map(admission_row, store.admissions.list_unknown()):
            if row.get("owner_epoch") not in epochs:
                continue
            try:
                store.admissions.resolve_unknown(epoch=authority.epoch, admission_id=row["admission_id"],
                                                 generation=row["generation"], notice=AUTOMATION_INTERRUPTED_NOTICE)
            except AuthorityRefusal as exc:
                logger.warning("restart settlement: admission %s left unknown: %s", row["admission_id"], exc.reason)
                continue
            entry = runner.session_store.lookup_by_session_id(row["target_session_id"])
            if entry is not None:
                runner.session_store.mark_resume_pending(entry.session_key, "restart_interrupted")
            settled.append({"profile": str(authority.profile_id), "session_id": row["target_session_id"],
                            "admission_id": row["admission_id"]})
    return settled


def resume_voice_sessions(runner, restart_id: Optional[str]) -> int:
    """Mark the stop-time voice intent's sessions ``resume_pending`` (§7.3 Change 3).

    The intent is claimed (read and deleted) in one step, so a boot loop cannot stack turns; the
    existing ``_schedule_resume_pending_sessions`` then runs exactly one synthesized turn per marked
    session and the turn runner prepends the reason-aware recovery note. An intent that names another
    ``restart_id`` is dropped without resuming.
    """
    from gateway import restart_voice
    marked = 0
    for intent in restart_voice.claim_intents():
        if restart_id is None or intent.get("restart_id") != restart_id:
            continue
        key = intent.get("session_key") or ""
        if not key:
            entry = runner.session_store.lookup_by_session_id(intent.get("session_id") or "")
            key = entry.session_key if entry is not None else ""
        if key and runner.session_store.mark_resume_pending(key, "restart_interrupted"):
            marked += 1
    return marked


def _freshness_window() -> float:
    try:
        from gateway.session_lifecycle import auto_continue_freshness_window
        return float(auto_continue_freshness_window())
    except (ImportError, OSError, TypeError, ValueError):
        return 3600.0


def resume_ordered_sessions(runner, now: Optional[float] = None) -> dict[str, Any]:
    """Boot step under ``agent.restart_ordered``: settle, mark voice sessions, journal ``boot-resume``.

    Runs BEFORE ``_schedule_resume_pending_sessions`` so the one scheduling pass that already exists
    picks up every session this adds. A restart already journalled ``boot-resume`` is not resumed
    again. Never raises.
    """
    from gateway import restart_journal
    out: dict[str, Any] = {"settled": 0, "voice": 0, "restart_id": None}
    if not _ordered(runner):
        return out
    clock = time.time() if now is None else now
    try:
        restart = restart_journal.last_restart(clock, lookback_s=max(3600.0, _freshness_window()))
        if restart is None or restart["resumed"] or not restart["stops"]:
            return out
        out["restart_id"] = restart["restart_id"]
        out["settled"] = len(settle_unknown_admissions(runner, restart, clock))
        out["voice"] = resume_voice_sessions(runner, restart["restart_id"])
        restart_journal.record("boot-resume", restart["restart_id"], settled=out["settled"], voice=out["voice"],
                               pid=os.getpid())
    except Exception:
        logger.exception("ordered restart resume failed; sessions stay resume-pending for the next message")
    return out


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
    try:
        now = time.time()
        since = int(now - br.DEFAULT_LOOKBACK_HOURS * 3600)
        result = await asyncio.to_thread(br.run, file_card=False)
        root = get_default_hermes_root()
        plan = refire_cron_casualties(result["cron_casualties"], root=root)
        fired = await fire_first_then_stagger(plan, root)
        if _ordered(runner):
            repaired, handoff_missing = await asyncio.to_thread(repair_handoff_missing, since)
            if repaired:
                logger.info("boot-recovery: repaired %d handoff(s) that failed at park", repaired)
        else:
            handoff_missing = await asyncio.to_thread(count_handoff_missing, since)
        guard = "tripped" if getattr(runner, "_restart_loop_guard_tripped", False) else "ok"
        line = self_check_line(result, fired, handoff_missing, guard)
        bad = failures(result, handoff_missing, guard, plan)
        unrecovered = list(result["unrecovered"]) + bad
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


async def fire_first_then_stagger(plan: dict[str, Any], root: Path) -> int:
    """Fire the first refire now and the rest staggered in the background, so boot is never held."""
    if not plan["refire"]:
        return 0
    asyncio.get_running_loop().create_task(fire_staggered(plan, root=root))
    return len(plan["refire"])
