"""Pause a kanban worker inside its card when a phased gateway restart is pending.

The gateway publishes ``restart_phase`` in gateway_state.json only when ``agent.restart_phased`` is
on, so a published phase IS the flag: with it off nothing here ever fires. The loop checks twice:
before a provider call (``begin_iteration``) and right after a provider response returns, before
its tool calls run (``agent/conversation_loop.py``). The response in flight is allowed to finish
and is then dropped: nothing was persisted for it (``run_tool_round`` persists before it executes),
so no orphaned tool call exists and a respawned run starts from the card's handoff comment.

``pause_run`` writes the handoff comment BEFORE the park, and parks before the worker exits, so a
signal can never beat the card's state. A failed comment still parks, marked ``handoff_missing``
for the boot self-check.
"""
from __future__ import annotations

import logging
import os
import subprocess
from typing import Any

logger = logging.getLogger(__name__)

EXIT_REASON = "kanban_restart_pause"


def pause_requested(agent: Any = None) -> bool:
    """True for a dispatcher-owned kanban worker while a phased restart is published; never raises."""
    if not os.environ.get("HERMES_KANBAN_TASK"):
        return False
    try:
        from agent.restart_soft_stop import restart_pending, restart_phase
        from tools.kanban_tools import _is_dispatcher_owned_worker
        return restart_phase() is not None and restart_pending() and _is_dispatcher_owned_worker()
    except Exception:
        logger.debug("kanban restart-pause check failed", exc_info=True)
        return False


def _last_assistant_text(messages: Any) -> str:
    for msg in reversed(list(messages or [])):
        if isinstance(msg, dict) and msg.get("role") == "assistant" and isinstance(msg.get("content"), str):
            if msg["content"].strip():
                return msg["content"].strip()[:600]
    return ""


def _workspace_state() -> str:
    workspace = os.environ.get("HERMES_KANBAN_WORKSPACE")
    if not workspace or not os.path.isdir(workspace):
        return "workspace: unavailable"
    out = []
    for label, cmd in (("branch", ["git", "rev-parse", "--abbrev-ref", "HEAD"]), ("status", ["git", "status", "--short"])):
        try:
            res = subprocess.run(cmd, cwd=workspace, capture_output=True, text=True, timeout=5, check=False)
            text = res.stdout.strip() if res.returncode == 0 else ""
        except (OSError, subprocess.SubprocessError):
            text = ""
        out.append(f"{label}: {text[:400] or ('clean' if label == 'status' else 'n/a')}")
    return "; ".join(out)


def build_handoff(messages: Any) -> str:
    last = _last_assistant_text(messages)
    return (
        "Paused for a gateway restart (the board stops first; no retry spent). "
        + (f"Last note from the worker: {last} " if last else "")
        + f"{_workspace_state()}. Resume: re-run the step you were on; files on disk are intact."
    )


def pause_run(messages: Any = None) -> bool:
    """Comment, then park the card, from inside the worker. True when the card was parked by this call."""
    from tools import kanban_tools as kt
    tid = os.environ.get("HERMES_KANBAN_TASK")
    if not tid:
        return False
    handoff = kt._redact(build_handoff(messages))
    try:
        with kt._board(None) as (kb, conn):
            task = kb.get_task(conn, tid)
            if task is None or task.status != "running":
                return False
            extra = None
            try:
                kb.add_comment(conn, tid, author=kt._persisted_identity(), body=f"[handoff] {handoff}")
            except Exception:
                logger.warning("restart pause: handoff comment for %s failed; parking anyway", tid, exc_info=True)
                extra = {"handoff_missing": True}
            from hermes_cli.kanban_shutdown_park import park_run
            done = park_run(
                conn, tid, claim_lock=task.claim_lock, pid=task.worker_pid, run_id=task.current_run_id,
                reason="worker pause for gateway restart", expected_run_id=kt._worker_run_id(tid),
                error_text="worker paused after its model request for a gateway restart; retry budget untouched",
                extra_payload=extra,
            )
            return done is not None
    except Exception:
        logger.warning("restart pause: could not park %s; the gateway parks it from files", tid, exc_info=True)
        return False


def pause_after_response(agent: Any, state: Any) -> bool:
    """The provider response in ``state`` has returned and its tool calls have not run: pause now.

    Marks the turn exited (``kanban_restart_pause``) so the loop leaves it; True when it did.
    """
    if not pause_requested(agent):
        return False
    pause_run(getattr(state, "messages", None))
    state.interrupted = True
    state._turn_exit_reason = EXIT_REASON
    return True
