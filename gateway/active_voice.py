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

import os
import threading
import time
from typing import Any, Iterable, Optional

from gateway.session_surface import TurnMode, turn_mode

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


def _stamp_durable(session_id: Any, session_key: Any) -> None:
    """Leave the restart-resume trail (``gateway.restart_voice``): leases are process-local and lapse."""
    from gateway.restart_voice import stamp
    stamp(session_id, session_key)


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
    _stamp_durable(session_id, session_key)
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
    _stamp_durable(session_id, session_key)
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
