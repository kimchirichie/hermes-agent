"""The live-voice lease: which chat sessions currently have a microphone open.

The lease decides one thing — whether a background completion on that session is spoken — and it
must fail to TEXT in every uncertain case (unknown, expired, closed, no id), because a stuck voice
stamp would read markdown aloud forever. These tests pin the open/touch/close/TTL contract.
"""

from __future__ import annotations

import pytest

from gateway import active_voice
from gateway.session_surface import TurnMode


@pytest.fixture(autouse=True)
def _fresh_registry():
    active_voice.reset()
    yield
    active_voice.reset()


@pytest.fixture()
def clock(monkeypatch):
    """A controllable monotonic clock: ``clock.advance(31)`` expires a 30 s lease."""
    now = [1000.0]
    monkeypatch.setattr(active_voice, "_monotonic", lambda: now[0])

    class _Clock:
        @staticmethod
        def advance(seconds: float) -> None:
            now[0] += seconds

    return _Clock


def test_open_registers_the_ui_id_and_the_session_key():
    """The notification poller routes by UI session id; lineage/durable routing uses the key."""
    assert active_voice.is_active("sid") is False
    assert active_voice.open_session("sid", "session-key") == 2
    assert active_voice.is_active("sid") is True
    assert active_voice.is_active("", "session-key") is True
    assert active_voice.is_active("someone-else") is False


def test_no_id_is_never_a_wildcard():
    """An absent id must never open a lease that matches every session."""
    assert active_voice.open_session("", None) == 0
    assert active_voice.open_session(None) == 0
    assert active_voice.touch_session("", "") is False
    assert active_voice.close_session("") == 0
    assert active_voice.is_active("") is False
    assert active_voice.is_active("sid") is False


def test_close_drops_the_lease_at_once():
    active_voice.open_session("sid", "session-key")

    assert active_voice.close_session("sid") == 1
    assert active_voice.is_active("sid") is False
    assert active_voice.is_active("", "session-key") is False
    # Idempotent: a second close (or a close for an unknown session) is a no-op, not an error.
    assert active_voice.close_session("sid") == 0


def test_a_lease_expires_without_a_close(clock):
    """The client that crashed never calls close: the TTL is the safety net back to MODE=text."""
    active_voice.open_session("sid", ttl=30)
    clock.advance(29)
    assert active_voice.is_active("sid") is True

    clock.advance(1)
    assert active_voice.is_active("sid") is False


def test_touch_extends_the_lease(clock):
    """Traffic is liveness: a voice turn halfway through the lease must not let it lapse mid-call."""
    active_voice.open_session("sid", ttl=30)
    clock.advance(20)
    active_voice.touch_session("sid")

    clock.advance(20)  # 40 s after open, 20 s after the touch
    assert active_voice.is_active("sid") is True
    clock.advance(11)
    assert active_voice.is_active("sid") is False


def test_touch_reopens_a_lapsed_lease():
    """A live-voice turn is positive evidence of a live socket, even if the lease had lapsed."""
    active_voice.open_session("sid", ttl=0.001)
    assert active_voice.touch_session("sid", "session-key") is True
    assert active_voice.is_active("sid") is True


def test_sessions_are_independent():
    active_voice.open_session("a")
    active_voice.open_session("b")
    active_voice.close_session("a")

    assert active_voice.is_active("a") is False
    assert active_voice.is_active("b") is True


def test_ttl_env_is_read_and_bad_values_fall_back(monkeypatch):
    monkeypatch.setenv(active_voice.TTL_ENV, "45")
    assert active_voice.ttl_seconds() == 45.0
    for bad in ("0", "-3", "", "soon"):
        monkeypatch.setenv(active_voice.TTL_ENV, bad)
        # Never "unbounded": an entry that cannot expire is the stuck voice mode itself.
        assert active_voice.ttl_seconds() == active_voice.DEFAULT_TTL_SECONDS
    monkeypatch.delenv(active_voice.TTL_ENV, raising=False)
    assert active_voice.ttl_seconds() == active_voice.DEFAULT_TTL_SECONDS


def test_notification_turn_mode_is_voice_only_while_active():
    assert active_voice.notification_turn_mode("sid", "session-key") is None

    active_voice.open_session("sid", "session-key")
    mode = active_voice.notification_turn_mode("sid", "session-key")
    assert isinstance(mode, TurnMode)
    assert mode.mode == "voice" and mode.header == "[MODE=voice]"
    # A background notice has no spoken prompt behind it: no transcript rides the turn.
    assert mode.voice_context == "" and mode.voice_turn is False

    active_voice.close_session("sid", "session-key")
    assert active_voice.notification_turn_mode("sid", "session-key") is None


def test_active_turn_mode_reverts_to_text_not_to_a_previous_mode():
    """The mode a notification turn gets, before and after the lease: voice, then plain text."""
    active_voice.open_session("sid")
    assert active_voice.active_turn_mode("sid").header == "[MODE=voice]"
    active_voice.close_session("sid")
    assert active_voice.active_turn_mode("sid").header == "[MODE=text]"
