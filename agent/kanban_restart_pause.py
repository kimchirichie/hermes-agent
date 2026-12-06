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

import json
import logging
import os
import subprocess
from typing import Any

logger = logging.getLogger(__name__)

EXIT_REASON = "kanban_restart_pause"

# The handoff body's opening words. ``gateway/restart_phases.py::WORKER_HANDOFF_PREFIX`` repeats it
# so the kill-mid-request e2e can prove a park came from the worker, not the straggler sweep.
WORKER_HANDOFF_PREFIX = "Paused for a gateway restart"

# Enough of each abandoned call's arguments to identify the action; the handoff is not a transcript.
_ARGS_CHARS = 300
_MAX_ABANDONED_CALLS = 8


def pause_requested(agent: Any = None) -> bool:
    """True for a dispatcher-owned kanban worker while a phased restart is published; never raises.

    Under ``agent.restart_ordered`` the latch keys on the published record's §5 bound
    (``restart_record().honoured``: ordered, a known phase, deadline more than 5 s out), NOT on
    ``restart_pending()`` freshness: the gateway republishes every tick under the ordered flag
    (``gateway/restart_phases.py``), but a worker must still pause when its snapshot is older than
    the 120 s runtime-status TTL while the deadline is live — checkpoints 1/2 exist to stop a new
    provider call and the tool calls of a completed response, and neither may depend on how long
    ago the file was written. With the flag off the expression is today's (phase + freshness).
    """
    if not os.environ.get("HERMES_KANBAN_TASK"):
        return False
    try:
        from agent.restart_soft_stop import restart_pending, restart_phase, restart_record
        from tools.kanban_tools import _is_dispatcher_owned_worker
        record = restart_record()
        if record.ordered:
            requested = record.honoured
        else:
            requested = restart_phase() is not None and restart_pending()
        return requested and _is_dispatcher_owned_worker()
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
            res = subprocess.run(cmd, cwd=workspace, capture_output=True, text=True, encoding="utf-8",
                                 errors="replace", timeout=5, check=False)
            text = res.stdout.strip() if res.returncode == 0 else ""
        except (OSError, subprocess.SubprocessError):
            text = ""
        out.append(f"{label}: {text[:400] or ('clean' if label == 'status' else 'n/a')}")
    return "; ".join(out)


def _tool_name(tc: Any) -> str:
    fn = tc.get("function") if isinstance(tc, dict) else getattr(tc, "function", None)
    if isinstance(fn, dict):
        return str(fn.get("name") or "(unnamed tool)")
    if fn is not None:
        return str(getattr(fn, "name", None) or "(unnamed tool)")
    return str(tc.get("name") if isinstance(tc, dict) else getattr(tc, "name", None) or "(unnamed tool)")


def _tool_call_line(tc: Any) -> str:
    """One abandoned call as ``- name <300-char argument digest>`` (the resume-evidence shape)."""
    fn = tc.get("function") if isinstance(tc, dict) else getattr(tc, "function", None)
    if isinstance(fn, dict):
        args = fn.get("arguments")
    elif fn is not None:
        args = getattr(fn, "arguments", None)
    else:
        args = tc.get("arguments") if isinstance(tc, dict) else getattr(tc, "arguments", None)
    if not isinstance(args, str):
        try:
            args = json.dumps(args, ensure_ascii=False, default=str) if args is not None else "{}"
        except (TypeError, ValueError):  # a non-string-keyed mapping: its repr is enough here
            args = str(args)
    args = args if len(args) <= _ARGS_CHARS else args[:_ARGS_CHARS] + "…"
    return f"- {_tool_name(tc)} {args}"


def _unanswered_tool_calls(messages: Any) -> list[Any]:
    """The trailing assistant tool calls of ``messages`` that have no recorded result.

    A dropped response's calls never enter ``messages`` (``run_tool_round`` persists before it
    executes), so this finds only a tail a latch miss already wrote — the belt for replay cleanup.
    """
    rows = list(messages or [])
    for idx in range(len(rows) - 1, -1, -1):
        msg = rows[idx]
        if not (isinstance(msg, dict) and msg.get("role") == "assistant" and msg.get("tool_calls")):
            continue
        answered = {m.get("tool_call_id") for m in rows[idx + 1:] if isinstance(m, dict) and m.get("role") == "tool"}
        pending = [tc for tc in msg["tool_calls"] if (tc.get("id") if isinstance(tc, dict) else None) not in answered]
        return pending
    return []


def _last_tool_result_first_line(messages: Any) -> str:
    for msg in reversed(list(messages or [])):
        if isinstance(msg, dict) and msg.get("role") == "tool":
            content = msg.get("content")
            text = content if isinstance(content, str) else json.dumps(content, ensure_ascii=False, default=str)
            first = text.strip().splitlines()[0] if text and text.strip() else ""
            return first[:200]
    return ""


def build_handoff(messages: Any, pending_tool_calls: Any = None) -> str:
    """The ``[handoff]`` body a paused worker leaves: what it was doing, and what it abandoned.

    ``pending_tool_calls`` are the calls of the response that arrived after the pause was decided
    (they do not run); each is named with a 300-char argument digest so the resumed worker knows
    what may or may not have happened. The disk claim is guidance, not an assertion: the parking
    code cannot verify disk state, so it tells the resumed worker to check (§4.3, r1 M3).
    """
    last = _last_assistant_text(messages)
    abandoned = list(pending_tool_calls or []) or _unanswered_tool_calls(messages)
    parts = [WORKER_HANDOFF_PREFIX + " (the board stops first; no retry spent)."]
    if last:
        parts.append(f"Last note from the worker: {last}")
    if abandoned:
        names = ", ".join(_tool_name(tc) for tc in abandoned[:5])
        parts.append(f"Abandoned tool calls (not executed; check before re-running): {names}.")
        parts.append("Their arguments:\n" + "\n".join(_tool_call_line(tc) for tc in abandoned[:_MAX_ABANDONED_CALLS]))
    result_line = _last_tool_result_first_line(messages)
    if result_line:
        parts.append(f"Last tool result: {result_line}")
    parts.append(f"{_workspace_state()}.")
    parts.append(
        "Writes that completed before the pause are on disk; a tool call that was mid-write may be "
        "partial — check the file before re-running it. Resume: re-run the step you were on.")
    return " ".join(parts)


def pause_run(messages: Any = None, pending_tool_calls: Any = None) -> bool:
    """Comment, then park the card, from inside the worker. True when the card was parked by this call."""
    from tools import kanban_tools as kt
    tid = os.environ.get("HERMES_KANBAN_TASK")
    if not tid:
        return False
    handoff = kt._redact(build_handoff(messages, pending_tool_calls))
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
    The response's own tool calls are handed to the handoff: they are the calls being abandoned.
    """
    if not pause_requested(agent):
        return False
    assistant_message = getattr(state, "assistant_message", None)
    pending = getattr(assistant_message, "tool_calls", None) if assistant_message is not None else None
    pause_run(getattr(state, "messages", None), pending_tool_calls=pending)
    state.interrupted = True
    state._turn_exit_reason = EXIT_REASON
    return True
