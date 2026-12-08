"""Best-effort runtime-status publication for the gateway.

Split out of ``gateway/run.py`` (its FILE_LINES cap): the callers keep importing the name from
``gateway.run``, which re-exports it. Persistence must never abort or block the caller — status
is diagnostic, and a failed write must not fail a turn or a shutdown.
"""
from __future__ import annotations

import logging
from typing import Any

logger = logging.getLogger(__name__)


def _write_runtime_status_quiet(**fields: Any) -> None:
    """Best-effort status publication; persistence must never abort or block the caller."""
    try:
        from gateway.status import publish_runtime_status
        publish_runtime_status(**fields)
    except Exception:
        logger.debug("runtime status publication failed", exc_info=True)
