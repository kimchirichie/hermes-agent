"""Write a terminal Bot Chat delivery receipt back onto the run that queued it.

An inline Bot Chat delivery (a ``no_agent`` script job, or a Bot-Chat-only external worker)
admits its output to the target profile's live owner and books ``last_delivery_queued`` on the
job (``cron.scheduler_delivery._record_delivery_verification``) plus ``last_status =
"delivery_queued"`` and ledger ``delivery_outcome = "queued"``. Admission is durable and
immediate, but the target's turn runs later: the record of what happened next is the owner's
receipt file ``<target home>/runtime/bot_live_delivery/<delivery_id>.json``.

Nothing read that receipt back once it reached a terminal state, so the job and its execution
row stayed "delivery still in progress" forever and the fleet governor listed the job every
day. This sweep closes the gap on every scheduler tick
(``cron.scheduler_tick._pre_dispatch_housekeeping``): when every queued Bot Chat receipt booked
on the job is terminal, it writes ``ok``/``delivered`` (or ``delivery_failed``/``failed`` +
``last_delivery_error``) onto the job and the execution row and clears
``last_delivery_queued``. It is fenced on the exact receipt ids and on the execution whose
derived receipt id matches them, so it can never rewrite a later run's status, and it is
idempotent.
"""
from __future__ import annotations

import hashlib
import json
import logging
from pathlib import Path
from typing import Any, Optional

logger = logging.getLogger(__name__)

BOT_CHAT_TARGET_PREFIX = "bot-chat:"
# Receipt statuses that finish a turn. Only ``settled`` reached the user: a failed, cancelled or
# ambiguous turn reached nobody (or its outcome is unverified), so the run must not read delivered.
_TERMINAL_STATUSES = frozenset({"settled", "failed", "cancelled", "ambiguous"})


def _receipt_key(source_home: Path, job_id: str, run_id: str, target_home: Path) -> str:
    """The durable delivery id ``_deliver_to_bot_chat`` derives for one run and target."""
    return hashlib.sha256(json.dumps(
        [str(source_home), str(job_id), str(run_id), str(target_home)],
        ensure_ascii=False, separators=(",", ":"),
    ).encode("utf-8")).hexdigest()


def _target_home(target: str) -> Optional[Path]:
    """The profile home a ``bot-chat:<label>`` receipt lives in; ``(own)`` is this profile's."""
    if not target.startswith(BOT_CHAT_TARGET_PREFIX):
        return None
    from hermes_constants import get_hermes_home

    label = target[len(BOT_CHAT_TARGET_PREFIX):]
    if label in ("(own)", ""):
        return get_hermes_home().resolve()
    try:
        from hermes_cli.profiles import get_profile_dir

        return Path(get_profile_dir(label)).resolve()
    except ValueError:
        return None  # an invalid/renamed profile name: its receipts cannot exist


def _receipt(home: Path, delivery_id: Any) -> Optional[dict]:
    """The receipt record, or None while it is absent/unreadable (the delivery stays queued)."""
    if not isinstance(delivery_id, str) or not delivery_id:
        return None
    from bots.live_delivery import read_delivery_result

    try:
        return read_delivery_result(home, delivery_id)
    except Exception as exc:
        logger.debug("Bot Chat receipt %s unreadable in %s: %s", delivery_id, home, exc, exc_info=True)
        return None


def _failure_text(target: str, delivery_id: str, receipt: dict) -> str:
    """The job's persisted delivery error for a receipt that did not deliver the turn."""
    status = str(receipt.get("status") or "failed")
    detail = str(receipt.get("error") or receipt.get("reason") or "not completed").strip()
    return f"{target} {status} (receipt {delivery_id}): {detail}"


def _matching_execution(
    source_home: Path, job_id: str, targets: dict, homes: dict[str, Path],
) -> Optional[str]:
    """The terminal execution row whose derived receipt ids are exactly the ones booked."""
    from cron.executions import list_executions

    for row in list_executions(job_id=job_id, limit=50):
        if (row.get("delivery_outcome") != "queued"
                or row.get("status") not in ("completed", "failed", "unknown")):
            continue
        if all(_receipt_key(source_home, job_id, str(row["id"]), homes[target])
               == str(entry.get("delivery_id")) for target, entry in targets.items()):
            return str(row["id"])
    return None


