"""The host-level ``gateway_state.json`` a process in ANY profile home must read.

Split out of ``gateway/status.py`` (its FILE_LINES cap): one gateway serves every profile and
publishes its runtime status at the launch root, while a managed worker runs with
``HERMES_HOME=<root>/profiles/<name>`` where ``gateway.status.read_runtime_status`` finds no file.
The ordered-restart agent checkpoints read this record on a 0.3 s poll, so the path is exposed
separately to let a caller stat the file before parsing it.

``gateway.status`` re-exports both names, so every existing importer is unchanged.
"""
from __future__ import annotations

from pathlib import Path
from typing import Any, Optional

_RUNTIME_STATUS_FILE = "gateway_state.json"


def host_runtime_status_path() -> Path:
    """The ``gateway_state.json`` a process in ANY profile home must read: the launch root's."""
    from hermes_constants import get_default_hermes_root
    return Path(get_default_hermes_root()) / _RUNTIME_STATUS_FILE


def read_host_gateway_status() -> Optional[dict[str, Any]]:
    """The serving gateway's ``gateway_state.json``, read from a process in ANY profile home.

    A process that is the gateway itself (home == root) reads the same file either way.
    """
    from gateway.status import read_runtime_status
    return read_runtime_status(host_runtime_status_path())
