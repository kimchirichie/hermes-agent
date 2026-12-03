"""Soft-stop a gateway chat turn at the next step boundary while a restart is pending.

An in-band restart (``/restart``, SIGUSR1, ``hermes update``) is "restart when idle": the
gateway keeps serving and restarts at the first moment no work is in flight. ``await_idle``
counts chat turns, so one long tool loop holds the restart open for as long as it runs. This
module lets that turn finish the tool call it is in and stop before the NEXT iteration: the
conversation loop asks :func:`soft_stop_requested` at its step boundary (``begin_iteration``).

The cue is the same one the kanban restart bridge reads: ``restart_requested`` in
``gateway_state.json``, published by ``gateway/restart_when_idle.py`` on its first wait tick.
No new marker or lock file. The gateway then marks the session ``resume_pending`` so the
existing boot auto-continue (``gateway/run.py::_schedule_resume_pending_sessions``) finishes
the work after the restart.

Only gateway chat turns are armed (``agent._restart_soft_stop_eligible``, set by the turn
runner). Cron runs, delegations, api_server runs and kanban workers never take this path:
cron and delegations drain on their own budget and a kanban worker learns about the restart
from its own steer cue (``tools/kanban_tools.py::inject_restart_cue_from_env``).
"""
from __future__ import annotations

import logging
import os
from typing import Any, Optional

logger = logging.getLogger(__name__)

# hermes_cli/config_defaults.py ``agent.restart_soft_stop_turns`` (default true), bridged to the
# env var by gateway/run.py's presence-sensitive agent bridge so this module never reads config.
CONFIG_KEY = "restart_soft_stop_turns"
ENV_KEY = "HERMES_RESTART_SOFT_STOP_TURNS"

# turn_exit_reason for a turn that stopped itself for a pending restart. The gateway keys the
# resume_pending write on it, so it must stay distinct from every interrupt reason.
EXIT_REASON = "soft_stop_restart_pending"

# The resume reason recorded for the session. Must be one of the auto-resume reasons
# (gateway/run.py ``_AUTO_RESUME_REASONS``) or boot would leave the marker unclaimed.
RESUME_REASON = "restart_interrupted"

_FALSE_VALUES = frozenset({"0", "false", "no", "off", "disable", "disabled"})


def enabled() -> bool:
    """Whether ``agent.restart_soft_stop_turns`` allows the soft stop (default: yes)."""
    raw = os.environ.get(ENV_KEY)
    if raw is None or not raw.strip():
        return True
    return raw.strip().lower() not in _FALSE_VALUES


def restart_pending() -> bool:
    """True when a LIVE gateway published ``restart_requested``; never raises.

    A stale snapshot (``updated_at`` older than the runtime-status TTL) is ignored: the file
    outlives an ungracefully-killed gateway, and acting on its leftover flag would soft-stop
    every turn of the next boot.
    """
    try:
        from gateway.status import read_host_gateway_status, runtime_status_is_stale

        record = read_host_gateway_status()
        if not isinstance(record, dict) or not record.get("restart_requested"):
            return False
        return not runtime_status_is_stale(record)
    except Exception:
        logger.debug("restart-pending check failed", exc_info=True)
        return False


def restart_phase() -> Optional[str]:
    """The published phase of a pending phased restart (``board``/``sessions``/``force``), else None.

    None for a gateway with ``agent.restart_phased`` off: it never publishes the key.
    """
    try:
        from gateway.status import read_host_gateway_status

        record = read_host_gateway_status()
        phase = record.get("restart_phase") if isinstance(record, dict) else None
        return phase if isinstance(phase, str) and phase else None
    except Exception:
        logger.debug("restart-phase check failed", exc_info=True)
        return None


def soft_stop_requested(agent: Any) -> bool:
    """True when THIS turn must stop at the next step boundary for a pending restart.

    Under a phased restart chat turns keep working through the ``board`` phase and stop only once
    the board is quiet (``sessions``) or the deadline force begins.
    """
    if not (bool(getattr(agent, "_restart_soft_stop_eligible", False)) and enabled() and restart_pending()):
        return False
    phase = restart_phase()
    return phase is None or phase in ("sessions", "force")


def is_soft_stop_result(result: Any) -> bool:
    """True for the turn result of a restart soft stop (the gateway writes the resume marker)."""
    return (isinstance(result, dict)
            and result.get("interrupted") is True
            and result.get("turn_exit_reason") == EXIT_REASON)
