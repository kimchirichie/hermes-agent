"""Two-stage runaway-thinking guard for Kanban worker sessions.

Empirical baseline (14-day Spark Kanban data):
- Completed coding cards finish with <= ~130k session reasoning tokens and 0 output
  truncations (``finish_reason == "length"``).
- Runaway analysis-paralysis spirals burn 450k to 2M+ reasoning tokens across 6-22h
  repeating hidden design monologues and hitting output truncation without editing.

This guard is intentionally generous so complex legitimate cards are never choked:
1. **Stage 1 (soft, cache-safe nudge):** fires ONCE when ``session_reasoning_tokens``
   reaches ``warn_tokens`` (default 250,000) or output truncations reach ``warn_truncs``
   (default 2). Appends a one-shot checkpoint notice to the newest unpersisted
   ``role: "tool"`` message (preserving the prompt cache prefix).
2. **Stage 2 (hard circuit breaker):** fires ONLY after ``session_reasoning_tokens``
   reaches ``hard_tokens`` (default 450,000) AND at least ``grace_rounds`` (default 3)
   tool rounds have elapsed after the Stage 1 nudge — OR when ``finish_reason == "length"``
   truncations reach ``hard_truncs`` (default 4). Transitions the owned card to
   ``blocked (kind="needs_input")`` cleanly so the Spark slot is freed and the
   dispatcher does not blindly spend a second 6-hour retry on the identical prompt.

Only active when ``owned_kanban_task()`` is True (never chat, cron, or subagents).
Every threshold is env-tunable and can be disabled with ``HERMES_KANBAN_THINKING_GUARD=0``.

A truncation counts only when the PROVIDER reported ``finish_reason == "length"``: the stream
assembler also stamps "length" when a reply's tool-call arguments will not parse after the provider
finished normally ("stop"/"tool_calls" — a malformed tool-call envelope), and that is a retry case,
not the runaway-thinking signal this guard watches for (``turn_response_check`` passes the
provider-reported value recorded as ``response._provider_finish_reason``).
"""

from __future__ import annotations

import logging
import os
from typing import Any, Callable, Iterable, Optional

from agent.delegation_context import owned_kanban_task
from agent.kanban_stop import session_called_kanban_terminal

logger = logging.getLogger("agent.kanban_thinking_guard")

DEFAULT_WARN_REASONING_TOKENS = 250_000
DEFAULT_HARD_REASONING_TOKENS = 450_000
DEFAULT_WARN_TRUNCATIONS = 2
DEFAULT_HARD_TRUNCATIONS = 4
DEFAULT_POST_WARN_GRACE_ROUNDS = 3


def _env_int(name: str, default: int, *, minimum: int = 1) -> int:
    raw = (os.environ.get(name) or "").strip()
    if not raw:
        return default
    try:
        val = int(raw)
        return val if val >= minimum else default
    except ValueError:
        return default


def kanban_thinking_guard_enabled() -> bool:
    """Active only for dispatcher-owned Kanban workers unless explicitly disabled."""
    raw = (os.environ.get("HERMES_KANBAN_THINKING_GUARD") or "").strip().lower()
    if raw in {"0", "false", "no", "off"}:
        return False
    return bool(owned_kanban_task())


def warn_reasoning_tokens() -> int:
    return _env_int("HERMES_KANBAN_THINKING_WARN_TOKENS", DEFAULT_WARN_REASONING_TOKENS)


def hard_reasoning_tokens() -> int:
    return _env_int("HERMES_KANBAN_THINKING_HARD_TOKENS", DEFAULT_HARD_REASONING_TOKENS)


def warn_truncations() -> int:
    return _env_int("HERMES_KANBAN_THINKING_WARN_TRUNCS", DEFAULT_WARN_TRUNCATIONS)


def hard_truncations() -> int:
    return _env_int("HERMES_KANBAN_THINKING_HARD_TRUNCS", DEFAULT_HARD_TRUNCATIONS)


def post_warn_grace_rounds() -> int:
    return _env_int(
        "HERMES_KANBAN_THINKING_GRACE_ROUNDS", DEFAULT_POST_WARN_GRACE_ROUNDS, minimum=0
    )


def record_turn_truncation(agent: Any, finish_reason: Optional[str]) -> int:
    """Track ``finish_reason == 'length'`` output truncations on this agent turn."""
    if not kanban_thinking_guard_enabled() or finish_reason != "length":
        return int(getattr(agent, "_kanban_thinking_truncations", 0) or 0)
    count = int(getattr(agent, "_kanban_thinking_truncations", 0) or 0) + 1
    agent._kanban_thinking_truncations = count
    logger.warning(
        "Kanban thinking guard recorded output truncation #%d (reasoning_tokens=%d)",
        count,
        int(getattr(agent, "session_reasoning_tokens", 0) or 0),
    )
    return count


def _build_warning_notice(reasoning_tokens: int, truncations: int) -> str:
    detail = f"{reasoning_tokens:,} internal reasoning tokens"
    if truncations:
        detail += f" and {truncations} output truncation(s)"
    return (
        f"[SYSTEM NOTICE — thinking budget checkpoint] You have used {detail} on this card "
        "without handing it off yet. Stop re-reading and re-debating the design in hidden "
        "reasoning: write a concise 5-line plan and apply/test your concrete edits now, OR "
        "if a genuine product/requirements ambiguity blocks the choice, call "
        "`kanban_block(kind='needs_input', reason=...)` with the exact options instead of "
        "burning further turns."
    )


