"""Admission closure: no new work may be admitted while an ordered restart is in progress (§4.1).

The kanban dispatcher already gates on ``runner._restart_requested``. This module closes the two
remaining doors — a cron tick and a delegation spawn — so a restart cannot acquire work it is
waiting to drain.

Two predicates, one per side of the process boundary:

* :func:`restart_admission_closed` (gateway side, ``runner`` in hand) is the immediate answer used
  by the in-process cron ticker: ordered, and a restart has been requested or the process is
  draining.
* :func:`admission_closed` (agent side, no runner) reads the published restart record. A
  ``delegate_task`` spawn runs inside a turn, which cannot see the runner object; the record is
  the only shared channel, and it carries the mode (``restart_ordered``) next to the phase.

Both are False with the flag off, so today's paths are unchanged. The cron gate is installed on the
**in-process scheduler only** (``gateway/run_bootstrap.py``): a profile whose cron runs under a
separate provider is not gated by this plan, and that scope limit is pinned by
``tests/cron/test_restart_dispatch_gate.py`` rather than assumed.
"""
from __future__ import annotations

import logging

logger = logging.getLogger(__name__)


def restart_admission_closed(runner) -> bool:
    """True while an ordered restart is in progress in *runner*: no new work may be admitted.

    Immediate (in-process state, no file read), so a cron tick in the same process sees the request
    on its first tick after ``request_restart``. Flag off — including ``restart_phased`` alone —
    returns False, which is today's path.
    """
    settings = getattr(runner, "_restart_phase_settings", None)
    if not getattr(settings, "ordered", False):
        return False
    return bool(getattr(runner, "_restart_requested", False) or getattr(runner, "_draining", False))


def admission_closed() -> bool:
    """True while the gateway that serves this process is doing an ordered restart.

    Reads the published record once (cached ~1 s by file identity in ``agent/restart_soft_stop``),
    and honours it under the same §5 bound every other agent-side checkpoint uses: ordered, a known
    phase, and a live ``restart_deadline_at``. A record left behind by a gateway that died without
    booting again therefore closes nothing. Never raises.
    """
    try:
        from agent.restart_soft_stop import restart_record

        return bool(restart_record().honoured)
    except Exception:
        logger.debug("restart admission check failed", exc_info=True)
        return False


def refusal_message(what: str) -> str:
    """The tool-error text a refused spawn returns: names the restart, not a generic refusal."""
    return (f"{what} is refused while a gateway restart is winding down: the gateway is closing "
            "admission so the restart cannot acquire new work. Retry after it comes back up.")
