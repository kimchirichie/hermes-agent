"""Which chat sessions have a live voice session open, so their BACKGROUND turns are spoken.

A turn's mode is a property of the turn (``gateway.session_surface``): only a live-voice
delegation is MODE=voice. That rule is right for turns the user spoke, and wrong for the one
case where the user is holding a microphone but said nothing: an async delegation completion
(``[ASYNC DELEGATION BATCH COMPLETE …]``) or a background process notice that lands while a
live voice session is open. Read aloud is the only delivery the person can hear, and a
MODE=text reply arrives as a markdown wall the voice layer would either read verbatim or drop.

So a live voice session is a fact about the CONNECTION, and this module is the one place that
knows it. While a ``session_id`` (or its ``session_key``) is open here, the notification turn
that entry runs is stamped MODE=voice and Hermes naturally answers in the spoken contract —
one crisp headline, then ``---``, then the detail card that stays in the chat. The moment the
session closes (or its lease expires) the same entry reverts to MODE=text.

Scope, deliberately:

* in-memory and process-local. It describes live sockets on THIS gateway, never durable state:
  a restart drops the microphone with it, and nothing can be "still in voice mode" after a boot.
* OPT-OUT. Absent entry, expired entry, unknown key, unreadable clock: text. A voice stamp is
  only ever granted on positive evidence, so a stale or missing registry degrades to today's
  behaviour instead of speaking text nobody asked to hear.
* one writer per socket: ``open_session`` from the voice-live session endpoint,
  ``touch_session`` from every live-voice turn (traffic is liveness), ``close_session`` from
  the close endpoint. Expiry is the safety net for a client that dies without closing.
* aliases are one lease: the ids a session was opened with travel together, so closing by
  either one ends it (a close that left the session key live would speak a session twice).

Typed user turns never consult this registry: their mode comes from their own submit fields,
so a text turn stays text even while the speaker is open.
"""

from __future__ import annotations

import json
import logging
import os
import threading
import time
from pathlib import Path
from typing import Any, Iterable, Optional

from gateway.session_surface import TurnMode, turn_mode

logger = logging.getLogger(__name__)

# A voice connection that has sent nothing (no session open, no voice turn, no close) for this
# long is gone: the client crashed or lost the network and no close will ever arrive. 15 minutes
# covers a long spoken turn with a slow tool; anything older is a leak, not a conversation.
DEFAULT_TTL_SECONDS = 900.0
TTL_ENV = "HERMES_ACTIVE_VOICE_TTL_SECONDS"

# ``_monotonic`` is a module attribute so a test can drive the clock instead of sleeping.
_monotonic = time.monotonic

_lock = threading.Lock()
# One lease per open socket: its lookup keys -> (expiry, duration). A handful of live voice
# sessions per gateway at most, so the linear scans below are cheaper than an index would be.
_leases: dict[tuple[str, ...], tuple[float, float]] = {}


def ttl_seconds() -> float:
    """The lease a live voice session gets: ``HERMES_ACTIVE_VOICE_TTL_SECONDS`` or 15 minutes.

    A non-positive or unparsable value falls back to the default rather than to "never expires":
    an entry that can never expire is exactly the stuck-voice mode this registry exists to avoid.
    """
    raw = os.environ.get(TTL_ENV)
    try:
        value = float(raw) if raw is not None and str(raw).strip() else DEFAULT_TTL_SECONDS
    except (TypeError, ValueError):
        return DEFAULT_TTL_SECONDS
    return value if value > 0 else DEFAULT_TTL_SECONDS


def _keys(session_id: Any = "", session_key: Any = "") -> list[str]:
    """The lookup keys of one chat session: its UI id and its durable key, when it has them."""
    keys = []
    for value in (session_id, session_key):
        key = str(value or "").strip()
        if key and key not in keys:
            keys.append(key)
    return keys


def _prune_locked(now: float) -> None:
    """Drop expired leases. Called under the lock on every read, so the map stays tiny."""
    for group in [group for group, (deadline, _duration) in _leases.items() if deadline <= now]:
        _leases.pop(group, None)


