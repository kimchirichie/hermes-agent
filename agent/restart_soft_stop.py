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

**Ordered restarts (``agent.restart_ordered``).** Under the ordered flag the same published
record also bounds the ONE provider request in flight: :func:`restart_pause_bound` is the
deadline a monitor may honour, :func:`restart_pause_error` the ``RestartPauseError`` a retry
boundary raises instead of opening another attempt, and :func:`pause_surface` decides whether
that pause parks a kanban card or soft-stops a chat turn. A phase is honoured only while the
published wall-clock ``restart_deadline_at`` is more than :data:`_DEADLINE_MARGIN_S` in the
future, so a gateway that died without booting again cannot make workers pause forever.
"""
from __future__ import annotations

import logging
import os
import time
from dataclasses import dataclass
from typing import Any, Optional

logger = logging.getLogger(__name__)

# hermes_cli/config_defaults.py ``agent.restart_soft_stop_turns`` (default true), bridged to the
# env var by gateway/run.py's presence-sensitive agent bridge so this module never reads config.
CONFIG_KEY = "restart_soft_stop_turns"
ENV_KEY = "HERMES_RESTART_SOFT_STOP_TURNS"

# hermes_cli/config_defaults.py ``agent.restart_request_completion_cap``: seconds one in-flight
# provider request may take after the pause is requested, counted from the attempt's own start.
CAP_CONFIG_KEY = "restart_request_completion_cap"
CAP_ENV_KEY = "HERMES_RESTART_REQUEST_COMPLETION_CAP"
DEFAULT_REQUEST_COMPLETION_CAP = 120.0

# turn_exit_reason for a turn that stopped itself for a pending restart. The gateway keys the
# resume_pending write on it, so it must stay distinct from every interrupt reason.
EXIT_REASON = "soft_stop_restart_pending"

# The resume reason recorded for the session. Must be one of the auto-resume reasons
# (gateway/run.py ``_AUTO_RESUME_REASONS``) or boot would leave the marker unclaimed.
RESUME_REASON = "restart_interrupted"

# Which pause a turn takes when the ordered deadline is reached.
SURFACE_KANBAN = "kanban"   # park the card (``agent/kanban_restart_pause.py``)
SURFACE_CHAT = "chat"       # soft-stop, the gateway writes ``resume_pending``

# A published phase is honoured only while its wall-clock deadline is more than this far in
# the future: a stale file left by a gateway that died without booting again must not pause
# workers forever (plan §5, r1 I2).
_DEADLINE_MARGIN_S = 5.0

_PHASES = frozenset({"board", "sessions", "force"})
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


# ── ordered restarts (``agent.restart_ordered``) ────────────────────────────────────────────

@dataclass(frozen=True)
class RestartRecord:
    """One read of the published restart record, as an agent-side checkpoint sees it.

    ``phase``/``deadline_at``/``ordered`` come from the same snapshot, so a reader can never see
    "phase without mode"; ``honoured`` is True only while the record may pause work (§5 bound).
    """

    phase: Optional[str]
    deadline_at: Optional[float]
    ordered: bool
    honoured: bool


_NO_RECORD = RestartRecord(None, None, False, False)

# The monitor polls at 0.3 s while one call is open; a small file stat + parse per poll is real
# I/O on a hot path. Cache the parsed fields by (mtime, size) for a second, and re-check the file
# only then. ``honoured`` is recomputed per call from the cached fields, so a deadline passing
# between two reads is never hidden by the cache.
_RECORD_CACHE: dict[str, Any] = {"key": None, "fields": None, "at": 0.0}
_RECORD_CACHE_TTL_S = 1.0


def _read_record_fields() -> Optional[tuple]:
    """``(phase, deadline_at, ordered)`` from the published record, cached ~1 s by file identity."""
    try:
        from gateway.status import host_runtime_status_path

        path = host_runtime_status_path()
        stat = path.stat()
        key = (str(path), stat.st_mtime_ns, stat.st_size)
    except (OSError, ImportError):  # no record on disk, or the status module is unavailable
        return None
    now = time.time()
    cached = _RECORD_CACHE
    if cached["key"] == key and now - cached["at"] < _RECORD_CACHE_TTL_S:
        return cached["fields"]
    try:
        from gateway.status import read_host_gateway_status

        record = read_host_gateway_status()
    except Exception:
        logger.debug("restart-record read failed", exc_info=True)
        return None
    if not isinstance(record, dict):
        fields = None
    else:
        phase = record.get("restart_phase")
        phase = phase if isinstance(phase, str) and phase in _PHASES else None
        raw_deadline = record.get("restart_deadline_at")
        try:
            deadline_at = float(raw_deadline) if raw_deadline is not None else None
        except (TypeError, ValueError):
            deadline_at = None
        fields = (phase, deadline_at, record.get("restart_ordered") is True)
    cached.update(key=key, fields=fields, at=now)
    return fields


def restart_record(now: Optional[float] = None) -> RestartRecord:
    """The published restart record, read once per ~1 s; ``_NO_RECORD`` when absent/unreadable.

    Honoured only when ``restart_ordered`` is true, the phase is one of ``board``/``sessions``/
    ``force``, and the published wall-clock ``restart_deadline_at`` is more than
    :data:`_DEADLINE_MARGIN_S` in the future. Never raises.
    """
    fields = _read_record_fields()
    if fields is None:
        return _NO_RECORD
    phase, deadline_at, ordered = fields
    current = time.time() if now is None else now
    honoured = bool(ordered and phase and deadline_at is not None
                    and deadline_at > current + _DEADLINE_MARGIN_S)
    return RestartRecord(phase, deadline_at, ordered, honoured)


def request_completion_cap() -> float:
    """``agent.restart_request_completion_cap`` in seconds (default 120); never raises."""
    raw = os.environ.get(CAP_ENV_KEY)
    if raw is not None and raw.strip():
        try:
            value = float(raw)
        except ValueError:
            return DEFAULT_REQUEST_COMPLETION_CAP
        return value if value > 0 else DEFAULT_REQUEST_COMPLETION_CAP
    try:
        from hermes_cli.config import load_config_readonly

        cfg = load_config_readonly() or {}
        value = ((cfg.get("agent") or {}) if isinstance(cfg, dict) else {}).get(CAP_CONFIG_KEY)
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            return float(value) if float(value) > 0 else DEFAULT_REQUEST_COMPLETION_CAP
    except Exception:
        logger.debug("restart_request_completion_cap unreadable; using the default", exc_info=True)
    return DEFAULT_REQUEST_COMPLETION_CAP


def pause_surface(agent: Any, record: Optional[RestartRecord] = None) -> Optional[str]:
    """Which pause this turn takes under a LIVE ordered phase: ``kanban``/``chat``, else None.

    The monitor's dynamic deadline and the retry boundaries consume the same record but act
    differently per surface (r3 reviewer note 1): a kanban worker parks its card and exits
    ``kanban_restart_pause``; a gateway chat turn soft-stops and exits
    ``soft_stop_restart_pending``, which is what makes the gateway write ``resume_pending``.
    A cron, delegation or api_server run is neither: it keeps working (today's behaviour).

    Chat is paused only in ``sessions``/``force``: §1/§5 say sessions stop after the board is
    quiet, so during the ``board`` phase a chat turn keeps working — the same rule the
    step-boundary soft stop (``soft_stop_requested``) already follows. Pausing chat in the board
    phase would soft-stop a gateway turn on any API error, stream retry or the 120 s cap while the
    board is still draining, which is the opposite of "board first, sessions last". Kanban stays
    paused in every phase.
    """
    rec = record if record is not None else restart_record()
    if not rec.honoured:
        return None
    if os.environ.get("HERMES_KANBAN_TASK"):
        try:
            from tools.kanban_tools import _is_dispatcher_owned_worker
            if _is_dispatcher_owned_worker():
                return SURFACE_KANBAN
        except Exception:
            logger.debug("kanban ownership check failed for the restart pause", exc_info=True)
    if rec.phase in ("sessions", "force") and bool(getattr(agent, "_restart_soft_stop_eligible", False)) and enabled():
        return SURFACE_CHAT
    return None


def restart_pause_bound(agent: Any, call_started: float, now: Optional[float] = None) -> Optional[float]:
    """The wall-clock instant this in-flight request must be cut at, else None.

    ``min(restart_deadline_at, call_started + restart_request_completion_cap)`` — the cap is
    anchored at the attempt's own start, so a call already older than the cap gets no fresh
    budget, and the pause deadline never extends past the restart's own deadline.
    """
    record = restart_record(now)
    if pause_surface(agent, record) is None or record.deadline_at is None:
        return None
    return min(record.deadline_at, float(call_started) + request_completion_cap())


def pause_deadline_reached(agent: Any, call_started: float, now: Optional[float] = None) -> bool:
    """True when the ordered pause deadline for this attempt has passed."""
    bound = restart_pause_bound(agent, call_started, now)
    return bound is not None and (time.time() if now is None else now) >= bound


class RestartPauseError(Exception):
    """The ordered restart's pause, raised at a retry boundary instead of opening another attempt.

    Deliberately NOT a ``TimeoutError``/``OSError`` subclass: the stream retry loop classifies
    transient transport errors by type, and a pause must never be retried, rotated onto another
    credential, or turned into a fallback (plan §4.2). ``surface`` names which pause consumes it
    (``kanban`` parks the card, ``chat`` soft-stops the turn).
    """

    def __init__(self, surface: Optional[str] = None, message: Optional[str] = None):
        self.surface = surface or SURFACE_KANBAN
        super().__init__(message or (
            "Gateway restart: the board is stopping, so this request is not retried "
            "(agent.restart_ordered)."
            if self.surface == SURFACE_KANBAN else
            "Gateway restart: this turn is stopping at a safe point; it resumes after the restart."
        ))


def pause_error(agent: Any, call_started: Optional[float] = None) -> Optional[RestartPauseError]:
    """The ``RestartPauseError`` this turn's pause should raise, or None when no pause applies.

    ``call_started`` (the in-flight attempt's own start) applies the ordered deadline; without it
    the pause applies as soon as a live ordered phase exists (the retry boundary before attempt 2).
    """
    record = restart_record()
    surface = pause_surface(agent, record)
    if surface is None:
        return None
    if call_started is not None and record.deadline_at is not None:
        bound = min(record.deadline_at, float(call_started) + request_completion_cap())
        if time.time() < bound:
            return None
    return RestartPauseError(surface)

