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
INTENT_NAME = "restart_resume_intent.json"
CRON_STAGGER_S = 90.0
CRON_CAP = 6
CRON_SOON_S = 600.0
# §7.3: at most this many profiles' voice intents are carried through one restart.
VOICE_INTENT_CAP = 4
DEFAULT_VOICE_INTENT_MAX_AGE = 43200.0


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


def _interrupted_events_missing_handoff(conn, since: int) -> list[tuple[str, int]]:
    """``(task_id, created_at)`` of interrupted events in the lookback carrying ``handoff_missing``."""
    try:
        rows = conn.execute(
            "SELECT task_id, payload, created_at FROM task_events WHERE kind='interrupted' AND created_at >= ?",
            (since,)).fetchall()
    except Exception:  # a schema-less stub: no events to repair
        logger.debug("handoff repair: interrupted-event scan failed", exc_info=True)
        return []
    found = []
    for row in rows:
        payload = str(row["payload"] or "").lower()
        if '"handoff_missing": true' in payload or '"handoff_missing":true' in payload:
            found.append((str(row["task_id"]), int(row["created_at"])))
    return found


def _has_handoff_since(conn, task_id: str, since_ts: int) -> bool:
    """True when *task_id* already carries a ``[handoff]`` comment written at/after *since_ts*.

    The park writes the handoff BEFORE the ``interrupted`` event, so a card whose write failed has
    no handoff at or after that event. A repair writes one, and the next boot then sees it here and
    leaves it alone — the repair is idempotent per park, never one comment per boot.
    """
    try:
        row = conn.execute(
            "SELECT 1 FROM task_comments WHERE task_id=? AND body LIKE '[handoff]%' AND created_at >= ? LIMIT 1",
            (task_id, since_ts)).fetchone()
    except Exception:  # unreadable comments: "cannot prove a handoff exists" is the safe answer
        logger.debug("handoff repair: handoff-presence read failed for %s", task_id, exc_info=True)
        return False
    return row is not None


def repair_handoff_missing(since: int) -> dict[str, Any]:
    """§7.1.2 — write the handoff a failed park left missing, instead of only reporting it.

    A park whose comment write failed still parked the card, with ``handoff_missing`` in the
    ``interrupted`` event. Boot writes the same code-built handoff the forced path would have
    written (:data:`gateway.restart_phases.FORCE_HANDOFF`) and only the writes that also fail are
    left for the count. ``{"repaired": [task ids], "failed": [task ids]}``; never raises.
    """
    from gateway.restart_phases import FORCE_HANDOFF
    from hermes_cli import kanban_db as kb
    from hermes_cli.boot_recovery import _open_ro, _open_rw, discover_boards

    repaired: list[str] = []
    failed: list[str] = []
    for _slug, path in discover_boards("all"):
        try:
            ro = _open_ro(path)
        except Exception:  # an unopenable board cannot be repaired, and must not stop the others
            logger.debug("handoff repair: board %s not readable", path, exc_info=True)
            continue
        try:
            pending = [(tid, ts) for tid, ts in _interrupted_events_missing_handoff(ro, since)
                       if not _has_handoff_since(ro, tid, ts)]
        finally:
            ro.close()
        if not pending:
            continue
        try:
            rw = _open_rw(path)
        except Exception as exc:  # read-only board (a foreign owner, a lock): report, never raise
            logger.warning("handoff repair: board %s not writable (%s)", path, exc, exc_info=True)
            failed.extend(tid for tid, _ts in pending)
            continue
        try:
            for tid, _ts in pending:
                try:
                    kb.add_comment(rw, tid, author="gateway", body=f"[handoff] {FORCE_HANDOFF}")
                    repaired.append(tid)
                except Exception as exc:  # a missing card, a locked board: report it, do not raise
                    logger.warning("handoff repair: write for %s failed (%s)", tid, exc, exc_info=True)
                    failed.append(tid)
        finally:
            rw.close()
    if repaired:
        logger.info("boot-recovery: repaired %d missing restart handoff(s): %s",
                    len(repaired), ", ".join(repaired[:10]))
    return {"repaired": repaired, "failed": failed}


