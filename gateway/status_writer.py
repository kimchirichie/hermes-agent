"""The one daemon thread that persists the gateway's runtime-status snapshot.

Split out of ``gateway/status.py`` (its FILE_LINES cap). Runtime status is diagnostic state, not
an event log: while one write is blocked in filesystem I/O, newer submissions replace the single
pending snapshot. That bounds memory and keeps every status producer off asyncio.

``gateway.status`` re-exports ``_RuntimeStatusWriter`` and owns the module-level writer instance,
the on-disk merge and the state lock, because those are the write path's contract.
"""
from __future__ import annotations

import copy
import logging
import threading
import time
from pathlib import Path
from typing import Any, Callable, Optional

logger = logging.getLogger(__name__)


class _RuntimeStatusWriter:
    """Persist the latest complete status snapshot on one daemon thread."""

    def __init__(self, write_fn: Optional[Callable[[Path, dict[str, Any]], None]] = None):
        self._write_fn = write_fn
        self._condition = threading.Condition()
        self._pending: Optional[tuple[int, Path, dict[str, Any]]] = None
        self._writing_generation = 0
        self._submitted_generation = 0
        self._completed_generation = 0
        self._successful_generation = 0
        self._last_error: Optional[BaseException] = None
        self._failure_logged = False
        self._thread: Optional[threading.Thread] = None

    def submit(self, path: Path, payload: dict[str, Any]) -> int:
        with self._condition:
            self._submitted_generation += 1
            generation = self._submitted_generation
            self._pending = (generation, path, copy.deepcopy(payload))
            if self._thread is None or not self._thread.is_alive():
                self._thread = threading.Thread(
                    target=self._run, daemon=True, name="gateway-runtime-status-writer")
                self._thread.start()
            self._condition.notify_all()
            return generation

    def wait(self, generation: int, timeout: Optional[float] = None) -> bool:
        """Block until ``generation`` (or a later snapshot) is persisted; ``False`` on timeout/failure."""
        deadline = None if timeout is None else time.monotonic() + max(timeout, 0.0)
        with self._condition:
            while (state := self.settled(generation)) is None:
                if deadline is None:
                    self._condition.wait()
                    continue
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return False
                self._condition.wait(timeout=remaining)
            if not state and timeout is None and self._last_error is not None:
                raise self._last_error
            return state

    def flush(self, timeout: float = 2.0) -> bool:
        with self._condition:
            generation = self._submitted_generation
        return generation == 0 or self.wait(generation, timeout=timeout)

    def settled(self, generation: int) -> Optional[bool]:
        """``True`` once ``generation`` persisted, ``False`` once it can no longer, else ``None``."""
        with self._condition:
            if self._successful_generation >= generation:
                return True
            no_more_work = (
                self._completed_generation >= generation
                and self._writing_generation == 0
                and self._pending is None
            )
            return False if no_more_work else None

    def _run(self) -> None:
        from gateway.status import _merge_over_on_disk, _write_json_file

        while True:
            with self._condition:
                while self._pending is None:
                    self._condition.wait()
                generation, path, payload = self._pending
                self._pending = None
                self._writing_generation = generation
            error: Optional[BaseException] = None
            try:
                (self._write_fn or _write_json_file)(path, _merge_over_on_disk(path, payload))
            except BaseException as exc:
                error = exc
            with self._condition:
                self._writing_generation = 0
                self._completed_generation = max(self._completed_generation, generation)
                if error is None:
                    self._successful_generation = max(self._successful_generation, generation)
                    self._last_error = None
                else:
                    self._last_error = error
                self._condition.notify_all()
            if error is None:
                if self._failure_logged:
                    logger.info("Gateway runtime-status persistence recovered")
                    self._failure_logged = False
            elif not self._failure_logged:
                logger.warning(
                    "Failed to persist gateway runtime status; later updates will retry: %s", error)
                self._failure_logged = True
            else:
                logger.debug("Failed to persist gateway runtime status: %s", error)
