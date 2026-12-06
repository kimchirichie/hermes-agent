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


def _attempting_cron_targets(root: Path, since: float) -> set[str]:
    """``session_key``s of cron deliveries that were mid-send (state ``attempting``) since *since*.

    The delivery ledger's ``attempting`` state means "the send was started and its acknowledgement
    never arrived", so the platform MAY have the message. Cron rows carry ``cron:<platform>:<chat>``
    as their session key, which is exactly the target a refire would send to again. Read-only, and
    best-effort: an unreadable store answers "no evidence" — the other two checks still apply.
    """
    import sqlite3

    from hermes_cli.sqlite_safe_read import connect_tracked
    from sqlite_support import read_only_db_uri

    db = root / "state.db"
    if not db.is_file():
        return set()
    try:
        conn = connect_tracked(read_only_db_uri(db), uri=True, timeout=5, tracking_path=db)
    except sqlite3.Error:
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


def _delivery_evidence(job: dict, attempting: set[str]) -> str:
    """Why this casualty may have delivered already, or '' when nothing may have landed (§6.3, I5).

    Three independent signals, any one of which blocks a refire: a target acked with no delivery
    proof (``last_delivery_unverified``), a recorded delivery error (``last_delivery_error``), or a
    ledger row that was mid-send to one of this job's own targets (``attempting``).
    """
    if job.get("last_delivery_unverified"):
        return "delivery may have landed (unverified target)"
    if str(job.get("last_delivery_error") or "").strip():
        return "delivery may have landed (delivery error recorded)"
    if _deliver_session_keys(job) & attempting:
        return "delivery may have landed (send was mid-flight)"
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
    attempting = _attempting_cron_targets(root, since) if ordered else set()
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
        if ordered:
            why = _delivery_evidence(live, attempting)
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
    """One ``boot-resume`` line carrying the stopped restart's id (§10, §7.2's other artifact).

    The id comes from the journal itself: the ``request``/``force`` line the previous process wrote
    is the only durable link between the restart that stopped and this boot. No id => no line, so a
    first boot after a crash writes nothing and §7.2 settles nothing.
    """
    try:
        from gateway import restart_journal as journal

        restart_id = journal.latest_restart_id()
        if not restart_id:
            return
        # §7.2's settlement reads a `force` (or `boot-resume`) line with this id; the stop's own line is
        # written by the shutdown park below, so nothing here may assume one exists yet.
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
