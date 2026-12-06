"""Delivery origin for a shared CLI/gateway command.

Split out of ``gateway/run.py`` (its FILE_LINES cap): ``gateway/run_busy.py`` imports this
through ``gateway.run``, which re-exports it, so no importer changes.
"""
from __future__ import annotations

from typing import Any, Optional


def _command_origin_for_source(source: Any) -> Optional[dict]:
    """Delivery origin for a shared CLI/gateway command so its job replies to this chat/thread."""
    platform = getattr(source.platform, "value", None) or str(getattr(source, "platform", "") or "")
    chat_id = getattr(source, "chat_id", None)
    if not (platform and chat_id):
        return None
    return {
        "platform": platform,
        "chat_id": str(chat_id),
        "chat_name": getattr(source, "chat_name", None),
        "thread_id": getattr(source, "thread_id", None)}