def count_handoff_missing(since: int, *, skip_task_ids: Optional[set[str]] = None) -> int:
    """Interrupted events in the lookback that carry ``handoff_missing`` (a park whose comment failed).

    *skip_task_ids* are the cards a boot repair has already given a handoff; their event still says
    ``handoff_missing`` (it is the record of the failed write), so only the cards the repair could
    not fix count toward the self-check line and the failure card (§7.1.2).
    """
    from hermes_cli.boot_recovery import _open_ro, discover_boards
    skip = skip_task_ids or set()
    total = 0
    for _slug, path in discover_boards("all"):
        try:
            conn = _open_ro(path)
        except Exception:  # an unopenable board contributes no count, and must not stop the sweep
            logger.debug("handoff count: board %s not readable", path, exc_info=True)
            continue
        try:
            total += sum(1 for r in conn.execute(
                "SELECT task_id, payload FROM task_events WHERE kind='interrupted' AND created_at >= ?", (since,))
                if str(r["task_id"]) not in skip
                and ('"handoff_missing": true' in str(r["payload"]).lower()
                     or '"handoff_missing":true' in str(r["payload"]).lower()))
        except Exception:  # a schema-less stub: it has no interrupted events to count
            logger.debug("handoff count: event scan failed on %s", path, exc_info=True)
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
        if ordered:
            # §7.1.2: repair before the count — a park whose comment write failed gets the code-built
            # handoff now, so the self-check line counts only what the repair could not fix. Flag off
            # keeps today's report-only scan.
            repaired = await asyncio.to_thread(repair_handoff_missing, since)
            handoff_missing = await asyncio.to_thread(
                count_handoff_missing, since, skip_task_ids=set(repaired["repaired"]))
        else:
            repaired = {"repaired": [], "failed": []}
            handoff_missing = await asyncio.to_thread(count_handoff_missing, since)
        guard = "tripped" if getattr(runner, "_restart_loop_guard_tripped", False) else "ok"
        line = self_check_line(result, fired, handoff_missing, guard)
        bad = failures(result, handoff_missing, guard, plan)
        unrecovered = list(result["unrecovered"]) + bad
        restart_id = _journal_boot_resume(result, fired, plan) if ordered else None
        if ordered:
            # §7.2/§7.3 resume, after adapters are up and before dispatch opens: the boot-resume
            # line names the restart that stopped the previous process, and both settlements key on
            # it. Neither raises; a failure leaves the row/entry for a person or the next boot.
            if restart_id:
                try:
                    await settle_unknown_admissions(runner, restart_id)
                except Exception:
                    logger.warning("restart: unknown-admission settlement failed", exc_info=True)
                try:
                    await settle_resume_intent(runner, restart_id)
                except Exception:
                    logger.warning("restart: voice resume intent settlement failed", exc_info=True)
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


def _journal_boot_resume(result: dict[str, Any], fired: int, plan: dict[str, Any]) -> Optional[str]:
    """One ``boot-resume`` line for the restart that actually stopped this gateway (§10, §7.2).

    The id comes from the journal itself: the ``force`` line the stopping process wrote is the only
    durable link between that restart and this boot. ``latest_restart_id()`` is the newest id EVER
    written, so it is only this boot's restart when that id carries a ``force`` line (the stop
    happened) and no ``boot-resume`` line yet (this is the first boot since it). A boot after a
    crash, after a plain non-restart shutdown, or a second boot of the same restart writes nothing —
    otherwise §7.2's settlement would see a fresh line for an id that never stopped this process.

    Returns the id this boot resumed for (the caller settles §7.2/§7.3 against it), else None.
    """
    try:
        from gateway import restart_journal as journal

        restart_id = journal.latest_restart_id()
        if not restart_id:
            return None
        if not journal.has_line(restart_id, ("force",)) or journal.has_line(restart_id, ("boot-resume",)):
            return None
        cards = result.get("cards") or {}
        journal.write("boot-resume", restart_id, cron_refired=fired,
                      cron_skipped=len(plan.get("skipped") or {}),
                      cards_resumed=cards.get("resumed"),
                      left_alone=cards.get("left_alone_live_worker"))
        return restart_id
    except Exception:
        logger.debug("restart journal boot-resume line failed", exc_info=True)
        return None


async def fire_first_then_stagger(plan: dict[str, Any], root: Path) -> int:
    """Fire the first refire now and the rest staggered in the background, so boot is never held."""
    if not plan["refire"]:
        return 0
    asyncio.get_running_loop().create_task(fire_staggered(plan, root=root))
    return len(plan["refire"])