def _overlapping_locked(keys: Iterable[str]) -> list[tuple[str, ...]]:
    wanted = set(keys)
    return [group for group in _leases if wanted & set(group)]


def _store_locked(keys: Iterable[str], now: float, duration: float) -> None:
    """Replace every lease that shares a key (aliases are one lease), then record the new one."""
    group = tuple(dict.fromkeys(keys))
    for existing in _overlapping_locked(group):
        _leases.pop(existing, None)
    _leases[group] = (now + duration, duration)


def open_session(session_id: Any = "", session_key: Any = "", *, ttl: Optional[float] = None) -> int:
    """Mark the chat session as holding a live voice session now. Returns how many keys it leased.

    Both ids are leased together when given (the UI session id the notification poller routes by
    and the durable session key), so a completion addressed by either still finds it. No id at
    all is a no-op, never a wildcard.
    """
    keys = _keys(session_id, session_key)
    if not keys:
        return 0
    now = _monotonic()
    with _lock:
        _prune_locked(now)
        _store_locked(keys, now, ttl if ttl is not None else ttl_seconds())
    # §7.3: the durable record outlives the lease; a session that opens the mic is a voice session
    # even after an overnight idle gap expires the lease above.
    stamp_last_session(session_id, session_key)
    return len(keys)


def touch_session(session_id: Any = "", session_key: Any = "", *, ttl: Optional[float] = None) -> bool:
    """Extend the lease (or open it) — a live-voice turn is proof the socket is alive.

    The lease keeps its own duration, so a session opened with a 15-minute lease does not silently
    become a different one on the first turn. A lapsed or absent lease opens with ``ttl`` or the
    configured default. Returns False only when there is no id to key on.
    """
    keys = _keys(session_id, session_key)
    if not keys:
        return False
    now = _monotonic()
    with _lock:
        _prune_locked(now)
        existing = _overlapping_locked(keys)
        duration = _leases[existing[0]][1] if existing else (ttl if ttl is not None else ttl_seconds())
        _store_locked([*keys, *(key for group in existing for key in group)], now, duration)
    stamp_last_session(session_id, session_key)
    return True


def close_session(session_id: Any = "", session_key: Any = "") -> int:
    """The socket closed: drop its lease now, so the next turn on this session is MODE=text.

    Closing by either id ends the whole lease, and closing one that is not open is a no-op, so a
    client may call this on every teardown path. Returns how many leases were dropped.
    """
    keys = _keys(session_id, session_key)
    if not keys:
        return 0
    with _lock:
        _prune_locked(_monotonic())
        dropped = _overlapping_locked(keys)
        for group in dropped:
            _leases.pop(group, None)
    return len(dropped)


def is_active(session_id: Any = "", session_key: Any = "") -> bool:
    """Whether either key currently holds a live voice lease (expired leases are pruned first)."""
    keys = _keys(session_id, session_key)
    if not keys:
        return False
    with _lock:
        _prune_locked(_monotonic())
        return bool(_overlapping_locked(keys))


def active_turn_mode(session_id: Any = "", session_key: Any = "") -> TurnMode:
    """The mode to stamp on a turn this session runs while a voice session is open.

    MODE=voice with no transcript: a background completion has no spoken prompt behind it, so the
    voice note rides alone and the reply comes back as a spoken headline plus its detail card.
    """
    return turn_mode("voice-live") if is_active(session_id, session_key) else turn_mode()


def notification_turn_mode(session_id: Any = "", session_key: Any = "") -> Optional[TurnMode]:
    """``mode`` for a background notification turn on this session: voice while the mic is open,
    ``None`` (= MODE=text by construction) otherwise, so the synthesized-entry invariant holds."""
    return turn_mode("voice-live") if is_active(session_id, session_key) else None


def reset() -> None:
    """Forget every lease (tests, and a hard disconnect sweep)."""
    with _lock:
        _leases.clear()


