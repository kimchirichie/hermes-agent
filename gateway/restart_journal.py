"""The ordered restart's drain journal: ``<hermes_home>/state/restart_journal.jsonl`` (§10).

One append-only JSON line per tick and per event (``request``, ``phase``, ``tick``, ``park``,
``signal``, ``force``, ``stop``, ``boot-resume``), ids and counts only. Rotates at
:data:`MAX_BYTES` and keeps two files, so the journal never grows past ~2 MB.

``restart_id`` is the artifact the boot settlement (§7.2) trusts in place of a stop receipt that
does not exist: the ``request`` line mints it, ``force``/``stop`` repeat it with the epochs of the
instance that is stopping, and ``boot-resume`` repeats it again on the next boot.
"""
from __future__ import annotations

import json
import logging
import os
import secrets
import time
from pathlib import Path
from typing import Any, Optional

logger = logging.getLogger("gateway.run")

NAME = "restart_journal.jsonl"
MAX_BYTES = 1_000_000


def state_dir() -> Path:
    from hermes_constants import get_default_hermes_root
    path = get_default_hermes_root() / "state"
    path.mkdir(parents=True, exist_ok=True)
    return path


def journal_path() -> Path:
    return state_dir() / NAME


def new_restart_id() -> str:
    return f"r{int(time.time())}-{os.getpid()}-{secrets.token_hex(3)}"


def record(event: str, restart_id: Optional[str], **fields: Any) -> None:
    """Append one line; never raises (a journal failure must not touch a restart)."""
    try:
        path = journal_path()
        line = json.dumps({"t": round(time.time(), 3), "event": event, "restart_id": restart_id, **fields},
                          sort_keys=True, default=str)
        try:
            if path.stat().st_size >= MAX_BYTES:
                os.replace(path, path.with_name(NAME + ".1"))
        except FileNotFoundError:
            pass
        with open(path, "a", encoding="utf-8") as fh:
            fh.write(line + "\n")
    except Exception:
        logger.debug("restart journal write failed", exc_info=True)


def read_lines(since: float = 0.0) -> list[dict]:
    """Every parseable line newer than ``since``, oldest first, across both files."""
    lines: list[dict] = []
    try:
        base = journal_path()
    except OSError:
        return lines
    for path in (base.with_name(NAME + ".1"), base):
        try:
            text = path.read_text(encoding="utf-8")
        except OSError:
            continue
        for raw in text.splitlines():
            try:
                row = json.loads(raw)
            except ValueError:
                continue
            if isinstance(row, dict) and float(row.get("t") or 0) >= since:
                lines.append(row)
    return lines


def last_restart(now: float, lookback_s: float) -> Optional[dict]:
    """The newest restart inside the lookback: ``{restart_id, request, stops, resumed}``.

    ``stops`` are the ``force``/``stop`` lines written by the instance that stopped for it; with
    none, nothing downstream may treat that restart as having been this gateway's own stop.
    """
    lines = read_lines(now - lookback_s)
    request = next((r for r in reversed(lines) if r.get("event") == "request" and r.get("restart_id")), None)
    if request is None:
        return None
    rid = request["restart_id"]
    mine = [r for r in lines if r.get("restart_id") == rid]
    return {
        "restart_id": rid,
        "request": request,
        "stops": [r for r in mine if r.get("event") in ("force", "stop")],
        "resumed": any(r.get("event") == "boot-resume" for r in mine),
    }
