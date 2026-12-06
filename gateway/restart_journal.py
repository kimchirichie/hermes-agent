"""The drain journal: one append-only JSONL line per published tick and per restart event (§10).

``gateway_state.json`` is a single slot, so nothing about a restart in progress survives it. This
file is the evidence trail the rollout (§11) is measured from: ``request``, ``phase``, ``park``,
``signal``, ``force``, ``hold`` and ``boot-resume`` lines, each carrying the ``restart_id`` minted
at request time. ``restart_id`` is not decoration: §7.2 settles an ``unknown`` admission only
against a ``force``/``boot-resume`` line carrying that id.

Lines hold ids and counts only — board/task ids, pids, phase names, elapsed seconds. No prompts, no
goals, no comment bodies. Rotated at :data:`ROTATE_BYTES` (1 MB), keeping the previous file as
``restart_journal.1.jsonl`` so a restart's first lines survive a long one.

Written only under ``agent.restart_ordered`` (the callers gate on ``settings.ordered``), so a
flag-off gateway writes nothing and today's paths are byte-for-byte unchanged. Every write is
best-effort: a journal failure must never hold or fail a restart.
"""
from __future__ import annotations

import json
import logging
import os
import time
import uuid
from pathlib import Path
from typing import Any, Iterator, Optional

logger = logging.getLogger("gateway.run")

JOURNAL_NAME = "restart_journal.jsonl"
ROTATED_NAME = "restart_journal.1.jsonl"
ROTATE_BYTES = 1_000_000


def _state_dir() -> Path:
    """The launch root's ``state/`` — the same home ``restart_resume`` and ``gateway_state.json``
    use, so a gateway and a boot sweep in any profile home read one journal."""
    from hermes_constants import get_default_hermes_root

    path = Path(get_default_hermes_root()) / "state"
    path.mkdir(parents=True, exist_ok=True)
    return path


def journal_path() -> Path:
    """``<hermes_home>/state/restart_journal.jsonl``."""
    return _state_dir() / JOURNAL_NAME


def mint_restart_id(now: Optional[float] = None) -> str:
    """A sortable id, minted once per request: ``<utc stamp>-<8 hex>``."""
    stamp = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime(now if now is not None else time.time()))
    return f"{stamp}-{uuid.uuid4().hex[:8]}"


def _rotate(path: Path) -> None:
    """Move a full journal aside; the previous rotation is replaced (keep two files)."""
    try:
        if path.stat().st_size < ROTATE_BYTES:
            return
        os.replace(path, path.with_name(ROTATED_NAME))
    except OSError:
        pass


def append(record: dict[str, Any]) -> None:
    """Append one JSON line. Never raises: a journal write must not block a restart."""
    try:
        path = journal_path()
        _rotate(path)
        with open(path, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(record, sort_keys=True, separators=(",", ":")) + "\n")
    except Exception:
        logger.debug("restart journal write failed", exc_info=True)


def write(kind: str, restart_id: Optional[str], **fields: Any) -> None:
    """One event line: ``kind``, ``restart_id``, ``at`` plus the caller's ids/counts. Never raises."""
    try:
        record: dict[str, Any] = {"kind": kind, "restart_id": restart_id, "at": round(time.time(), 3)}
        record.update({key: value for key, value in fields.items() if value is not None})
        append(record)
    except Exception:
        logger.debug("restart journal event %s failed", kind, exc_info=True)


def records() -> Iterator[dict]:
    """Every readable line, oldest first, from the rotated file then the current one."""
    path = journal_path()
    for candidate in (path.with_name(ROTATED_NAME), path):
        try:
            text = candidate.read_text(encoding="utf-8-sig")
        except OSError:
            continue
        for line in text.splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                record = json.loads(line)
            except ValueError:
                continue
            if isinstance(record, dict):
                yield record


def latest_restart_id() -> Optional[str]:
    """The newest ``request``/``force``/``boot-resume`` line's id, else None (§7.2's artifact)."""
    newest: Optional[str] = None
    for record in records():
        if record.get("kind") in ("request", "force", "boot-resume") and record.get("restart_id"):
            newest = str(record["restart_id"])
    return newest


def has_line(restart_id: str, kinds: tuple[str, ...]) -> bool:
    """True when a line of one of ``kinds`` carries ``restart_id`` (what §7.2 settlement needs)."""
    return any(record.get("restart_id") == restart_id and record.get("kind") in kinds
               for record in records())