def _write_job_record(job_id: str, targets: dict, error: Optional[str]) -> bool:
    """Stamp the settled outcome onto the job while the exact receipts are still booked."""
    from cron.jobs import _with_job, save_jobs
    from cron.jobs_error_text import sanitize_persisted_error

    error = sanitize_persisted_error(error)

    def apply(jobs, _i, job):
        queued = job.get("last_delivery_queued")
        if not isinstance(queued, dict):
            return False
        if any((queued.get(target) or {}).get("delivery_id") != entry.get("delivery_id")
               for target, entry in targets.items()):
            return False  # a newer run booked different receipts: its state is not ours to touch
        changed = False
        if job.get("last_status") == "delivery_queued":
            status = "delivery_failed" if error else "ok"
            if job.get("last_status") != status:
                job["last_status"] = status
                changed = True
            if job.get("last_delivery_error") != error:
                job["last_delivery_error"] = error
                changed = True
        elif error and job.get("last_delivery_error") != error:
            # The run already recorded its own outcome (e.g. an errored run whose failure notice
            # was queued): keep that status, surface the failed delivery without erasing an
            # error another target already wrote.
            job["last_delivery_error"] = job.get("last_delivery_error") or error
            changed = True
        if job.get("last_delivery_queued") is not None:
            # Drop only the receipts just settled; a delivery the job still books elsewhere
            # (the canonical queue lane) keeps its own entry.
            remaining = {target: entry for target, entry in queued.items()
                         if target not in targets}
            job["last_delivery_queued"] = remaining or None
            changed = True
        if changed:
            save_jobs(jobs)
        return True

    return bool(_with_job(job_id, apply, missing=False))


def _settle_job(job: dict) -> bool:
    """Settle one job when all its queued Bot Chat receipts are terminal."""
    job_id = str(job.get("id") or "")
    queued = job.get("last_delivery_queued")
    if not job_id or not isinstance(queued, dict):
        return False
    targets = {
        target: entry for target, entry in queued.items()
        if isinstance(target, str) and target.startswith(BOT_CHAT_TARGET_PREFIX)
        and isinstance(entry, dict)
    }
    if not targets:
        return False  # the canonical delivery-queue lane settles through cron/deliveries.db
    homes: dict[str, Path] = {}
    receipts: dict[str, dict] = {}
    for target, entry in targets.items():
        home = _target_home(target)
        if home is None:
            return False  # cannot locate the receipts (unknown/renamed profile): leave queued
        receipt = _receipt(home, entry.get("delivery_id"))
        if not receipt or receipt.get("status") not in _TERMINAL_STATUSES:
            return False  # still queued/claimed (or unreadable yet): wait for the next tick
        homes[target] = home
        receipts[target] = receipt

    errors = [
        _failure_text(target, str(entry.get("delivery_id")), receipts[target])
        for target, entry in targets.items() if receipts[target]["status"] != "settled"
    ]
    error = "; ".join(errors) or None
    outcome = "failed" if errors else "delivered"

    from cron.executions import get_execution, live_inflight_execution, settle_delivery_outcome
    from hermes_constants import get_hermes_home

    if live_inflight_execution(job_id) is not None:
        # The run that booked these receipts is still finishing its own bookkeeping: clearing
        # the booking now would let mark_job_run stamp delivery_queued from the in-memory job
        # and strand the run with nothing booking its receipt. Wait for its terminal row.
        return False
    execution_id = _matching_execution(get_hermes_home().resolve(), job_id, targets, homes)
    if execution_id is None:
        # No terminal ledger row carries these exact receipts yet (the run's finish_execution
        # has not run, or recovery has not closed its row): leave the booking for the next tick.
        return False
    settle_delivery_outcome(execution_id, outcome)
    if not _write_job_record(job_id, targets, error):
        return False
    row = get_execution(execution_id) or {}
    # A failed notice never produces another notice: an errored run's queued failure notice
    # (diagnostic category) or a non-completed run records the failure without notifying.
    for_failure = (
        row.get("status") != "completed"
        or any(receipt.get("notification_category") == "diagnostic"
               for receipt in receipts.values())
    )
    uncertain = any(receipt.get("status") == "ambiguous" for receipt in receipts.values())
    from cron.delivery_outcome import record_delivery_result

    # A settled turn resolves the job's delivery incidents; a failed one opens/refreshes the
    # lane incident and queues its notice now (no gateway drain owns this late outcome).
    record_delivery_result(job, execution_id, error, for_failure=for_failure,
                           direct=True, uncertain=uncertain)
    logger.info("Job '%s': Bot Chat receipt settled -> %s (%s)",
                job_id, "delivery_failed" if error else "ok", outcome)
    return True


def settle_bot_chat_deliveries() -> int:
    """Settle every job whose queued Bot Chat receipts are terminal; returns how many settled.

    Each job is isolated: one unreadable receiver or store failure leaves only that job queued
    for the next tick and never stops the sweep or the tick.
    """
    from cron.jobs import load_jobs

    settled = 0
    for job in load_jobs():
        try:
            if _settle_job(job):
                settled += 1
        except Exception:
            logger.warning("Job '%s': Bot Chat receipt write-back failed", job.get("id"), exc_info=True)
    return settled