# ── §7.3: the overnight voice session ──────────────────────────────────────────────────────────
#
# The live-voice registry (``gateway.active_voice``) is process-local by design: a restart drops
# the microphone with it. An IDLE voice session has no turn in flight, so it gets no resume marker
# and, after boot, nobody speaks again until the person does. The leases cannot carry the intent
# either — they expire after 900 s idle, so an overnight session's snapshot at stop time is empty.
# So the stop reads the durable record instead (``gateway.active_voice.read_last_session``) and
# writes one intent per profile; boot turns each into exactly one synthesized turn.


def voice_intent_max_age() -> float:
    """``agent.restart_voice_intent_max_age`` (default 43 200 s = 12 h); never raises."""
    try:
        from hermes_cli.config import cfg_get, load_config

        value = cfg_get(load_config(), "agent", "restart_voice_intent_max_age",
                        default=DEFAULT_VOICE_INTENT_MAX_AGE)
        age = float(value)
        return age if age > 0 else DEFAULT_VOICE_INTENT_MAX_AGE
    except Exception:  # an unreadable config falls back to the documented default
        logger.debug("voice intent age bound read failed", exc_info=True)
        return DEFAULT_VOICE_INTENT_MAX_AGE


def _pid_is_live(pid: Any) -> bool:
    """True when *pid* names a process that is still running (a recycled pid is indistinguishable).

    ``gateway.status._pid_exists`` is the cross-platform check: ``os.kill(pid, 0)`` sends
    ``CTRL_C_EVENT`` to the whole console group on Windows (bpo-14484), so it must not be used here.
    """
    try:
        pid = int(pid)
    except (TypeError, ValueError):
        return False
    if pid <= 0:
        return False
    from gateway.status import _pid_exists

    return _pid_exists(pid)


def _voice_records(root: Path) -> list[dict]:
    """Every served profile's durable voice record, newest first (§7.3 Change 1).

    The record is per profile (Ani's overnight session runs on her profile), so the enumeration is
    every profile this gateway serves — a single-profile gateway answers with one home.
    """
    from gateway import active_voice

    try:
        from hermes_cli.profiles import profiles_to_serve

        homes = list(profiles_to_serve(multiplex=True))
    except Exception:  # an unreadable profile directory: the launch profile still answers
        logger.debug("voice record: profile enumeration failed", exc_info=True)
        homes = [("default", root)]
    records = []
    for name, home in homes:
        record = active_voice.read_last_session(home)
        if not record:
            continue
        records.append({**record, "profile": str(record.get("profile") or name)})
    records.sort(key=lambda r: float(r.get("last_voice_at") or 0), reverse=True)
    return records


def write_resume_intent(restart_id: Optional[str], *, root: Optional[Path] = None,
                        now: Optional[float] = None, max_age: Optional[float] = None) -> dict[str, Any]:
    """§7.3 Change 2 — the stop writes ``<root>/state/restart_resume_intent.json``.

    One entry per profile whose durable voice record is inside ``agent.restart_voice_intent_max_age``
    AND was stamped by this process (or by a process that is now dead, so a record left by a
    crashed predecessor is not resurrected forever). At most :data:`VOICE_INTENT_CAP` entries.
    Returns ``{"intent": [...], "skipped": {profile: why}}``; never raises, and writes nothing when
    there is no intent (the boot then has nothing to settle).
    """
    from hermes_constants import get_default_hermes_root

    root = Path(root or get_default_hermes_root())
    now = time.time() if now is None else float(now)
    max_age = voice_intent_max_age() if max_age is None else float(max_age)
    me = os.getpid()
    intent: list[dict] = []
    skipped: dict[str, str] = {}
    for record in _voice_records(root):
        profile = str(record.get("profile") or "default")
        try:
            stamp = float(record.get("last_voice_at") or 0)
        except (TypeError, ValueError):
            stamp = 0.0
        if max_age > 0 and now - stamp > max_age:
            skipped[profile] = "voice record older than the intent age bound"
            continue
        pid = record.get("process_pid")
        if pid != me and _pid_is_live(pid):
            skipped[profile] = "voice record belongs to a live other process"
            continue
        if not record.get("session_key") or not record.get("session_id"):
            skipped[profile] = "voice record names no session"
            continue
        intent.append({
            "profile": profile,
            "session_key": str(record["session_key"]),
            "session_id": str(record["session_id"]),
            "platform": "local",
            "voice": True,
            "at": round(stamp, 3),
            "restart_id": restart_id,
        })
        if len(intent) >= VOICE_INTENT_CAP:
            break
    path = _state_dir() / INTENT_NAME
    if not intent:
        try:
            path.unlink()
        except OSError:
            pass
        return {"intent": [], "skipped": skipped}
    _write_json(path, intent)
    logger.info("restart: wrote %d voice resume intent(s) for %s", len(intent), restart_id)
    return {"intent": intent, "skipped": skipped}


