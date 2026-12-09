"""The overnight voice session's durable trail across an ordered restart (§7.3).

Live-voice leases are process-local and expire after 900 s idle, so by the time a restart stops the
gateway an idle overnight session holds no lease and would get no resume turn. This module keeps two
small files under ``<hermes_home>/state``:

* ``voice_last_session.json``: one entry per profile, stamped by ``active_voice.open_session`` and
  ``touch_session`` (throttled to one write per :data:`THROTTLE_S` per profile).
* ``restart_resume_intent.json``: written when an ordered restart stops the gateway, from the
  records above that are younger than ``agent.restart_voice_intent_max_age`` and whose
  ``process_pid`` is the stopping process or a dead one; at most :data:`MAX_INTENTS` entries.

Both are written only under ``agent.restart_ordered``. Boot reads the intent once and deletes it
(``gateway.restart_resume.resume_voice_sessions``).
"""
from __future__ import annotations

import json
import logging
import os
import time
from pathlib import Path
from typing import Any, Optional

logger = logging.getLogger("gateway.run")

LAST_NAME = "voice_last_session.json"
INTENT_NAME = "restart_resume_intent.json"
THROTTLE_S = 60.0
MAX_INTENTS = 4
DEFAULT_MAX_AGE_S = 43200.0

_last_write: dict[str, float] = {}


def _state_dir() -> Path:
    from gateway.restart_journal import state_dir
    return state_dir()


def _read(path: Path) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return None


def _write(path: Path, payload: Any) -> None:
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(payload, indent=2, sort_keys=True), encoding="utf-8")
    tmp.replace(path)


def _ordered_enabled() -> bool:
    try:
        from gateway.restart_phases import load_phase_settings
        settings = load_phase_settings()
        return bool(settings is not None and settings.ordered)
    except (ImportError, OSError, ValueError):  # no readable config: the flag is off
        return False


def _profile() -> str:
    try:
        from hermes_cli.profiles import current_profile_name
        return current_profile_name("default") or "default"
    except (ImportError, OSError, ValueError):
        return "default"


def stamp(session_id: Any, session_key: Any, *, now: Optional[float] = None) -> bool:
    """Record that a live-voice turn happened on this session. True when a record was written.

    Throttled per profile, and only under ``agent.restart_ordered``; never raises (a talkative
    voice session must not pay for, or break on, this file).
    """
    sid, key = str(session_id or "").strip(), str(session_key or "").strip()
    if not sid and not key:
        return False
    profile = _profile()
    clock = time.time() if now is None else now
    if clock - _last_write.get(profile, float("-inf")) < THROTTLE_S:
        return False
    _last_write[profile] = clock  # also when the flag is off: the config is read once a minute, not per turn
    try:
        if not _ordered_enabled():
            return False
        path = _state_dir() / LAST_NAME
        records = _read(path)
        records = records if isinstance(records, dict) else {}
        records[profile] = {"profile": profile, "session_key": key, "session_id": sid, "platform": "local",
                            "last_voice_at": clock, "process_pid": os.getpid()}
        _write(path, records)
        return True
    except Exception:
        logger.debug("voice_last_session stamp failed", exc_info=True)
        return False


def max_age_s() -> float:
    from hermes_cli.config import cfg_get
    from gateway.run import _load_gateway_config
    try:
        value = float(cfg_get(_load_gateway_config(), "agent", "restart_voice_intent_max_age",
                              default=DEFAULT_MAX_AGE_S))
        return value if value > 0 else DEFAULT_MAX_AGE_S
    except (ImportError, OSError, TypeError, ValueError):
        return DEFAULT_MAX_AGE_S


def _pid_stopped(pid: Any, stopping_pid: int) -> bool:
    try:
        pid = int(pid)
    except (TypeError, ValueError):
        return False
    if pid == stopping_pid:
        return True
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return True
    except PermissionError:
        return False
    return False


def write_resume_intent(restart_id: Optional[str], *, now: Optional[float] = None,
                        stopping_pid: Optional[int] = None) -> list[dict]:
    """Turn the durable records into ``restart_resume_intent.json`` at the stop. Never raises."""
    clock = time.time() if now is None else now
    me = os.getpid() if stopping_pid is None else stopping_pid
    try:
        records = _read(_state_dir() / LAST_NAME)
        if not isinstance(records, dict):
            return []
        limit = max_age_s()
        intents = [
            {"profile": r["profile"], "session_key": r.get("session_key", ""), "session_id": r.get("session_id", ""),
             "platform": "local", "voice": True, "at": clock, "restart_id": restart_id}
            for r in sorted((r for r in records.values() if isinstance(r, dict) and r.get("profile")),
                            key=lambda r: -float(r.get("last_voice_at") or 0))
            if clock - float(r.get("last_voice_at") or 0) <= limit and _pid_stopped(r.get("process_pid"), me)
        ][:MAX_INTENTS]
        _write(_state_dir() / INTENT_NAME, intents)
        return intents
    except Exception:
        logger.warning("restart voice intent not written", exc_info=True)
        return []


def claim_intents() -> list[dict]:
    """Read and DELETE the intent file in one step: a second boot finds nothing to resume twice."""
    path = _state_dir() / INTENT_NAME
    intents = _read(path)
    try:
        path.unlink(missing_ok=True)
    except OSError:
        logger.warning("restart voice intent could not be removed", exc_info=True)
    return [i for i in intents if isinstance(i, dict)] if isinstance(intents, list) else []