# ── The durable last-voice-session record (§7.3, r1 I3) ────────────────────────────────────────
#
# The leases above die with the process, and an overnight session's lease has expired long before
# a restart (900 s idle), so at stop time the registry is empty for exactly the case that matters.
# This record is the durable fact instead: one entry per profile, stamped by the two places that
# already know a live-voice turn happened (``open_session`` and ``touch_session``), read by the
# shutdown path to write the resume intent, and read by the boot sweep to resume the conversation.
#
# It is written to the OWNING profile's home (resolved from the session key's namespace, not from
# the ambient scope: the audio endpoint calls ``open_session`` outside a profile scope), so a
# multiplexed gateway serving Ani's overnight voice session records it under Ani's profile.

RECORD_NAME = "voice_last_session.json"
# One write per profile per minute: a talkative session touches on every turn, and this file only
# needs to be accurate to the minute for a 12 h age bound.
RECORD_THROTTLE_S = 60.0
_record_written_at: dict[str, tuple[float, str]] = {}


def _profile_of(session_key: Any) -> Optional[str]:
    """The profile owning *session_key* (``agent:<name>:...``), else the active profile name."""
    try:
        from session_keys import profile_from_session_key

        name = profile_from_session_key(str(session_key or ""))
        if name:
            return name
    except Exception:
        logger.debug("voice record: session-key profile read failed", exc_info=True)
    try:
        from hermes_cli.profiles import get_active_profile_name

        return get_active_profile_name() or "default"
    except Exception:
        logger.debug("voice record: active profile read failed", exc_info=True)
        return "default"


def profile_home(profile: Optional[str]) -> Optional[Any]:
    """The HERMES_HOME of *profile*, or None when it cannot be resolved."""
    try:
        from hermes_cli.profiles import get_profile_dir

        return Path(get_profile_dir(profile or "default"))
    except Exception:
        logger.debug("voice record: profile home resolution failed", exc_info=True)
        return None


def record_path(home) -> Path:
    """``<profile home>/state/voice_last_session.json``."""
    return Path(home) / "state" / RECORD_NAME


def read_last_session(home) -> Optional[dict]:
    """The profile's durable voice record, or None when absent/unreadable."""
    try:
        payload = json.loads(record_path(home).read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return None
    return payload if isinstance(payload, dict) else None


def stamp_last_session(session_id: Any = "", session_key: Any = "", *, now: Optional[float] = None,
                       throttle: Optional[float] = None) -> bool:
    """Write the profile's durable voice record: this session held the microphone just now.

    Best-effort and throttled per profile (``RECORD_THROTTLE_S``): the file is only consulted by a
    shutdown's resume intent, which bounds it by ``agent.restart_voice_intent_max_age``. Returns
    True when it wrote. A record is never removed here — the boot sweep deletes the intent, and the
    age bound retires the record.
    """
    keys = _keys(session_id, session_key)
    if not keys:
        return False
    profile = _profile_of(session_key) or "default"
    home = profile_home(profile)
    if home is None:
        return False
    stamp = time.time() if now is None else float(now)
    window = RECORD_THROTTLE_S if throttle is None else float(throttle)
    # Throttled per profile for a REPEATED stamp of the same session (a talkative voice session must
    # not pay for a write per turn). A different session always writes: otherwise a second voice
    # session within the window would leave the older conversation's record in place, and the stop
    # would resume the wrong one.
    last = _record_written_at.get(profile)
    if window > 0 and last is not None and stamp - last[0] < window and last[1] == keys[-1]:
        return False
    with _lock:
        _record_written_at[profile] = (stamp, keys[-1])
    payload = {
        "profile": profile,
        "session_key": str(session_key or "").strip(),
        "session_id": str(session_id or "").strip(),
        "platform": "local",
        "last_voice_at": round(stamp, 3),
        "process_pid": os.getpid(),
    }
    try:
        path = record_path(home)
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(payload, indent=2, sort_keys=True), encoding="utf-8")
        tmp.replace(path)
        return True
    except Exception:
        logger.debug("voice record write failed for %s", profile, exc_info=True)
        return False