def _intent_entries(restart_id: Optional[str], *, now: Optional[float] = None) -> list[dict]:
    """The intent entries this boot may claim: those carrying *restart_id* (idempotence)."""
    entries = _read_json(_state_dir() / INTENT_NAME)
    if not isinstance(entries, list):
        return []
    if not restart_id:
        return []  # no restart artifact: nothing can say this intent belongs to this boot
    return [e for e in entries
            if isinstance(e, dict) and e.get("restart_id") == restart_id
            and e.get("session_key") and e.get("session_id")]


def _drop_intent_entries(claimed: list[dict]) -> None:
    """Delete the entries this boot claimed, keeping any it did not (so a partial settle retries)."""
    path = _state_dir() / INTENT_NAME
    entries = _read_json(path)
    if not isinstance(entries, list):
        return
    claimed_keys = {(e.get("session_key"), e.get("session_id")) for e in claimed}
    rest = [e for e in entries
            if isinstance(e, dict) and (e.get("session_key"), e.get("session_id")) not in claimed_keys]
    if not rest:
        try:
            path.unlink()
        except OSError:
            pass
        return
    _write_json(path, rest)


def _session_entry(runner, session_id: str, session_key: str):
    """The routing entry for *session_key*/*session_id*, whichever the store knows."""
    store = getattr(runner, "session_store", None)
    if store is None:
        return None
    entry = None
    try:
        entry = store.lookup_by_session_key(session_key)
    except Exception:
        logger.debug("resume settle: routing lookup by key failed", exc_info=True)
    if entry is None or getattr(entry, "session_id", None) != session_id:
        try:
            entry = store.lookup_by_session_id(session_id)
        except Exception:
            logger.debug("resume settle: routing lookup by id failed", exc_info=True)
            entry = None
    return entry


def _local_adapter_for(runner, entry):
    """The LOCAL adapter of *entry*'s profile, creating it through its authority on first use.

    A restored local (voice) session has no live transport, so ``_delivery_adapter_for`` resolves
    the runtime profile's LOCAL adapter — which exists once that profile's local recovery published
    any local session. A boot that has none yet would otherwise drop the turn; ``local_adapter`` is
    the one factory that creates it against the owning authority.
    """
    from gateway.config import Platform
    from gateway.session_authorities import authority_for_profile_id
    from gateway.session_local_recovery import local_adapter

    source = getattr(entry, "origin", None)
    if getattr(source, "platform", None) is not Platform.LOCAL:
        return None
    from session_keys import profile_from_session_key

    profile = profile_from_session_key(getattr(entry, "session_key", "")) or "default"
    try:
        from hermes_cli.profiles import get_profile_dir

        authority = authority_for_profile_id(runner, get_profile_dir(profile))
    except Exception:
        logger.debug("resume settle: local adapter resolution failed for %s",
                     entry.session_key, exc_info=True)
        return None
    if authority is None:
        return None
    try:
        return local_adapter(authority)
    except Exception:
        logger.debug("resume settle: local adapter creation failed for %s",
                     entry.session_key, exc_info=True)
        return None


def _local_authority_for(runner, entry):
    """The authority serving *entry*'s LOCAL profile — by home first, then by the served set.

    ``authority_for_profile_id`` answers through the registry's per-home key, which a test runner's
    bare ``session_authorities`` list does not implement. The served authorities each name their own
    ``profile_id`` (a home path), so the fallback matches the entry's profile namespace against that
    id's basename and never guesses the launch profile for a secondary's session.
    """
    from session_keys import profile_from_session_key

    profile = profile_from_session_key(getattr(entry, "session_key", "")) or "default"
    try:
        from gateway.session_authorities import authority_for_profile_id

        from hermes_cli.profiles import get_profile_dir

        authority = authority_for_profile_id(runner, get_profile_dir(profile))
        if authority is not None:
            return authority
    except Exception:
        logger.debug("resume settle: authority resolution failed for %s", entry.session_key, exc_info=True)
    from pathlib import Path

    from gateway.session_authorities import serving_authorities

    candidates = serving_authorities(runner) or [
        authority for authority in [getattr(runner, "session_authority", None)] if authority is not None]
    for candidate in candidates:
        profile_id = getattr(candidate, "profile_id", None)
        if profile_id and Path(str(profile_id)).name == profile:
            return candidate
    return None


