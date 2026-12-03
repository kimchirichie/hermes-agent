"""Phased graceful restart: board first, chat sessions last, one hard deadline.

Behind ``agent.restart_phased`` (default off: ``load_phase_settings`` returns None and nothing in
``restart_when_idle`` changes). On, a restart request anchors ONE monotonic deadline D
(``agent.restart_hard_deadline``, default 600 s) the first time the wait starts; a second request
never moves it. Phases are sub-budgets of D, never additions to it:

    board     kanban stops spawning (the dispatcher already gates on ``_restart_requested``); each
              worker pauses after the model request in flight (``agent/kanban_restart_pause.py``)
    sessions  chat turns soft-stop at their next step boundary (``agent/restart_soft_stop.py``)
    force     at D - reserve the stop starts with zeroed budgets: cron, delegations and any turn
              are cut, so the process is gone by D

The phase is published in gateway_state.json (``restart_phase``) next to ``restart_requested``.
"""
from __future__ import annotations

import logging
import os
from dataclasses import dataclass
from typing import Any, Optional

logger = logging.getLogger("gateway.run")

BOARD, SESSIONS, FORCE = "board", "sessions", "force"
_MARGIN_S = 10.0
_FALSE = frozenset({"0", "false", "no", "off", "disable", "disabled", ""})


@dataclass(frozen=True)
class PhaseSettings:
    deadline_s: float
    reserve_s: float
    board_s: float
    sessions_s: float

    @property
    def force_at_s(self) -> float:
        return max(0.0, self.deadline_s - self.reserve_s)


def clamp_settings(deadline: float, reserve: float, board: float, sessions: float) -> PhaseSettings:
    """Sub-budgets fit inside the deadline: board + sessions <= deadline - reserve - margin."""
    deadline = max(1.0, float(deadline))
    reserve = min(max(0.0, float(reserve)), deadline)
    room = max(0.0, deadline - reserve - _MARGIN_S)
    board = min(max(0.0, float(board)), room)
    sessions = min(max(0.0, float(sessions)), room - board)
    return PhaseSettings(deadline, reserve, board, sessions)


def _num(raw: Any, default: float) -> float:
    try:
        value = float(raw)
    except (TypeError, ValueError):
        return default
    return value if value == value and value >= 0 else default


def load_phase_settings() -> Optional[PhaseSettings]:
    """None when the feature flag is off (the code default)."""
    from hermes_cli.config import cfg_get
    from gateway.run import _load_gateway_config
    cfg = _load_gateway_config()

    def agent_key(key: str, env: str, default: float) -> Any:
        raw = os.getenv(env)
        return raw if raw is not None and raw.strip() else cfg_get(cfg, "agent", key, default=default)

    flag = agent_key("restart_phased", "HERMES_RESTART_PHASED", False)
    if str(flag).strip().lower() in _FALSE:
        return None
    return clamp_settings(
        _num(agent_key("restart_hard_deadline", "HERMES_RESTART_HARD_DEADLINE", 600), 600.0),
        _num(agent_key("restart_stop_reserve", "HERMES_RESTART_STOP_RESERVE", 45), 45.0),
        _num(agent_key("restart_board_budget", "HERMES_RESTART_BOARD_BUDGET", 360), 360.0),
        _num(agent_key("restart_sessions_budget", "HERMES_RESTART_SESSIONS_BUDGET", 120), 120.0),
    )


def anchor_deadline(runner, now: float) -> float:
    """Set the request's deadline once (monotonic); every later call returns the same instant."""
    if getattr(runner, "_restart_deadline_at", None) is None:
        runner._restart_anchor_at = now
        runner._restart_deadline_at = now + runner._restart_phase_settings.deadline_s
    return runner._restart_deadline_at


def clear_request(runner) -> None:
    """A request that ended without stopping (failed, cancelled): drop deadline and phase."""
    runner._restart_deadline_at = None
    runner._restart_anchor_at = None
    runner._restart_phase = None
    runner._restart_board_parked = False


def live_kanban_runs(runner) -> int:
    """Kanban runs this gateway owns that are still running, across every live board."""
    from hermes_cli.kanban_shutdown_park import count_owned_runs
    return count_owned_runs()


def decide_phase(runner, now: float) -> str:
    """The phase at ``now`` (monotonic). Never goes backwards."""
    s = runner._restart_phase_settings
    elapsed = now - runner._restart_anchor_at
    if elapsed >= s.force_at_s:
        return FORCE
    current = getattr(runner, "_restart_phase", None) or BOARD
    if current == SESSIONS:
        return SESSIONS
    if elapsed >= s.board_s or live_kanban_runs(runner) == 0:
        return SESSIONS
    return BOARD


def park_board_stragglers(runner) -> list[dict]:
    """End of the board budget: workers that never reached a safe point are parked (handoff first,
    retry budget untouched), then signalled. Best effort, runs once per request."""
    if getattr(runner, "_restart_board_parked", False):
        return []
    runner._restart_board_parked = True
    from hermes_cli.kanban_shutdown_park import park_owned_runs_best_effort, signal_parked
    parked = park_owned_runs_best_effort("gateway restart", handoff=TIMEOUT_HANDOFF)
    signal_parked(parked)
    return parked


TIMEOUT_HANDOFF = (
    "Parked by the gateway restart: the worker did not reach a safe point within the board budget, "
    "so this run was parked from files. Work on disk survives; re-run the step you were on."
)
FORCE_HANDOFF = (
    "Parked by the gateway restart deadline: the stop began while this run was in flight. "
    "Work on disk survives; re-run the step you were on."
)


def tick(runner, now: float) -> str:
    """One wait tick: advance the phase, run the transition side effects, publish on change."""
    anchor_deadline(runner, now)
    previous = getattr(runner, "_restart_phase", None)
    phase = decide_phase(runner, now)
    if phase != previous:
        runner._restart_phase = phase
        logger.info("Restart phase %s -> %s at +%.1fs of %.0fs: kanban runs live=%s",
                    previous, phase, now - runner._restart_anchor_at,
                    runner._restart_phase_settings.deadline_s, _safe_live(runner))
        runner._scale_to_zero_status("draining", "restart phase: status mark failed")
    if now - runner._restart_anchor_at >= runner._restart_phase_settings.board_s:
        park_board_stragglers(runner)
    return phase


def _safe_live(runner) -> Any:
    try:
        return live_kanban_runs(runner)
    except Exception:
        return "unknown"
