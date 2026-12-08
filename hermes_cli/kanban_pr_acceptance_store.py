"""Persist acceptance with the same ownership snapshot as the terminal write."""
from __future__ import annotations

import json

from hermes_cli.kanban_db_connect import write_txn
from hermes_cli.kanban_pr_acceptance import _PR, collect_acceptance


def _snapshot(conn, task_id):
    row = conn.execute("SELECT current_run_id, status, completion_contract FROM tasks WHERE id=?", (task_id,)).fetchone()
    return tuple(row) if row else None


def prepare_acceptance(conn, task_id, expected_run_id, metadata):
    snapshot = _snapshot(conn, task_id)
    if snapshot is None:
        return False
    run_id, status, contract = snapshot
    if not contract or contract == "local-only":
        return None
    if status not in {"running", "ready", "blocked", "review"} or (expected_run_id is not None and run_id != expected_run_id):
        return False
    published_pr = metadata.get("published_pr") if isinstance(metadata, dict) else None
    match = _PR.fullmatch(published_pr) if isinstance(published_pr, str) else None
    # Publication binds once. Retrying cannot replace the task's PR with a green sibling.
    if match and contract == match[1]:
        with write_txn(conn):
            if _snapshot(conn, task_id) != snapshot:
                return False
            conn.execute("UPDATE tasks SET completion_contract=? WHERE id=?", (published_pr, task_id))
        snapshot = (run_id, status, published_pr)
        contract = published_pr
    # The assignee profile's gh login owns the repo: acceptance must not run as
    # the ambient login of whichever process completes the card (#122689).
    assignee = conn.execute("SELECT assignee FROM tasks WHERE id=?", (task_id,)).fetchone()["assignee"]
    return snapshot, collect_acceptance(contract, published_pr, assignee=assignee)


def record_acceptance(conn, task_id, acceptance):
    """Called under complete_task's write_txn, before its terminal UPDATE.

    A receipt with ``cause == "checker"`` means the acceptance READ failed (auth,
    infra, stale) — the card's work was never judged. That must not spend the
    card's retry budget: the open run is stamped ``infrastructure`` so the
    dispatcher's protocol-violation streak skips it and the breaker never counts
    a checker-side outage as a failed attempt (t_0a204f22). ``consecutive_failures``
    is only ever moved by ``_record_task_failure``, which this path does not call.
    """
    from hermes_cli.kanban_db import _append_event
    snapshot, receipt = acceptance
    if _snapshot(conn, task_id) != snapshot:
        return False
    _append_event(conn, task_id, "pr_acceptance", receipt, run_id=snapshot[0])
    if not receipt["ok"]:
        detail = f"PR acceptance {receipt['classification']}: {receipt.get('detail', '')} {receipt['recovery']}"
        conn.execute("UPDATE tasks SET last_failure_error=? WHERE id=?", (detail, task_id))
        if receipt.get("cause") == "checker":
            _mark_run_infrastructure(conn, snapshot[0])
    return receipt["ok"]


def _mark_run_infrastructure(conn, run_id):
    """Stamp ``infrastructure: true`` on the open run's metadata (merge, not replace)."""
    if run_id is None:
        return
    row = conn.execute("SELECT metadata FROM task_runs WHERE id = ?", (run_id,)).fetchone()
    if row is None:
        return
    try:
        meta = json.loads(row[0]) if row[0] else {}
    except (TypeError, ValueError):
        meta = {}
    if not isinstance(meta, dict):
        meta = {}
    meta["infrastructure"] = True
    meta["pr_acceptance_checker_failure"] = True
    conn.execute("UPDATE task_runs SET metadata = ? WHERE id = ?", (json.dumps(meta), run_id))