async def _admit_local_resume_turn(runner, entry, source) -> Optional[bool]:
    """Commit the resume turn for a LOCAL (voice) session into its authority's FIFO (§7.3, doctrine 21).

    ``LocalSessionAdapter`` never gets a message handler (``gateway/session_local.py``), so
    ``adapter.handle_message`` logs "Dropping inbound message: no gateway message handler" and returns
    while the caller reports the turn scheduled. LOCAL routes follow the authority-admission pattern
    instead — exactly what ``gateway/wake.py`` does for a push wake on a LOCAL source
    (``admit_route_wake`` → ``local_automation_v1`` on the live session's own source). The committed
    row is durable, runs once through the session's drain, and the empty text turns into
    ``build_resume_recovery_note`` because the settle path already set ``resume_pending``.

    Returns True when the row committed, False when the authority refused, and None when no
    authority serves this profile (a bare runner): the caller then keeps today's adapter path.
    """
    from gateway.config import Platform
    from gateway.session_authorities import async_owner_scope
    from gateway.session_local_recovery import local_adapter
    from persistence.core.errors import AuthorityRefusal

    if getattr(source, "platform", None) is not Platform.LOCAL:
        return None
    authority = _local_authority_for(runner, entry)
    if authority is None:
        return None
    adapter = local_adapter(authority)
    from gateway.session_automation import admit_route_wake

    try:
        async with async_owner_scope(authority):
            return bool(await admit_route_wake(runner, adapter, source, "", "restart-resume",
                                               authority=authority))
    except AuthorityRefusal as exc:
        logger.info("resume settle: admission refused for %s (%s); the marker stays pending",
                    entry.session_key, exc.reason)
        return False
    except Exception:
        logger.warning("resume settle: admission of %s failed; the marker stays pending",
                       entry.session_key, exc_info=True)
        return False


async def _schedule_one_resume_turn(runner, entry) -> bool:
    """One synthesized empty-text turn on *entry*, the event shape boot auto-resume uses.

    The turn's recovery note is the existing one: ``mark_resume_pending(..., "restart_interrupted")``
    set beforehand is what ``run_turn_runner._prepare_turn_message`` turns into
    ``build_resume_recovery_note`` — no new marker and no new note text (§7.3 Change 3). A LOCAL
    session's turn is committed through its authority's FIFO (``_admit_local_resume_turn``), never a
    bare ``handle_message``: that adapter has no message handler and silently drops it. A messaging
    session claims its slot BEFORE the spawn, as ``_schedule_resume_pending_sessions`` does, so an
    inbound message arriving first queues instead of building a second agent.
    """
    from gateway.platforms.event import MessageEvent, MessageType
    from gateway.run import _AGENT_PENDING_SENTINEL

    if getattr(runner, "_draining", False) or getattr(runner, "_running", False) is False:
        return False
    if getattr(runner, "_restart_loop_guard_tripped", False):
        # The boot already decided this is a SIGTERM/respawn loop: the canonical auto-resume
        # skipped every marker for that reason, and a voice turn must not speak into it either.
        return False
    if runner._is_session_running(entry.session_key):
        return False
    source = runner._restored_source(entry)
    if source is None:
        return False
    # Same owner check the canonical auto-resume applies: a session whose owner left the
    # allowlist must not silently receive a full agent turn because it carries a marker.
    if not runner._resume_owner_authorized(entry.session_key, source):
        return False
    admitted = await _admit_local_resume_turn(runner, entry, source)
    if admitted is not None:
        return admitted
    adapter = runner._delivery_adapter_for(source) or _local_adapter_for(runner, entry)
    if adapter is None:
        logger.info("resume settle: no delivery adapter for %s; the marker stays pending",
                    entry.session_key)
        return False
    from hermes_cli.observability.shared_metrics_busy import note_running_chat_owner

    note_running_chat_owner(runner, entry.session_key, source)
    state = runner._session_state(entry.session_key)
    state.turn.agent = _AGENT_PENDING_SENTINEL
    state.turn.started_ts = time.time()
    runner._persist_active_agents()
    event = MessageEvent(text="", message_type=MessageType.TEXT, source=source, internal=True)
    runner._retain_background_task(
        asyncio.create_task(runner._run_startup_resume_event(adapter, event, entry.session_key)))
    return True