def maybe_inject_thinking_warning(agent: Any, messages: list[dict[str, Any]]) -> bool:
    """Stage 1: append a one-time cache-safe checkpoint to the newest unpersisted tool row."""
    if (
        not kanban_thinking_guard_enabled()
        or getattr(agent, "_kanban_thinking_warn_injected", False)
        or session_called_kanban_terminal(messages)
    ):
        return False

    reas = int(getattr(agent, "session_reasoning_tokens", 0) or 0)
    truncs = int(getattr(agent, "_kanban_thinking_truncations", 0) or 0)
    if reas < warn_reasoning_tokens() and truncs < warn_truncations():
        return False

    from agent.context_compressor import _DB_PERSISTED_MARKER

    notice = _build_warning_notice(reas, truncs)
    for msg in reversed(messages):
        if isinstance(msg, dict) and msg.get("role") == "tool":
            if msg.get(_DB_PERSISTED_MARKER):
                return False
            existing = msg.get("content", "")
            if isinstance(existing, str):
                msg["content"] = existing + f"\n\n{notice}"
            else:
                try:
                    msg["content"] = [*(existing or []), {"type": "text", "text": notice}]
                except Exception:
                    return False
            agent._kanban_thinking_warn_injected = True
            agent._kanban_thinking_warn_round = int(
                getattr(agent, "_kanban_thinking_tool_rounds", 0) or 0
            )
            logger.info(
                "Kanban thinking guard Stage 1 warning injected (reasoning_tokens=%d, truncs=%d)",
                reas,
                truncs,
            )
            return True
    return False


def _default_block_current_task(reason: str) -> bool:
    """Park the owned Kanban card as ``blocked (needs_input)`` via the canonical tool handler."""
    try:
        from tools.kanban_tools import _handle_block

        _handle_block({"reason": reason, "kind": "needs_input"})
        return True
    except Exception as exc:
        logger.warning("Kanban thinking guard failed to call kanban_block cleanly: %s", exc)
        return False


def _trip_halt(
    agent: Any,
    *,
    reason: str,
    block_fn: Optional[Callable[[str], bool]] = None,
) -> str:
    blocked = (block_fn or _default_block_current_task)(reason)
    agent._kanban_thinking_guard_halted = True
    logger.warning(
        "Kanban thinking guard Stage 2 HALT (blocked=%s): %s",
        blocked,
        reason,
    )
    status_line = (
        "Card parked as blocked (kind=needs_input) so the worker slot is freed without an identical retry."
        if blocked
        else "Could not auto-block card; stopping run to free the worker slot."
    )
    return f"[Kanban runaway-thinking guard] {reason} {status_line}"


def maybe_halt_on_truncations(
    agent: Any,
    messages: Iterable[dict[str, Any]] | None,
    *,
    api_call_count: int = 0,
    block_fn: Optional[Callable[[str], bool]] = None,
) -> Optional[str]:
    """Stage 2 (truncation path): halt immediately on repeated ``finish_reason == 'length'`` loops."""
    if not kanban_thinking_guard_enabled() or session_called_kanban_terminal(messages):
        return None
    truncs = int(getattr(agent, "_kanban_thinking_truncations", 0) or 0)
    if truncs < hard_truncations():
        return None
    reas = int(getattr(agent, "session_reasoning_tokens", 0) or 0)
    reason = (
        f"Runaway thinking guard: hit {truncs} output truncations (finish_reason=length) "
        f"and {reas:,} reasoning tokens across {api_call_count} API calls without reaching a "
        "terminal handoff. Inspect for design ambiguity or route a brief Sonnet planning pass."
    )
    return _trip_halt(agent, reason=reason, block_fn=block_fn)


def maybe_halt_runaway_thinking(
    agent: Any,
    messages: Iterable[dict[str, Any]] | None,
    *,
    api_call_count: int = 0,
    block_fn: Optional[Callable[[str], bool]] = None,
) -> Optional[str]:
    """Stage 2 (tool-round path): advance tool-round counter and halt only on unmistakable runaway."""
    if not kanban_thinking_guard_enabled() or session_called_kanban_terminal(messages):
        return None

    rounds = int(getattr(agent, "_kanban_thinking_tool_rounds", 0) or 0) + 1
    agent._kanban_thinking_tool_rounds = rounds

    trunc_halt = maybe_halt_on_truncations(
        agent, messages, api_call_count=api_call_count, block_fn=block_fn
    )
    if trunc_halt is not None:
        return trunc_halt

    reas = int(getattr(agent, "session_reasoning_tokens", 0) or 0)
    warn_injected = bool(getattr(agent, "_kanban_thinking_warn_injected", False))
    warn_round = int(getattr(agent, "_kanban_thinking_warn_round", 0) or 0)
    grace = post_warn_grace_rounds()

    if reas >= hard_reasoning_tokens() and warn_injected and (rounds - warn_round) >= grace:
        truncs = int(getattr(agent, "_kanban_thinking_truncations", 0) or 0)
        reason = (
            f"Runaway thinking guard: spent {reas:,} reasoning tokens across {api_call_count} "
            f"API calls ({truncs} output truncations) without reaching a terminal handoff even "
            f"after the {warn_reasoning_tokens():,}-token checkpoint. Inspect for product/design "
            "ambiguity or route a brief Sonnet planning pass."
        )
        return _trip_halt(agent, reason=reason, block_fn=block_fn)
    return None


__all__ = [
    "DEFAULT_HARD_REASONING_TOKENS",
    "DEFAULT_HARD_TRUNCATIONS",
    "DEFAULT_POST_WARN_GRACE_ROUNDS",
    "DEFAULT_WARN_REASONING_TOKENS",
    "DEFAULT_WARN_TRUNCATIONS",
    "kanban_thinking_guard_enabled",
    "maybe_halt_on_truncations",
    "maybe_halt_runaway_thinking",
    "maybe_inject_thinking_warning",
    "record_turn_truncation",
]