async def settle_resume_intent(runner, restart_id: Optional[str], *, now: Optional[float] = None) -> dict[str, Any]:
    """§7.3 Change 3 — claim this boot's voice intents: mark, schedule one turn, delete.

    Only entries carrying the restart id the journal's ``force`` line minted are claimed, so a boot
    loop cannot stack turns and a crash boot (no force line for this id) claims nothing. Returns
    ``{"scheduled": [session keys], "skipped": {key: why}}``; never raises.
    """
    scheduled: list[str] = []
    skipped: dict[str, str] = {}
    claimed: list[dict] = []
    max_age = voice_intent_max_age()
    now = time.time() if now is None else float(now)
    store = getattr(runner, "session_store", None)
    if store is None:
        return {"scheduled": [], "skipped": {}}
    for item in _intent_entries(restart_id, now=now):
        key, sid = str(item["session_key"]), str(item["session_id"])
        if max_age > 0 and now - float(item.get("at") or 0) > max_age:
            skipped[key] = "intent older than the voice intent age bound"
            claimed.append(item)
            continue
        entry = _session_entry(runner, sid, key)
        if entry is None:
            skipped[key] = "no routing entry for the session"
            claimed.append(item)
            continue
        if not store.mark_resume_pending(key, "restart_interrupted"):
            skipped[key] = "session could not be marked resume_pending"
            claimed.append(item)
            continue
        if await _schedule_one_resume_turn(runner, entry):
            scheduled.append(key)
            claimed.append(item)
        else:
            # The marker stays: a later reconnect reschedules it through the normal path, and the
            # entry stays on disk so the next boot (same restart id) can claim it again.
            skipped[key] = "turn not scheduled yet"
    if claimed:
        _drop_intent_entries(claimed)
    if scheduled:
        logger.info("restart: resumed %d voice session(s) after the ordered restart: %s",
                    len(scheduled), ", ".join(scheduled))
    return {"scheduled": scheduled, "skipped": skipped}


# ── §7.2 Change 2: settle an `unknown` admission only for THIS restart ────────────────────────


def _force_epoch(restart_id: str) -> Optional[dict]:
    """The epoch-stamped ``force`` journal line for *restart_id* as ``{epoch, epochs, at}``, or None.

    Two ``force`` lines can carry one restart id: ``restart_phases._journal_tick`` writes one when
    the phase reaches ``force`` (it has no epoch — that tick is not a stop), and
    ``restart_phases.park_at_stop`` writes the stop's own line carrying the stopping process's
    runtime epoch(s). Only the latter can settle §7.2, so the newest epoch-carrying line wins and a
    ``force`` line with no epoch is skipped rather than returned as ``{epoch: None}`` (which would
    settle nothing and, worse, hide the real line behind a first-match read).

    ``epochs`` is the per-profile map the stop journals (``restart_phases._stop_epochs``): each
    profile home has its own ``runtime_epoch`` counter, so one launch epoch cannot attribute a row
    on a secondary. A line written before the map existed carries only ``epoch`` and is read as
    ``{<the serving authority's profile>: epoch}`` by ``settle_unknown_admissions``.
    """
    try:
        from gateway import restart_journal as journal

        found = None
        for record in journal.records():
            if (record.get("kind") == "force" and record.get("restart_id") == restart_id
                    and record.get("epoch") is not None):
                found = {"epoch": record.get("epoch"), "epochs": record.get("epochs"),
                         "launch_profile": record.get("launch_profile"), "at": record.get("at")}
    except Exception:
        logger.debug("resume settle: journal read failed", exc_info=True)
        return None
    return found


def unknown_admission_eligible(row: Any, force: Optional[dict], *, now: float,
                               window: float, profile_id: Optional[str] = None) -> bool:
    """Whether *row* (an ``unknown`` admission on *profile_id*'s store) may be settled (§7.2 Change 2).

    All of these must hold, and anything else leaves the row ``unknown`` for a person:

    * *profile_id* names a profile the stopping process served, and the row's ``owner_epoch`` is the
      epoch that process recorded FOR THAT STORE (``force["epochs"][profile_id]``) — epochs are per
      profile home, so a stale row on another store cannot be resurrected just because its epoch
      happens to equal the launch profile's;
    * the journal has a ``force`` line carrying THIS restart's id (a missing journal, or a line for
      another restart, settles nothing);
    * the stop is fresh: the force line is inside the auto-continue freshness window, so a boot that
      happens days after a crash loop does not resurrect a conversation nobody remembers.

    A row whose store cannot be attributed is never eligible: an unnamed profile, or a legacy force
    line that records only the launch epoch and does not name the profile it belongs to, refuses.
    """
    if force is None or profile_id is None:
        return False
    at = force.get("at")
    if at is None:
        return False
    epochs = force.get("epochs")
    if isinstance(epochs, dict):
        epoch = epochs.get(str(profile_id))
    else:
        # A line from before the per-profile map: it can only speak for the profile it names.
        epoch = force.get("epoch") if force.get("launch_profile") == str(profile_id) else None
    if epoch is None:
        return False
    if getattr(row, "owner_epoch", None) != epoch:
        return False
    if window > 0 and now - float(at) > window:
        return False
    return getattr(row, "generation", None) is not None


async def settle_unknown_admissions(runner, restart_id: Optional[str], *, now: Optional[float] = None) -> dict[str, Any]:
    """Settle ``unknown`` admissions left by the restart that just stopped this gateway.

    A hard-killed turn leaves its admission row ``unknown`` and ``recover_native_sessions`` refuses
    to bind it, which is right for anything older or unattributable. Under the ordered flag the row
    that belongs to THIS restart is settled: the restart-resume marker is set so the existing note
    path attaches (``mark_resume_pending`` → ``build_resume_recovery_note``), the row resolves
    terminal ``interrupted`` through the same fenced resolution a person's Discard uses, and one
    turn is scheduled on the session. Returns ``{"settled": [ids], "skipped": {id: why}}``.
    """
    from gateway.run import _auto_continue_freshness_window
    from gateway.session_authorities import serving_authorities
    from gateway.session_contract import SessionRef
    from persistence.core.errors import AuthorityRefusal

    settled: list[str] = []
    skipped: dict[str, str] = {}
    if not restart_id:
        return {"settled": settled, "skipped": skipped}
    force = _force_epoch(restart_id)
    if force is None:
        return {"settled": settled, "skipped": skipped}
    now = time.time() if now is None else float(now)
    window = _auto_continue_freshness_window()
    store = getattr(runner, "session_store", None)
    if store is None:
        return {"settled": settled, "skipped": skipped}
    for authority in serving_authorities(runner):
        try:
            rows = authority.persistence.admissions.list_unknown()
        except Exception as exc:  # a retained store that cannot answer: leave it for a person
            logger.warning("resume settle: %s could not list unknown admissions (%s)",
                           authority.profile_id, exc, exc_info=True)
            continue
        for row in rows:
            if not unknown_admission_eligible(row, force, now=now, window=window,
                                              profile_id=authority.profile_id):
                skipped[row.admission_id] = "not attributable to this restart"
                continue
            entry = _session_entry(runner, row.target_session_id, "")
            if entry is None:
                skipped[row.admission_id] = "no routing entry for the session"
                continue
            store.mark_resume_pending(entry.session_key, "restart_interrupted")
            ref = SessionRef(authority.profile_id, row.target_session_id)
            try:
                # ``notice=None``: this is a person's turn, so the transcript boundary is the same
                # hedged failed-turn copy every Discard writes — its side effects are unknown.
                await authority.resolve_unknown_as_owner(
                    ref, row.admission_id, row.generation)
            except Exception as exc:
                # A refusal (stale generation, a retired owner) leaves the row ``unknown`` for a
                # person; anything else here is a store failure and is logged with its traceback.
                logger.warning("resume settle: resolve of %s refused (%s)", row.admission_id, exc,
                               exc_info=not isinstance(exc, AuthorityRefusal))
                skipped[row.admission_id] = f"resolve refused: {type(exc).__name__}"
                continue
            if not await _schedule_one_resume_turn(runner, entry):
                # The row is already terminal; a turn that could not be admitted leaves the marker
                # for the reconnect path, and the caller must see that rather than a silent settle.
                skipped[row.admission_id] = "settled, but no resume turn was scheduled"
                settled.append(row.admission_id)
                continue
            settled.append(row.admission_id)
    if settled:
        logger.info("restart: settled %d unknown admission(s) for %s: %s",
                    len(settled), restart_id, ", ".join(settled))
    return {"settled": settled, "skipped": skipped}
